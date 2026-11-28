"""The commit email domains Shuttle against a fake GitHub: no network.

The commits are fictional, on github.com/example-org/widgets: two people at
example.com (one also committing from a subdomain), one at example.net, a
Gmail address, a no-reply address, a bot, and a malformed item.
"""

from typing import Any

import httpx
import pytest

from nightloom_core.entities import EntityType, Sensitivity, build_entity
from nightloom_core.relationships import RelationType
from nightloom_sdk import (
    EntityFinding,
    FailureReason,
    Finding,
    RelationshipFinding,
    ShuttleContext,
    ShuttleFailedError,
)
from nightloom_sdk.http import create_http_client
from nightloom_sdk.ratelimit import HostRateLimiter
from nightloom_sdk.registry import ShuttleRegistry
from nightloom_sdk.testing import assert_declared, collect, entity_input
from nightloom_shuttle_github import GithubEmailDomainsShuttle
from nightloom_shuttle_github.client import BASE_URL, HOST
from nightloom_shuttle_github.email_domains import (
    MAX_DOMAINS,
    NOTE_CAPPED,
    NOTE_FREE_MAIL,
    NOTE_LEFT_OUT,
    NOTE_NONE,
    NOTE_NOT_GITHUB,
    NOTE_UNKNOWN,
)

DOMAIN = EntityType.DOMAIN
REPOSITORY = EntityType.REPOSITORY
R = RelationType
META = GithubEmailDomainsShuttle.meta
REPO = "github.com/example-org/widgets"
PATH = "repos/example-org/widgets/commits"
ADDRESSES = ("alex@example.com", "sam@dev.example.com", "pat@example.net", "lee@gmail.com")


def commit(
    email: str,
    when: str,
    *,
    committer: str | None = None,
    login: str | None = None,
    account_type: str = "User",
) -> dict[str, Any]:
    author = {"name": "Alex Example", "email": email, "date": when}
    by = author if committer is None else {"name": "Web", "email": committer, "date": when}
    return {
        "sha": "0" * 40,
        "commit": {"author": author, "committer": by, "message": "Fix the widget"},
        "author": None if login is None else {"login": login, "type": account_type},
        "committer": None,
    }


COMMITS = [
    commit("alex@example.com", "2026-11-20T08:00:00Z", committer="noreply@github.com"),
    commit("alex@example.com", "2026-11-18T08:00:00Z"),
    commit("sam@dev.example.com", "2026-11-21T08:00:00Z", committer="alex@example.com"),
    commit("pat@example.net", "2026-10-01T08:00:00Z"),
    commit("lee@gmail.com", "2026-09-01T08:00:00Z"),
    commit("12345+kim@users.noreply.github.com", "2026-11-19T08:00:00Z"),
    commit("bot@example.org", "2026-11-21T08:00:00Z", login="renovate[bot]", account_type="Bot"),
    {"sha": "1" * 40},
]


class FakeGithub:
    def __init__(self, reply: Any = None) -> None:
        self.reply = COMMITS if reply is None else reply
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert str(request.url).startswith(BASE_URL) and request.url.host == HOST
        if request.url.path.removeprefix("/") != PATH:
            return httpx.Response(404, json={"message": "Not Found"})
        if isinstance(self.reply, httpx.Response):
            return self.reply
        return httpx.Response(200, json=self.reply)


async def run_shuttle(fake: FakeGithub, value: str = REPO) -> tuple[list[Finding], ShuttleContext]:
    clock = [0.0]

    async def sleep(seconds: float) -> None:
        clock[0] += seconds

    assert META.rate_limit is not None
    limiter = HostRateLimiter(META.rate_limit, clock=lambda: clock[0], sleep=sleep)
    http = create_http_client(META, transport=httpx.MockTransport(fake.handler), limiter=limiter)
    ctx = ShuttleContext(META, http=http)
    entity = entity_input(REPOSITORY, value)
    shuttle = GithubEmailDomainsShuttle(sleep=sleep, clock=lambda: clock[0], wall_clock=lambda: 0.0)
    found = await collect(shuttle, entity, ctx=ctx)
    assert_declared(META, found, entity)
    for finding in found:
        if isinstance(finding, EntityFinding):
            build_entity(finding.type, finding.value, finding.properties)
    text = repr(found) + repr(ctx.notes)
    for absent in (*ADDRESSES, "Alex Example", "Fix the widget", "renovate", "gmail.com"):
        assert absent not in text, absent
    return found, ctx


def edges(found: list[Finding]) -> dict[str, str | None]:
    return {
        f.target.value: f.note
        for f in found
        if isinstance(f, RelationshipFinding) and f.type == R.COMMIT_EMAILS_AT
    }


def test_meta_and_registration() -> None:
    assert META.name == "github-email-domains"
    assert META.input_types == {REPOSITORY}
    assert META.sensitivity is Sensitivity.ORGANIZATION
    assert META.output_entity_types == {DOMAIN}
    assert META.output_relationship_types == {R.COMMIT_EMAILS_AT}
    assert ShuttleRegistry.discover().get("github-email-domains") is GithubEmailDomainsShuttle


async def test_counts_per_domain() -> None:
    found, ctx = await run_shuttle(FakeGithub())
    assert [f.value for f in found if isinstance(f, EntityFinding)] == [
        "example.com",
        "example.net",
    ]
    assert edges(found) == {
        "example.com": "2 address(es) in 3 of the latest 8 commits, latest 2026-11-21",
        "example.net": "1 address(es) in 1 of the latest 8 commits, latest 2026-10-01",
    }
    assert NOTE_FREE_MAIL.format(count=1) in ctx.notes
    assert NOTE_LEFT_OUT.format(count=3) in ctx.notes


async def test_only_free_mail() -> None:
    found, ctx = await run_shuttle(FakeGithub([commit("lee@gmail.com", "2026-09-01T08:00:00Z")]))
    assert found == []
    assert NOTE_NONE in ctx.notes


async def test_subdomains_collapse_to_the_site() -> None:
    many = [commit(f"dev@team{n}.example.org", "2026-09-01T08:00:00Z") for n in range(60)]
    many += [commit(f"dev{n}@example.com", "2026-09-01T08:00:00Z") for n in range(3)]
    found, ctx = await run_shuttle(FakeGithub(many))
    # team<n>.example.org all share the registrable domain example.org.
    assert set(edges(found)) == {"example.org", "example.com"}
    assert NOTE_CAPPED.format(count=61, limit=MAX_DOMAINS) not in ctx.notes


async def test_unknown_repository() -> None:
    found, ctx = await run_shuttle(FakeGithub(httpx.Response(404, json={})))
    assert found == [] and ctx.notes == (NOTE_UNKNOWN,)


async def test_not_github() -> None:
    fake = FakeGithub()
    found, ctx = await run_shuttle(fake, "gitlab.com/example-org/widgets")
    assert found == [] and ctx.notes == (NOTE_NOT_GITHUB,) and fake.requests == []


async def test_unreadable_answer_fails() -> None:
    with pytest.raises(ShuttleFailedError) as info:
        await run_shuttle(FakeGithub({"not": "a list"}))
    assert info.value.reason is FailureReason.SOURCE_INVALID_RESPONSE
