"""The person footprint Shuttle against fake sources: no network.

The person is the fictional "Alex Example". Every account, article, case and
post below is fictional; ``PRIVATE`` stands for the things a source shows that
the Shuttle does not keep (a photo).
"""

import asyncio
from typing import Any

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
from nightloom_shuttle_person_footprint import PersonFootprintShuttle
from nightloom_shuttle_person_footprint.config import (
    COURTLISTENER_VARIABLE,
    REDDIT_ID_VARIABLE,
    REDDIT_SECRET_VARIABLE,
    RedditCredentials,
    load_courtlistener_token,
    load_reddit_credentials,
)
from nightloom_shuttle_person_footprint.names import is_usable, mentions_name, same_name
from nightloom_shuttle_person_footprint.shuttle import (
    EMAIL_NOTE,
    LEAD,
    NOTE_LEAD,
    NOTE_NAME,
    NOTE_NONE,
    PROFILE_NOTE,
)

PERSON = EntityType.PERSON
PROFILE = EntityType.SOCIAL_PROFILE
DOCUMENT = EntityType.DOCUMENT
URL = EntityType.URL
R = RelationType
NAME = "Alex Example"
PRIVATE = "PRIVATE-do-not-keep"
COURT_TOKEN = "0123456789abcdef0123456789abcdef01234567"
REDDIT = RedditCredentials(client_id="fake-client-id", client_secret="fake-client-secret")
REDDIT_ACCESS = "fake-access-token-value"

GITHUB_USERS: dict[str, dict[str, Any]] = {
    "aexample": {
        "login": "aexample",
        "type": "User",
        "name": "Alex Example",
        "company": "Example Ltd",
        "blog": "https://alex.example.org",
        "bio": "Security engineer",
        "location": "Exampleville",
        "email": "alex@example.org",
        "created_at": "2020-01-02T03:04:05Z",
        "followers": 12,
        "public_repos": 3,
        "avatar_url": f"https://avatars.example.org/{PRIVATE}",
    },
    "alexq": {"login": "alexq", "type": "User", "name": "Alex Q. Example"},
    "example-bot": {"login": "example-bot", "type": "Organization", "name": "Alex Example"},
}
BLUESKY_ACTORS = [
    {"handle": "alex.example.org", "displayName": "Alex Example 🚀",
     "description": "Keys and locks", "createdAt": "2024-11-06T12:47:31.285Z", "labels": []},
    {"handle": "hidden.example.org", "displayName": "Alex Example",
     "labels": [{"val": "!no-unauthenticated"}]},
    {"handle": "institute.example.org", "displayName": "Alex Example Institute"},
    {"handle": "bad handle/../x", "displayName": "Alex Example"},
]  # fmt: skip
MASTODON_ACCOUNTS = [
    {"display_name": "Alex Example", "url": "https://social.example.org/@alex",
     "note": "<p>Talks &amp; tools</p>", "created_at": "2023-04-12T00:00:00.000Z",
     "followers_count": 157},
    {"display_name": "Alex Example", "url": "https://social.example.org/@optout", "noindex": True},
    {"display_name": "Alex Example", "url": "https://social.example.org/@bot", "bot": True},
    {"display_name": "Someone Else", "url": "https://social.example.org/@else"},
]  # fmt: skip
WIKIDATA_SEARCH = [
    {"id": "Q100", "label": "Alex Example", "description": "fictional engineer"},
    {"id": "Q200", "label": "Alex Example", "description": "fictional painter (1800-1850)"},
    {"id": "Q300", "label": "Alex Example", "description": "a ship"},
    {"id": "Q400", "label": "Alex Example Prize"},
]


def _claims(*instance_of: str, dead: bool = False) -> dict[str, Any]:
    claims: dict[str, Any] = {
        "P31": [{"mainsnak": {"datavalue": {"value": {"id": item}}}} for item in instance_of]
    }
    if dead:
        claims["P570"] = [{"mainsnak": {}}]
    return {"claims": claims}


