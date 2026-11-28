"""The ransomware.live Shuttle against a fake ransomware.live API: no network.

The claims are fictional, in the API v2 shape: two groups' claims against
example.com (one press-reported), one against a different site that the
loose keyword search also returns, one with no site, and malformed records.
"""

import asyncio
from collections.abc import Iterable
from datetime import UTC, date, datetime
from typing import Any
from urllib.parse import unquote

import httpx
import pytest

from nightloom_core.entities import EntityType, Sensitivity, build_entity
from nightloom_core.relationships import RelationType
from nightloom_sdk import (
    EntityFinding,
    EntityInput,
    FailureReason,
    Finding,
    JobCancelledError,
    RelationshipFinding,
    ShuttleContext,
    ShuttleFailedError,
)
from nightloom_sdk.http import create_http_client
from nightloom_sdk.ratelimit import HostRateLimiter
from nightloom_sdk.registry import ShuttleRegistry
from nightloom_sdk.testing import assert_declared, collect, entity_input
from nightloom_shuttle_ransomware_live import RansomwareLiveShuttle
from nightloom_shuttle_ransomware_live.client import BASE_URL, HOST, retry_after_seconds
from nightloom_shuttle_ransomware_live.shuttle import (
    MAX_CLAIMS,
    NOTE_CAPPED,
    NOTE_MALFORMED,
    NOTE_NO_CLAIM,
    NOTE_OTHER_SITES,
    NOTE_SITE_LOOKUP,
    PRESS_REPORTED,
)
from nightloom_shuttle_ransomware_live.victims import (
    MAX_VICTIM_LENGTH,
    InvalidVictimError,
    parse_victim,
    site_of,
)

DOMAIN = EntityType.DOMAIN
BREACH = EntityType.BREACH
R = RelationType
ONION = "http://exampleleaksiteabcdefghijklmnopqrstuvwxyz234567abcdefghijk.onion/post/1"
SECRET_TEXT = "Contact J. Example at the CFO office"  # description text that must not be kept


def victim(name: str, group: str, domain: str, **fields: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "activity": "Manufacturing",
        "attackdate": "2026-11-20T00:00:00+00:00",
        "claim_url": ONION,
        "country": "US",
        "data_size": "120 GB",
        "description": SECRET_TEXT,
        "discovered": "2026-11-21T08:30:00.123456+00:00",
        "domain": domain,
        "group": group,
        "press": None,
        "ransom": "$1,000,000",
        "screenshot": "https://images.ransomware.live/victims/0000.png",
        "url": f"https://www.ransomware.live/id/{name.replace(' ', '')}",
        "victim": name,
    }
    record.update(fields)
    return record


CORP = victim("Example Corp", "examplegroup", "www.example.com")
CORP_AGAIN = victim(
    "Example Corp",
    "othergroup",
    "https://example.com/about",
    attackdate="2025-02-01",
    discovered="2025-02-02T00:00:00+00:00",
    activity="N/A",
    country="",
    press=[{"source": "Example News", "url": "https://news.example.net/story"}],
)
DUPLICATE = victim("Example Corp", "examplegroup", "example.com")  # same claim, listed twice
ELSEWHERE = victim("Example Corporation Ltd", "examplegroup", "example-corp.example.net")
NO_SITE = victim("Example Holdings", "examplegroup", "")
MALFORMED: list[Any] = [{"group": "examplegroup"}, "not an object", {"victim": "X", "group": ""}]
RESULTS: list[Any] = [CORP, CORP_AGAIN, DUPLICATE, ELSEWHERE, NO_SITE, *MALFORMED]

Reply = list[Any] | dict[str, Any] | bytes | httpx.Response


class FakeTime:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class FakeApi:
    """Answers ``searchvictims/<keyword>``; unknown keywords get a 404 like the real API."""

    def __init__(self, routes: dict[str, Reply | list[Reply]] | None = None) -> None:
        self.routes: dict[str, Reply | list[Reply]] = {"example.com": RESULTS}
        self.routes.update(routes or {})
        self.requests: list[httpx.Request] = []

    @staticmethod
    def keyword(request: httpx.Request) -> str:
        path = unquote(request.url.raw_path.decode().split("?")[0])
        return path.removeprefix("/v2/searchvictims/")

    @property
    def calls(self) -> list[str]:
        return [self.keyword(request) for request in self.requests]

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert str(request.url).startswith(f"{BASE_URL}searchvictims/")
        assert request.url.host == HOST
        assert request.headers["User-Agent"].startswith("Nightloom/")
        reply = self.routes.get(self.keyword(request))
        if reply is None:
            return httpx.Response(404, json={"error": "not found"})
        if isinstance(reply, list) and reply and isinstance(reply[0], httpx.Response):
            reply = reply.pop(0) if len(reply) > 1 else reply[0]
        if isinstance(reply, httpx.Response):
            return reply
        if isinstance(reply, bytes):
            return httpx.Response(200, content=reply)
        return httpx.Response(200, json=reply)


