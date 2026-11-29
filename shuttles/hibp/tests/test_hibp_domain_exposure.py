"""The HIBP domain exposure Shuttle against a fake HIBP: no network.

The domain search answers fictional local parts at example.com; the breach
list describes ExampleShop (verified, 2024), ExampleForum (unverified, 2022)
and a sensitive ExampleDating. ExampleGhost is in the domain search but not
in the breach list.
"""

import asyncio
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
from nightloom_shuttle_hibp import HibpDomainExposureShuttle
from nightloom_shuttle_hibp.client import BASE_URL, HOST, KEY_HEADER
from nightloom_shuttle_hibp.exposure import local_part_shape, summarize
from nightloom_shuttle_hibp.shuttles import (
    NOTE_BY_YEAR,
    NOTE_EXPOSURE,
    NOTE_FORMAT,
    NOTE_KEY_REFUSED,
    NOTE_NO_EXPOSURE,
    NOTE_NO_KEY,
    NOTE_NOT_VERIFIED,
    NOTE_SENSITIVE_COUNTED,
    NOTE_SKIPPED_ENTRIES,
    NOTE_UNDESCRIBED,
    UNVERIFIED,
)

DOMAIN = EntityType.DOMAIN
BREACH = EntityType.BREACH
R = RelationType
KEY = "0123456789abcdef0123456789abcdef"
# Local parts that must never reach a finding or a note.
SECRET_PARTS = ("alex.example", "sam.sample", "jdoe7", "k.tester", "rivera_m")


def breach(name: str, year: int, **flags: Any) -> dict[str, Any]:
    return {
        "Name": name,
        "Title": name,
        "Domain": f"{name.lower()}.example.net",
        "BreachDate": f"{year}-03-01",
        "AddedDate": f"{year}-05-02T10:00:00Z",
        "PwnCount": 1000,
        "Description": "<p>It was breached.</p>",
        "DataClasses": ["Email addresses", "Passwords"],
        "IsVerified": flags.get("verified", True),
        "IsFabricated": False,
        "IsSensitive": flags.get("sensitive", False),
        "IsRetired": False,
        "IsSpamList": False,
        "IsMalware": False,
    }


CATALOGUE = [
    breach("ExampleShop", 2024),
    breach("ExampleForum", 2022, verified=False),
    breach("ExampleDating", 2021, sensitive=True),
]
DOMAIN_SEARCH: dict[str, Any] = {
    "alex.example": ["ExampleShop", "ExampleForum"],
    "sam.sample": ["ExampleShop"],
    "jdoe7": ["ExampleShop", "ExampleDating"],
    "k.tester": ["ExampleForum"],
    "rivera_m": ["ExampleGhost"],
    "info": ["ExampleShop"],
    "broken": "not a list",
}

Reply = list[Any] | dict[str, Any] | httpx.Response


class FakeTime:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class FakeHibp:
    def __init__(self, routes: dict[str, Reply] | None = None) -> None:
        self.routes: dict[str, Reply] = {
            "breacheddomain/example.com": DOMAIN_SEARCH,
            "breaches": CATALOGUE,
        }
        self.routes.update(routes or {})
        self.requests: list[httpx.Request] = []

    @property
    def calls(self) -> list[str]:
        return [
            unquote(r.url.raw_path.decode().split("?")[0]).removeprefix("/api/v3/")
            for r in self.requests
        ]

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert str(request.url).startswith(BASE_URL) and request.url.host == HOST
        path = unquote(request.url.raw_path.decode().split("?")[0]).removeprefix("/api/v3/")
        if path.startswith("breacheddomain/"):
            assert request.headers[KEY_HEADER] == KEY
        else:
            assert KEY_HEADER not in request.headers  # the key goes only where it is needed
        reply = self.routes.get(path)
        if reply is None:
            return httpx.Response(404)
        if isinstance(reply, httpx.Response):
            return reply
        return httpx.Response(200, json=reply)