WIKIDATA_ENTITIES = {
    "Q100": _claims("Q5"),
    "Q200": _claims("Q5", dead=True),
    "Q300": _claims("Q11446"),
}
GDELT_ARTICLES = [
    {"url": "https://news.example.org/2026/alex-example-joins", "domain": "news.example.org",
     "title": "Example Ltd names Alex Example as CISO", "seendate": "20261021T140000Z"},
    {"url": "javascript:alert(1)", "title": "not a web address", "domain": "x.example.org"},
]  # fmt: skip
HN_HITS = [
    {"objectID": "17797003", "title": "Alex Example's talk on key rotation", "author": "hn_reader",
     "created_at": "2018-08-20T00:29:44Z"},
    {"objectID": "17797004", "title": "An example by Alex", "created_at": "2018-08-21T00:00:00Z"},
]  # fmt: skip
COURT_RESULTS = {
    "o": [
        {"caseName": "Example Ltd v. Alex Example",
         "court": "Court of Appeals for the Ninth Circuit",
         "dateFiled": "2021-05-06", "docketNumber": "20-12345",
         "absolute_url": "/opinion/123/example-ltd-v-alex-example/",
         "snippet": "the <mark>Alex Example</mark> appeal is denied"},
    ],
    "r": [
        {"caseName": "Alex Example", "court": "United States Bankruptcy Court, D. Example",
         "dateFiled": "2019-01-01", "docket_absolute_url": "/docket/9/alex-example/"},
        {"caseName": "Doe v. Example", "court": "District Court, D. Example",
         "dateFiled": "2022-02-03", "docketNumber": "1:22-cv-00001",
         "docket_absolute_url": "/docket/10/doe-v-example/"},
    ],
}  # fmt: skip
REDDIT_CHILDREN = [
    {"kind": "t3", "data": {"title": "AMA with Alex Example, CISO at Example Ltd",
                            "permalink": "/r/netsec/comments/abc123/ama_with_alex_example/",
                            "subreddit": "netsec", "created_utc": 1_700_000_000.0,
                            "author": "netsec_mod", "selftext": "Ask me anything."}},
    {"kind": "t3", "data": {"title": "Alex Example", "over_18": True, "subreddit": "x",
                            "permalink": "/r/xx/comments/abc124/alex_example/"}},
    {"kind": "t3", "data": {"title": "An unrelated example", "subreddit": "netsec",
                            "permalink": "/r/netsec/comments/abc125/unrelated/"}},
]  # fmt: skip


class FakeTime:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds


class FakeSources:
    """Answers for every host the Shuttle may ask; ``down`` hosts answer 503."""

    def __init__(self, *, down: frozenset[str] = frozenset(), empty: bool = False) -> None:
        self.down = down
        self.empty = empty
        self.requests: list[httpx.Request] = []

    @property
    def hosts(self) -> set[str]:
        return {request.url.host for request in self.requests}

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.headers["User-Agent"].startswith("Nightloom/")
        host, path, params = request.url.host, request.url.path, request.url.params
        if host in self.down or "*" in self.down:
            return httpx.Response(503)
        if host == "api.github.com":
            if path == "/search/users":
                assert params["q"].endswith('" in:name type:user')
                items = [] if self.empty else [{"login": login} for login in GITHUB_USERS]
                return httpx.Response(200, json={"items": items})
            user = GITHUB_USERS.get(path.removeprefix("/users/"))
            return httpx.Response(404) if user is None else httpx.Response(200, json=user)
        if host == "public.api.bsky.app":
            return httpx.Response(200, json={"actors": [] if self.empty else BLUESKY_ACTORS})
        if host == "mastodon.social":
            assert params["type"] == "accounts"
            return httpx.Response(200, json={"accounts": [] if self.empty else MASTODON_ACCOUNTS})
        if host == "www.wikidata.org":
            if params["action"] == "wbsearchentities":
                return httpx.Response(200, json={"search": [] if self.empty else WIKIDATA_SEARCH})
            assert params["ids"] == "Q100|Q200|Q300|Q400"
            return httpx.Response(200, json={"entities": WIKIDATA_ENTITIES})
        if host == "api.gdeltproject.org":
            assert params["query"].startswith('"') and params["query"].endswith('"')
            return httpx.Response(200, json={} if self.empty else {"articles": GDELT_ARTICLES})
        if host == "hn.algolia.com":
            assert params["tags"] == "story"
            return httpx.Response(200, json={"hits": [] if self.empty else HN_HITS})
        if host == "www.courtlistener.com":
            assert request.headers["Authorization"] == f"Token {COURT_TOKEN}"
            results = [] if self.empty else COURT_RESULTS[params["type"]]
            return httpx.Response(200, json={"count": len(results), "results": results})
        if host == "www.reddit.com":
            assert request.method == "POST" and path == "/api/v1/access_token"
            assert request.headers["Authorization"].startswith("Basic ")
            return httpx.Response(200, json={"access_token": REDDIT_ACCESS, "token_type": "bearer"})
        if host == "oauth.reddit.com":
            assert request.headers["Authorization"] == f"Bearer {REDDIT_ACCESS}"
            children = [] if self.empty else REDDIT_CHILDREN
            return httpx.Response(200, json={"data": {"children": children}})
        raise AssertionError(f"unexpected host {host}")