async def run_shuttle(
    fake: FakeApi, entity: EntityInput, *, cancel_event: asyncio.Event | None = None
) -> tuple[list[Finding], ShuttleContext, FakeTime]:
    time = FakeTime()
    meta = RansomwareLiveShuttle.meta
    assert meta.rate_limit is not None
    limiter = HostRateLimiter(meta.rate_limit, clock=time, sleep=time.sleep)
    http = create_http_client(meta, transport=httpx.MockTransport(fake.handler), limiter=limiter)
    ctx = ShuttleContext(meta, http=http, cancel_event=cancel_event)
    found = await collect(RansomwareLiveShuttle(sleep=time.sleep, clock=time), entity, ctx=ctx)
    assert_declared(meta, found, entity)
    for finding in found:
        if isinstance(finding, EntityFinding):
            build_entity(finding.type, finding.value, finding.properties)
    text = repr(found) + repr(ctx.notes)
    for leaked in (SECRET_TEXT, ".onion", "120 GB", "1,000,000", "images.ransomware.live"):
        assert leaked not in text
    return found, ctx, time


def entities(found: list[Finding], entity_type: EntityType) -> dict[str, dict[str, Any]]:
    return {
        f.value: dict(f.properties or {})
        for f in found
        if isinstance(f, EntityFinding) and f.type == entity_type
    }


def edges(found: Iterable[Finding], relation: RelationType) -> set[tuple[str, str]]:
    return {
        (f.source.value, f.target.value)
        for f in found
        if isinstance(f, RelationshipFinding) and f.type == relation
    }


CORP_VALUE = "Ransomware claim: Example Corp (examplegroup)"
AGAIN_VALUE = "Ransomware claim: Example Corp (othergroup)"


# --- metadata -----------------------------------------------------------------------------


def test_meta_and_registration() -> None:
    meta = RansomwareLiveShuttle.meta
    assert meta.name == "ransomware-live"
    assert meta.input_types == {DOMAIN}
    assert meta.sensitivity is Sensitivity.ORGANIZATION
    assert meta.output_relationship_types == {R.BREACH_OF, R.HAS_SUBDOMAIN}
    assert meta.pivots is False and meta.network is True
    assert (meta.default_admiralty, meta.default_confidence) == ("B3", 0.6)
    assert meta.required_keys == frozenset()
    assert meta.usage_note is not None and "not confirmed" in meta.usage_note
    assert ShuttleRegistry.discover().get("ransomware-live") is RansomwareLiveShuttle


# --- claims against a site ----------------------------------------------------------------


async def test_claims_against_the_site() -> None:
    fake = FakeApi()
    found, ctx, _ = await run_shuttle(fake, entity_input(DOMAIN, "example.com"))
    assert fake.calls == ["example.com"]
    claims = entities(found, BREACH)
    assert list(claims) == [CORP_VALUE, AGAIN_VALUE]  # most recent first, duplicate merged
    assert claims[CORP_VALUE] == {
        "title": "Example Corp",
        "threat_actor": "examplegroup",
        "breach_date": date(2026, 11, 20),
        "added_at": datetime(2026, 11, 21, 8, 30, 0, 123456, tzinfo=UTC),
        "country": "US",
        "sector": "Manufacturing",
        "press_coverage": False,
        "reference_url": "https://www.ransomware.live/id/ExampleCorp",
    }
    again = claims[AGAIN_VALUE]
    assert again["press_coverage"] is True
    assert "sector" not in again and "country" not in again  # placeholders left out
    assert edges(found, R.BREACH_OF) == {(CORP_VALUE, "example.com"), (AGAIN_VALUE, "example.com")}
    assert NOTE_OTHER_SITES.format(count=2) in ctx.notes
    assert NOTE_MALFORMED.format(count=3) in ctx.notes


async def test_ratings_follow_press_coverage() -> None:
    found, _, _ = await run_shuttle(FakeApi(), entity_input(DOMAIN, "example.com"))
    claims = {
        f.value: (f.admiralty, f.confidence)
        for f in found
        if isinstance(f, EntityFinding) and f.type == BREACH
    }
    links = {
        f.source.value: (f.admiralty, f.confidence)
        for f in found
        if isinstance(f, RelationshipFinding) and f.type == R.BREACH_OF
    }
    assert claims[CORP_VALUE] == links[CORP_VALUE] == (None, None)  # the Shuttle's B3 / 0.6
    assert claims[AGAIN_VALUE] == links[AGAIN_VALUE] == PRESS_REPORTED


async def test_subdomain_asks_about_the_site() -> None:
    fake = FakeApi()
    found, ctx, _ = await run_shuttle(fake, entity_input(DOMAIN, "vpn.example.com"))
    assert fake.calls == ["example.com"]
    assert NOTE_SITE_LOOKUP.format(domain="example.com") in ctx.notes
    assert edges(found, R.HAS_SUBDOMAIN) == {("example.com", "vpn.example.com")}
    assert (CORP_VALUE, "example.com") in edges(found, R.BREACH_OF)