async def run_shuttle(
    fake: FakeHibp,
    entity: EntityInput,
    *,
    api_key: str | None = KEY,
    cancel_event: asyncio.Event | None = None,
) -> tuple[list[Finding], ShuttleContext]:
    time = FakeTime()
    meta = HibpDomainExposureShuttle.meta
    assert meta.rate_limit is not None
    limiter = HostRateLimiter(meta.rate_limit, clock=time, sleep=time.sleep)
    http = create_http_client(meta, transport=httpx.MockTransport(fake.handler), limiter=limiter)
    ctx = ShuttleContext(meta, http=http, cancel_event=cancel_event)
    shuttle = HibpDomainExposureShuttle(sleep=time.sleep, clock=time, api_key=api_key)
    found = await collect(shuttle, entity, ctx=ctx)
    assert_declared(meta, found, entity)
    for finding in found:
        if isinstance(finding, EntityFinding):
            build_entity(finding.type, finding.value, finding.properties)
    text = repr(found) + repr(ctx.notes)
    for secret in (*SECRET_PARTS, KEY, "was breached", "ExampleDating"):
        assert secret not in text
    return found, ctx


def entities(found: list[Finding], entity_type: EntityType) -> dict[str, dict[str, Any]]:
    return {
        f.value: dict(f.properties or {})
        for f in found
        if isinstance(f, EntityFinding) and f.type == entity_type
    }


def links(found: list[Finding]) -> dict[str, RelationshipFinding]:
    return {
        f.target.value: f
        for f in found
        if isinstance(f, RelationshipFinding) and f.type == R.EXPOSED_IN
    }


def test_meta_and_registration() -> None:
    meta = HibpDomainExposureShuttle.meta
    assert meta.name == "hibp-domain-exposure"
    assert meta.input_types == {DOMAIN}
    assert meta.sensitivity is Sensitivity.ORGANIZATION
    assert meta.output_relationship_types == {R.EXPOSED_IN}
    assert meta.pivots is False
    assert ShuttleRegistry.discover().get("hibp-domain-exposure") is HibpDomainExposureShuttle


async def test_counts_without_addresses() -> None:
    fake = FakeHibp()
    found, ctx = await run_shuttle(fake, entity_input(DOMAIN, "example.com"))
    assert fake.calls == ["breacheddomain/example.com", "breaches"]
    summary = entities(found, DOMAIN)["example.com"]
    assert summary["breach_exposed_addresses"] == 6
    assert summary["breach_exposure_breaches"] == 4
    assert summary["email_format"] == "first.last"
    assert summary["email_format_share"] == pytest.approx(0.5)
    assert "breach_exposure_checked_at" in summary
    named = links(found)
    assert set(named) == {"ExampleShop", "ExampleForum", "ExampleGhost"}  # sensitive left out
    assert named["ExampleShop"].note == "4 address(es) at this domain"
    assert named["ExampleForum"].note == "2 address(es) at this domain"
    assert (named["ExampleForum"].admiralty, named["ExampleForum"].confidence) == UNVERIFIED
    assert entities(found, BREACH)["ExampleGhost"] == {}
    assert NOTE_EXPOSURE.format(addresses=6, breaches=4, roles=1) in ctx.notes
    assert NOTE_FORMAT.format(shape="first.last", share=0.5) in ctx.notes
    assert NOTE_BY_YEAR.format(years="2024 (4), 2022 (2), 2021 (1)") in ctx.notes
    assert NOTE_SENSITIVE_COUNTED.format(pairs=1, count=1) in ctx.notes
    assert NOTE_UNDESCRIBED.format(count=1) in ctx.notes
    assert NOTE_SKIPPED_ENTRIES.format(count=1) in ctx.notes