async def run_shuttle(
    name: str = NAME,
    *,
    fake: FakeSources | None = None,
    credentials: bool = True,
    cancel_event: asyncio.Event | None = None,
) -> tuple[list[Finding], ShuttleContext, FakeSources, EntityInput]:
    fake = fake or FakeSources()
    time = FakeTime()
    meta = PersonFootprintShuttle.meta
    assert meta.rate_limit is not None
    limiter = HostRateLimiter(meta.rate_limit, clock=time, sleep=time.sleep)
    http = create_http_client(meta, transport=httpx.MockTransport(fake.handler), limiter=limiter)
    ctx = ShuttleContext(meta, http=http, cancel_event=cancel_event)
    shuttle = PersonFootprintShuttle(
        courtlistener_token=COURT_TOKEN if credentials else None,
        reddit=REDDIT if credentials else None,
        use_environment=False,
        sleep=time.sleep,
        clock=time,
    )
    entity = entity_input(PERSON, name)
    found = await collect(shuttle, entity, ctx=ctx)
    assert_declared(meta, found, entity)
    for finding in found:
        if isinstance(finding, EntityFinding):
            build_entity(finding.type, finding.value, finding.properties)
    everything = repr(found) + repr(ctx.notes)
    for secret in (PRIVATE, COURT_TOKEN, REDDIT.client_secret, REDDIT_ACCESS):
        assert secret not in everything
    return found, ctx, fake, entity


def entities(found: list[Finding], kind: EntityType) -> dict[str, EntityFinding]:
    return {f.value: f for f in found if isinstance(f, EntityFinding) and f.type == kind}


def relationships(found: list[Finding], kind: RelationType) -> list[RelationshipFinding]:
    return [f for f in found if isinstance(f, RelationshipFinding) and f.type == kind]


def test_meta_and_registration() -> None:
    meta = PersonFootprintShuttle.meta
    assert meta.name == "person-footprint"
    assert meta.input_types == {PERSON}
    assert meta.sensitivity is Sensitivity.PERSON
    assert meta.output_entity_types == {PROFILE, EntityType.EMAIL, DOCUMENT, URL}
    assert meta.output_relationship_types == {R.ACCOUNT_OF, R.MENTIONS}
    assert meta.pivots is False
    assert (meta.default_admiralty, meta.default_confidence) == LEAD
    assert ShuttleRegistry.discover().get("person-footprint") is PersonFootprintShuttle


async def test_finds_profiles_with_the_name() -> None:
    found, ctx, _, entity = await run_shuttle()
    profiles = entities(found, PROFILE)
    assert set(profiles) == {
        "https://github.com/aexample",
        "https://bsky.app/profile/alex.example.org",
        "https://social.example.org/@alex",
        # Flagged signed-in-only and noindex: kept like any other result.
        "https://bsky.app/profile/hidden.example.org",
        "https://social.example.org/@optout",
        # A middle initial, and the name inside a longer one: leads like the rest.
        "https://github.com/alexq",
        "https://bsky.app/profile/institute.example.org",
    }
    assert profiles["https://github.com/aexample"].properties == {
        "platform": "GitHub",
        "profile_url": "https://github.com/aexample",
        "display_name": "Alex Example",
        "company": "Example Ltd",
        "website": "https://alex.example.org",
        "created_at": "2020-01-02T03:04:05+00:00",
        "followers": 12,
        "public_repos": 3,
    }
    assert profiles["https://social.example.org/@alex"].properties == {
        "platform": "Mastodon",
        "profile_url": "https://social.example.org/@alex",
        "display_name": "Alex Example",
        "created_at": "2023-04-12T00:00:00.000+00:00",
        "followers": 157,
    }
    links = relationships(found, R.ACCOUNT_OF)
    assert {link.source.value for link in links} == {*profiles, "alex@example.org"}
    assert all(link.target == entity.ref for link in links)
    notes = {link.source.value: link.note for link in links}
    assert notes["https://github.com/aexample"] == (
        f"{PROFILE_NOTE}. Location: Exampleville. Bio: Security engineer"
    )
    bluesky = "https://bsky.app/profile/alex.example.org"
    assert notes[bluesky] == f"{PROFILE_NOTE}. Bio: Keys and locks"
    assert notes["https://social.example.org/@alex"] == f"{PROFILE_NOTE}. Bio: Talks & tools"
    assert notes["https://social.example.org/@optout"] == PROFILE_NOTE
    # The public email address of the GitHub profile, as a lead of its own.
    assert set(entities(found, EntityType.EMAIL)) == {"alex@example.org"}
    assert notes["alex@example.org"] == EMAIL_NOTE.format(platform="GitHub")
    assert NOTE_LEAD in ctx.notes
    assert not any(note.startswith("Left out") for note in ctx.notes)


