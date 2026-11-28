"""The impersonation watch Shuttle against fake platforms: no network.

The organization is the fictional "Example Health, Inc." (brand term
``examplehealth``), with ``exhealth`` as a second brand, one executive,
"Jane Example", and its own GitHub organization ``examplehealth`` listed as
owned. Every account below is fictional.
"""

import asyncio
import json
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
    ShuttleConfigurationError,
    ShuttleContext,
    ShuttleFailedError,
)
from nightloom_sdk.http import create_http_client
from nightloom_sdk.ratelimit import HostRateLimiter
from nightloom_sdk.registry import ShuttleRegistry
from nightloom_sdk.testing import assert_declared, collect, entity_input
from nightloom_shuttle_impersonation import ImpersonationWatchShuttle
from nightloom_shuttle_impersonation.config import WATCH_VARIABLE, Watch, load_watch_list
from nightloom_shuttle_impersonation.names import (
    brand_term,
    brand_terms,
    handle_variants,
    names_brand,
    same_person_name,
)
from nightloom_shuttle_impersonation.shuttle import (
    CONTAINS,
    EXACT,
    NOTE_NO_TERMS,
    NOTE_NONE,
    NOTE_OWNED,
    NOTE_REVIEW,
)

ORGANIZATION = EntityType.ORGANIZATION
PROFILE = EntityType.SOCIAL_PROFILE
R = RelationType
ORG = "Example Health, Inc."
BIO = "Opinions are my own at a private address"  # read for matching, never kept
WATCH = {
    "example health, inc.": Watch(
        brands=("exhealth",),
        executives=("Jane Example",),
        owned=frozenset({"github:examplehealth"}),
    )
}


def search(*items: dict[str, Any]) -> dict[str, Any]:
    return {"total_count": len(items), "incomplete_results": False, "items": list(items)}


GITHUB_ROUTES: dict[str, Any] = {
    "search/users?q=examplehealth in:login": search(
        {"login": "examplehealth", "type": "Organization"},
        {"login": "ExampleHealth-Careers", "type": "User"},
        {"login": "examplehealthfan", "type": "User"},
        {"login": "someone", "type": "User"},
    ),
    "search/users?q=exhealth in:login": search(),
    'search/users?q="Jane Example" in:name': search(
        {"login": "jexample", "type": "User"},
        {"login": "janeex2", "type": "User"},
        {"login": "jane3", "type": "User"},
    ),
    "users/jexample": {
        "login": "jexample",
        "name": "Jane Example",
        "company": "@ExampleHealth",
        "blog": "",
        "bio": BIO,
        "created_at": "2026-10-01T00:00:00Z",
        "followers": 3,
        "public_repos": 0,
    },
    "users/janeex2": {"login": "janeex2", "name": "Jane Example", "company": "Acme Widgets"},
    "users/jane3": {"login": "jane3", "name": "Jane Q. Example", "company": "Example Health"},
}
GITLAB_GROUPS: dict[str, Any] = {
    "examplehealth": [
        {
            "full_path": "examplehealth-official",
            "name": "Example Health Official",
            "created_at": "2025-01-02T00:00:00Z",
        },
        {"full_path": "other/examplehealth", "name": "nested"},
    ],
    "exhealth": [],
}
FOUND_HANDLES = {
    ("hub.docker.com", "/v2/users/examplehealth/"),
    ("registry.npmjs.org", "/-/user/org.couchdb.user:exhealthdev"),
}


class FakeTime:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds


class FakePlatforms:
    def __init__(self, *, broken: bool = False) -> None:
        self.broken = broken
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.headers["User-Agent"].startswith("Nightloom/")
        if self.broken:
            return httpx.Response(503)
        host = request.url.host
        path = unquote(request.url.raw_path.decode().split("?")[0])
        if host == "api.github.com":
            key = path.removeprefix("/")
            query = request.url.params.get("q")
            if query is not None:
                key = f"{key}?q={query}"
            body = GITHUB_ROUTES.get(key)
            return httpx.Response(404) if body is None else httpx.Response(200, json=body)
        if host == "gitlab.com":
            assert path == "/api/v4/groups"
            return httpx.Response(200, json=GITLAB_GROUPS.get(request.url.params["search"], []))
        if (host, path) in FOUND_HANDLES:
            return httpx.Response(200, json={"name": "x"})
        return httpx.Response(404, json={})