async def test_no_exposure_still_records_the_check() -> None:
    found, ctx = await run_shuttle(FakeHibp(), entity_input(DOMAIN, "example.org"))  # 404
    summary = entities(found, DOMAIN)["example.org"]
    assert summary["breach_exposed_addresses"] == 0
    assert summary["breach_exposure_breaches"] == 0
    assert "email_format" not in summary
    assert links(found) == {}
    assert ctx.notes == (NOTE_NO_EXPOSURE,)


async def test_unverified_domain_is_explained() -> None:
    fake = FakeHibp({"breacheddomain/example.com": httpx.Response(403)})
    with pytest.raises(ShuttleFailedError) as info:
        await run_shuttle(fake, entity_input(DOMAIN, "example.com"))
    assert info.value.reason is FailureReason.SOURCE_UNAVAILABLE


async def test_unverified_note() -> None:
    fake = FakeHibp({"breacheddomain/example.com": httpx.Response(403)})
    meta = HibpDomainExposureShuttle.meta
    http = create_http_client(meta, transport=httpx.MockTransport(fake.handler))
    ctx = ShuttleContext(meta, http=http)
    with pytest.raises(ShuttleFailedError):
        await collect(
            HibpDomainExposureShuttle(api_key=KEY), entity_input(DOMAIN, "example.com"), ctx=ctx
        )
    assert NOTE_NOT_VERIFIED in ctx.notes


async def test_refused_key() -> None:
    fake = FakeHibp({"breacheddomain/example.com": httpx.Response(401)})
    meta = HibpDomainExposureShuttle.meta
    http = create_http_client(meta, transport=httpx.MockTransport(fake.handler))
    ctx = ShuttleContext(meta, http=http)
    with pytest.raises(ShuttleFailedError):
        await collect(
            HibpDomainExposureShuttle(api_key=KEY), entity_input(DOMAIN, "example.com"), ctx=ctx
        )
    assert NOTE_KEY_REFUSED in ctx.notes


async def test_no_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NIGHTLOOM_HIBP_API_KEY", raising=False)
    fake = FakeHibp()
    meta = HibpDomainExposureShuttle.meta
    http = create_http_client(meta, transport=httpx.MockTransport(fake.handler))
    ctx = ShuttleContext(meta, http=http)
    with pytest.raises(ShuttleFailedError):
        await collect(HibpDomainExposureShuttle(), entity_input(DOMAIN, "example.com"), ctx=ctx)
    assert ctx.notes == (NOTE_NO_KEY,)
    assert fake.requests == []


async def test_wrong_shape_fails() -> None:
    fake = FakeHibp({"breacheddomain/example.com": ["not", "an", "object"]})
    with pytest.raises(ShuttleFailedError) as info:
        await run_shuttle(fake, entity_input(DOMAIN, "example.com"))
    assert info.value.reason is FailureReason.SOURCE_INVALID_RESPONSE


async def test_cancelled_before_asking() -> None:
    event = asyncio.Event()
    event.set()
    fake = FakeHibp()
    with pytest.raises(JobCancelledError):
        await run_shuttle(fake, entity_input(DOMAIN, "example.com"), cancel_event=event)
    assert fake.requests == []


@pytest.mark.parametrize(
    ("local_part", "shape"),
    [
        ("alex.example", "first.last"),
        ("a.example", "f.last"),
        ("alex.q.example", "first.m.last"),
        ("alex_example", "first_last"),
        ("alex-example", "first-last"),
        ("aexample", "single word"),
        ("aexample2", "with digits"),
        ("Info", "role"),
        ("noreply+tag", "role"),
        ("x.y", "other"),
        ("1234", "other"),
    ],
)
def test_local_part_shapes(local_part: str, shape: str) -> None:
    assert local_part_shape(local_part) == shape


def test_summary_keeps_no_local_part() -> None:
    exposure = summarize({"alex.example": ["ExampleShop"], "info": ["ExampleShop"]})
    assert "alex" not in repr(exposure)
    assert exposure.addresses == 2 and exposure.role_addresses == 1
    assert exposure.email_format == ("first.last", 1.0)