async def test_finds_mentions() -> None:
    found, ctx, _, entity = await run_shuttle()
    documents = entities(found, DOCUMENT)
    urls = entities(found, URL)
    assert set(documents) == {
        "Alex Example: fictional engineer (Wikidata)",
        "Alex Example: fictional painter (1800-1850) (Wikidata)",
        "Alex Example (United States Bankruptcy Court, D. Example, 2019-01-01)",
        "Alex Example (Reddit)",
        "Example Ltd names Alex Example as CISO (news.example.org, 2026-10-21)",
        "Alex Example's talk on key rotation (Hacker News, 2018-08-20)",
        "Example Ltd v. Alex Example, No. 20-12345 "
        "(Court of Appeals for the Ninth Circuit, 2021-05-06)",
        "Doe v. Example, No. 1:22-cv-00001 (District Court, D. Example, 2022-02-03)",
        "AMA with Alex Example, CISO at Example Ltd (r/netsec, 2023-11-14)",
    }
    assert set(urls) == {
        "https://www.wikidata.org/wiki/Q100",
        "https://www.wikidata.org/wiki/Q200",
        "https://www.courtlistener.com/docket/9/alex-example/",
        "https://www.reddit.com/r/xx/comments/abc124/alex_example/",
        "https://news.example.org/2026/alex-example-joins",
        "https://news.ycombinator.com/item?id=17797003",
        "https://www.courtlistener.com/opinion/123/example-ltd-v-alex-example/",
        "https://www.courtlistener.com/docket/10/doe-v-example/",
        "https://www.reddit.com/r/netsec/comments/abc123/ama_with_alex_example/",
    }
    mentions = relationships(found, R.MENTIONS)
    about = [link for link in mentions if link.target == entity.ref]
    published = [link for link in mentions if link.target.type == URL]
    assert {link.source.value for link in about} == set(documents)
    assert {link.target.value for link in published} == set(urls)
    assert all("may be about someone else" in (link.note or "") for link in about)
    # Who posted it and the start of its text, where the source shows them.
    said = {link.source.value: link.note or "" for link in about}
    reddit = "AMA with Alex Example, CISO at Example Ltd (r/netsec, 2023-11-14)"
    assert said[reddit].endswith("Posted by u/netsec_mod. Text: Ask me anything.")
    hacker_news = "Alex Example's talk on key rotation (Hacker News, 2018-08-20)"
    assert said[hacker_news].endswith("Posted by hn_reader")
    assert any(note.endswith("Text: the Alex Example appeal is denied") for note in said.values())
    # A bankruptcy case, an adult post and a dead namesake are kept like the rest.
    assert "Found 7 profile(s) with this name and 9 mention(s) of it." in ctx.notes


async def test_endpoints_come_before_their_relationships() -> None:
    found, _, _, entity = await run_shuttle()
    seen = {(entity.type, entity.value)}
    for finding in found:
        if isinstance(finding, EntityFinding):
            seen.add((finding.type, finding.value))
        else:
            assert (finding.source.type, finding.source.value) in seen
            assert (finding.target.type, finding.target.value) in seen


async def test_without_credentials_court_records_and_reddit_are_not_asked() -> None:
    found, ctx, fake, _ = await run_shuttle(credentials=False)
    assert not fake.hosts & {"www.courtlistener.com", "www.reddit.com", "oauth.reddit.com"}
    assert len(entities(found, DOCUMENT)) == 4
    assert any(
        note.startswith("Not asked, no credentials configured: CourtListener (court records), "
                        "Reddit.")
        for note in ctx.notes
    )  # fmt: skip