async def run_shuttle(
    entity: EntityInput,
    *,
    fake: FakePlatforms | None = None,
    watch: dict[str, Watch] | None = None,
    cancel_event: asyncio.Event | None = None,
) -> tuple[list[Finding], ShuttleContext, FakePlatforms]:
    fake = fake or FakePlatforms()
    time = FakeTime()
    meta = ImpersonationWatchShuttle.meta
    assert meta.rate_limit is not None
    limiter = HostRateLimiter(meta.rate_limit, clock=time, sleep=time.sleep)
    http = create_http_client(meta, transport=httpx.MockTransport(fake.handler), limiter=limiter)
    ctx = ShuttleContext(meta, http=http, cancel_event=cancel_event)
    shuttle = ImpersonationWatchShuttle(
        watch=WATCH if watch is None else watch,
        sleep=time.sleep,
        clock=time,
        wall_clock=lambda: 1_800_000_000.0,
    )
    found = await collect(shuttle, entity, ctx=ctx)
    assert_declared(meta, found, entity)
    for finding in found:
        if isinstance(finding, EntityFinding):
            build_entity(finding.type, finding.value, finding.properties)
    assert BIO not in repr(found) + repr(ctx.notes)
    return found, ctx, fake


def profiles(found: list[Finding]) -> dict[str, EntityFinding]:
    return {f.value: f for f in found if isinstance(f, EntityFinding) and f.type == PROFILE}


def notes_by_profile(found: list[Finding]) -> dict[str, str | None]:
    return {
        f.source.value: f.note
        for f in found
        if isinstance(f, RelationshipFinding) and f.type == R.MAY_IMPERSONATE
    }


def test_meta_and_registration() -> None:
    meta = ImpersonationWatchShuttle.meta
    assert meta.name == "impersonation-watch"
    assert meta.input_types == {ORGANIZATION}
    assert meta.sensitivity is Sensitivity.PERSON
    assert meta.output_relationship_types == {R.MAY_IMPERSONATE}
    assert meta.pivots is False
    assert ShuttleRegistry.discover().get("impersonation-watch") is ImpersonationWatchShuttle


async def test_finds_brand_and_executive_leads() -> None:
    found, ctx, _ = await run_shuttle(entity_input(ORGANIZATION, ORG))
    leads = profiles(found)
    assert set(leads) == {
        "https://github.com/examplehealth-careers",
        "https://github.com/examplehealthfan",
        "https://gitlab.com/examplehealth-official",
        "https://hub.docker.com/u/examplehealth",
        "https://www.npmjs.com/~exhealthdev",
        "https://github.com/jexample",
    }
    assert "https://github.com/examplehealth" not in leads  # owned
    assert "https://github.com/janeex2" not in leads  # a namesake with no tie to the brand
    rated = {url: (f.admiralty, f.confidence) for url, f in leads.items()}
    assert rated["https://github.com/examplehealthfan"] == CONTAINS
    assert rated["https://github.com/examplehealth-careers"] == EXACT
    executive = dict(leads["https://github.com/jexample"].properties or {})
    assert executive["display_name"] == "Jane Example"
    assert executive["company"] == "@ExampleHealth"
    assert executive["followers"] == 3
    assert "bio" not in executive
    notes = notes_by_profile(found)
    assert notes["https://github.com/jexample"] == (
        "display name is the executive Jane Example and the profile names the brand"
    )
    assert "contains the brand name 'examplehealth'" in (
        notes["https://github.com/examplehealthfan"] or ""
    )
    assert NOTE_OWNED.format(count=1) in ctx.notes
    assert NOTE_REVIEW in ctx.notes