async def test_no_claims_is_a_note() -> None:
    fake = FakeApi()
    found, ctx, _ = await run_shuttle(fake, entity_input(DOMAIN, "example.org"))  # 404
    assert found == []
    assert ctx.notes == (NOTE_NO_CLAIM,)


async def test_only_other_sites_is_no_claim() -> None:
    fake = FakeApi({"example.org": [ELSEWHERE]})
    found, ctx, _ = await run_shuttle(fake, entity_input(DOMAIN, "example.org"))
    assert found == []
    assert NOTE_NO_CLAIM in ctx.notes and NOTE_OTHER_SITES.format(count=1) in ctx.notes


async def test_many_claims_are_capped() -> None:
    many = [victim(f"Example Unit {n}", "examplegroup", "example.com") for n in range(250)]
    found, ctx, _ = await run_shuttle(
        FakeApi({"example.com": many}), entity_input(DOMAIN, "example.com")
    )
    assert len(entities(found, BREACH)) == MAX_CLAIMS
    assert NOTE_CAPPED.format(count=250, limit=MAX_CLAIMS) in ctx.notes


# --- errors and politeness ----------------------------------------------------------------


async def test_rate_limit_waits_then_succeeds() -> None:
    replies: list[Reply] = [
        httpx.Response(429, headers={"Retry-After": "7"}),
        httpx.Response(200, json=[CORP]),
    ]
    fake = FakeApi({"example.com": replies})
    found, _, time = await run_shuttle(fake, entity_input(DOMAIN, "example.com"))
    assert len(fake.requests) == 2 and 7.0 in time.sleeps
    assert CORP_VALUE in entities(found, BREACH)


async def test_long_rate_limit_gives_up() -> None:
    fake = FakeApi({"example.com": httpx.Response(429, headers={"Retry-After": "600"})})
    with pytest.raises(ShuttleFailedError) as info:
        await run_shuttle(fake, entity_input(DOMAIN, "example.com"))
    assert info.value.reason is FailureReason.SOURCE_UNAVAILABLE
    assert len(fake.requests) == 1


async def test_server_errors_are_retried_then_fail() -> None:
    fake = FakeApi({"example.com": httpx.Response(503)})
    with pytest.raises(ShuttleFailedError) as info:
        await run_shuttle(fake, entity_input(DOMAIN, "example.com"))
    assert info.value.reason is FailureReason.SOURCE_UNAVAILABLE
    assert len(fake.requests) == 3


@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(400),
        httpx.Response(200, content=b"<html>not json</html>"),
        httpx.Response(200, json={"victims": []}),
    ],
)
async def test_unreadable_answers_fail(reply: httpx.Response) -> None:
    fake = FakeApi({"example.com": reply})
    with pytest.raises(ShuttleFailedError) as info:
        await run_shuttle(fake, entity_input(DOMAIN, "example.com"))
    assert info.value.reason is FailureReason.SOURCE_INVALID_RESPONSE


async def test_cancelled_before_asking() -> None:
    event = asyncio.Event()
    event.set()
    fake = FakeApi()
    with pytest.raises(JobCancelledError):
        await run_shuttle(fake, entity_input(DOMAIN, "example.com"), cancel_event=event)
    assert fake.requests == []


def test_retry_after() -> None:
    assert retry_after_seconds("12") == 12.0
    assert retry_after_seconds(None) is None
    assert retry_after_seconds("Wed, 21 Oct 2026 07:28:00 GMT") is None


# --- reading a record ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "site"),
    [
        ("www.example.com", "example.com"),
        ("https://shop.example.co.uk/path?q=1", "example.co.uk"),
        ("EXAMPLE.com", "example.com"),
        ("N/A", None),
        ("", None),
        (None, None),
        ("not a domain at all", None),
    ],
)
def test_site_of(raw: Any, site: str | None) -> None:
    assert site_of(raw) == site


def test_parse_keeps_only_safe_fields() -> None:
    claim = parse_victim(victim("Example Corp", "examplegroup", "example.com", url=ONION))
    assert claim.reference_url is None  # only ransomware.live's own pages are kept
    assert "description" not in claim.properties()


def test_long_victim_names_are_shortened() -> None:
    claim = parse_victim(victim("A" * 190, "examplegroup", "example.com"))
    assert len(claim.value) < 200 and claim.value.endswith("... (examplegroup)")
    assert len(claim.value.split(": ", 1)[1].split(" (")[0]) <= MAX_VICTIM_LENGTH


@pytest.mark.parametrize("item", MALFORMED)
def test_malformed_records(item: Any) -> None:
    with pytest.raises(InvalidVictimError):
        parse_victim(item)