@pytest.mark.parametrize(
    "name", ["Al", 'Alex" OR site:example.org', "Alex -site:example.org", "Alex (admin)"]
)
async def test_an_unusable_name_is_never_sent(name: str) -> None:
    found, ctx, fake, _ = await run_shuttle(name)
    assert found == []
    assert fake.requests == []
    assert ctx.notes == (NOTE_NAME,)


async def test_nothing_found() -> None:
    found, ctx, _, _ = await run_shuttle(fake=FakeSources(empty=True))
    assert found == []
    assert NOTE_NONE in ctx.notes


async def test_a_source_that_is_down_is_noted_and_the_rest_kept() -> None:
    fake = FakeSources(down=frozenset({"api.gdeltproject.org", "public.api.bsky.app"}))
    found, ctx, _, _ = await run_shuttle(fake=fake)
    assert "https://github.com/aexample" in entities(found, PROFILE)
    assert "2 source(s) did not answer clearly: Bluesky, GDELT news." in ctx.notes


async def test_fails_when_no_source_answers() -> None:
    with pytest.raises(ShuttleFailedError) as error:
        await run_shuttle(fake=FakeSources(down=frozenset({"*"})))
    assert error.value.reason is FailureReason.SOURCE_UNAVAILABLE


async def test_cancelled_before_any_request() -> None:
    event = asyncio.Event()
    event.set()
    fake = FakeSources()
    with pytest.raises(JobCancelledError):
        await run_shuttle(fake=fake, cancel_event=event)
    assert fake.requests == []


async def test_only_known_hosts_are_asked_and_redirects_are_not_followed() -> None:
    _, _, fake, _ = await run_shuttle()
    assert fake.hosts == {
        "api.github.com",
        "public.api.bsky.app",
        "mastodon.social",
        "www.wikidata.org",
        "api.gdeltproject.org",
        "hn.algolia.com",
        "www.courtlistener.com",
        "www.reddit.com",
        "oauth.reddit.com",
    }


def test_names() -> None:
    assert is_usable("Alex Example")
    assert is_usable("Zoë O'Example-Smith")
    assert is_usable("Alex")
    assert is_usable("alex_example99")
    assert not is_usable("Al")
    assert not is_usable('Alex" OR x')
    assert not is_usable("x" * 60 + " " + "y" * 60)
    assert same_name("ALEX  example ✨", "Alex Example")
    assert same_name("Alex Q. Example", "Alex Example")
    assert same_name("Dr Alex Example", "Alex Example")
    assert not same_name("Example Alex", "Alex Example")
    assert not same_name("Alex", "Alex Example")
    assert mentions_name("Why Alex Example's talk matters", "Alex Example")
    assert not mentions_name("Example, Alex", "Alex Example")
    assert not mentions_name("Alexander Example", "Alex Example")


def test_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    for variable in (COURTLISTENER_VARIABLE, REDDIT_ID_VARIABLE, REDDIT_SECRET_VARIABLE):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.delenv("NIGHTLOOM_GITHUB_TOKEN", raising=False)
    assert load_courtlistener_token() is None
    assert load_reddit_credentials() is None
    PersonFootprintShuttle.check_configuration()

    monkeypatch.setenv(COURTLISTENER_VARIABLE, COURT_TOKEN)
    monkeypatch.setenv(REDDIT_ID_VARIABLE, REDDIT.client_id)
    monkeypatch.setenv(REDDIT_SECRET_VARIABLE, REDDIT.client_secret)
    assert load_courtlistener_token() == COURT_TOKEN
    assert load_reddit_credentials() == REDDIT
    assert REDDIT.client_secret not in repr(load_reddit_credentials())

    monkeypatch.setenv(COURTLISTENER_VARIABLE, "not-a-token")
    with pytest.raises(ShuttleConfigurationError, match=COURTLISTENER_VARIABLE):
        PersonFootprintShuttle.check_configuration()
    monkeypatch.setenv(COURTLISTENER_VARIABLE, "")
    monkeypatch.setenv(REDDIT_SECRET_VARIABLE, "")
    with pytest.raises(ShuttleConfigurationError, match="or neither"):
        load_reddit_credentials()