async def test_owned_github_login_is_skipped() -> None:
    entity = entity_input(ORGANIZATION, ORG).model_copy(
        update={"properties": {"github_login": "examplehealthfan"}}
    )
    found, _, _ = await run_shuttle(entity)
    assert "https://github.com/examplehealthfan" not in profiles(found)


async def test_without_watch_list_uses_the_name_only() -> None:
    found, _, fake = await run_shuttle(entity_input(ORGANIZATION, ORG), watch={})
    assert "https://github.com/examplehealth" in profiles(found)  # not listed as owned now
    assert "https://github.com/jexample" not in profiles(found)
    assert not any("in:name" in str(r.url.params.get("q")) for r in fake.requests)


async def test_short_names_are_not_searched() -> None:
    found, ctx, fake = await run_shuttle(entity_input(ORGANIZATION, "Exa Inc"), watch={})
    assert found == [] and fake.requests == []
    assert ctx.notes == (NOTE_NO_TERMS,)


async def test_nothing_found() -> None:
    found, ctx, _ = await run_shuttle(entity_input(ORGANIZATION, "Quietname Labs"), watch={})
    assert found == []
    assert NOTE_NONE in ctx.notes


async def test_all_platforms_down_fails() -> None:
    with pytest.raises(ShuttleFailedError) as info:
        await run_shuttle(entity_input(ORGANIZATION, ORG), fake=FakePlatforms(broken=True))
    assert info.value.reason is FailureReason.SOURCE_UNAVAILABLE


async def test_cancelled_before_asking() -> None:
    event = asyncio.Event()
    event.set()
    fake = FakePlatforms()
    with pytest.raises(JobCancelledError):
        await run_shuttle(entity_input(ORGANIZATION, ORG), fake=fake, cancel_event=event)
    assert fake.requests == []


# --- names and the watch list -------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "term"),
    [
        ("Example Health, Inc.", "examplehealth"),
        ("EXAMPLE health LLC", "examplehealth"),
        ("Exa Inc", None),
        ("Holdings Group Inc", None),
    ],
)
def test_brand_term(name: str, term: str | None) -> None:
    assert brand_term(name) == term


def test_brand_terms_and_variants() -> None:
    assert brand_terms(ORG, Watch(brands=("Ex Health", "examplehealth"))) == (
        "examplehealth",
        "exhealth",
    )
    assert handle_variants("exhealth") == (
        "exhealth",
        "exhealthofficial",
        "exhealthcareers",
        "exhealthhr",
        "exhealthdev",
    )


def test_person_and_brand_matching() -> None:
    assert same_person_name("jane  EXAMPLE", "Jane Example")
    assert not same_person_name("Jane Q. Example", "Jane Example")
    assert names_brand(["@ExampleHealth"], ("examplehealth",), ORG)
    assert names_brand(["Works at example health"], ("zzzz",), "Example Health")
    assert not names_brand(["Acme Widgets"], ("examplehealth",), ORG)


def test_watch_list_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        WATCH_VARIABLE,
        json.dumps(
            {
                "Example  Health, Inc.": {
                    "brands": ["exhealth"],
                    "executives": ["Jane   Example"],
                    "owned": ["GitHub:ExampleHealth"],
                }
            }
        ),
    )
    watches = load_watch_list()
    assert watches == {
        "example health, inc.": Watch(
            brands=("exhealth",),
            executives=("Jane Example",),
            owned=frozenset({"github:examplehealth"}),
        )
    }
    ImpersonationWatchShuttle.check_configuration()


@pytest.mark.parametrize(
    "value",
    [
        "not json",
        json.dumps(["a list"]),
        json.dumps({"Example": {"executives": ["Madonna"]}}),
        json.dumps({"Example": {"owned": ["myspace:example"]}}),
        json.dumps({"Example": {"brands": "examplehealth"}}),
        json.dumps({"Example": {"unknown": []}}),
    ],
)
def test_bad_watch_lists_are_refused(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv(WATCH_VARIABLE, value)
    with pytest.raises(ShuttleConfigurationError) as info:
        load_watch_list()
    assert "Madonna" not in str(info.value)


def test_no_watch_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(WATCH_VARIABLE, raising=False)
    assert load_watch_list() == {}
