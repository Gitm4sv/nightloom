"""The dark web mentions Shuttle against fake onion sites and a fake Tor proxy: no network.

Every site, title and address is fictional. The fake search engine answers
in the shape of Ahmia's results page (a hidden form field, redirect links,
a list item per result); the fake forum in the shape of a classic board
(a table row per thread).
"""

import asyncio
import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from nightloom_core.entities import EntityType, Sensitivity, build_entity
from nightloom_core.relationships import RelationType
from nightloom_sdk import (
    EntityFinding,
    FailureReason,
    Finding,
    JobCancelledError,
    RelationshipFinding,
    ShuttleConfigurationError,
    ShuttleContext,
    ShuttleFailedError,
)
from nightloom_sdk.http import DestinationNotAllowedError
from nightloom_sdk.ratelimit import HostRateLimiter
from nightloom_sdk.registry import ShuttleRegistry
from nightloom_sdk.testing import assert_declared, collect, entity_input, fake_context
from nightloom_shuttle_darkweb import DarkwebMentionsShuttle
from nightloom_shuttle_darkweb.config import (
    AHMIA,
    AHMIA_HOST,
    AHMIA_VARIABLE,
    FORUM,
    SEARCH,
    SOURCES_VARIABLE,
    TOR_VARIABLE,
    Source,
    TorProxy,
    configured_sources,
    is_onion_host,
    load_ahmia_enabled,
    load_sources,
    load_tor_proxy,
)
from nightloom_shuttle_darkweb.pages import (
    CONTEXT_LIMIT,
    MAX_MENTIONS_PER_SOURCE,
    TITLE_MAX_LENGTH,
    clean_title,
    clean_url,
    extract_mentions,
    form_fields,
    links,
    result_url,
    search_url,
    term_pattern,
)
from nightloom_shuttle_darkweb.shuttle import (
    MAX_PAGE_BYTES,
    NOTE_CUT,
    NOTE_ELSEWHERE,
    NOTE_LEAD,
    NOTE_NO_SOURCES,
    NOTE_NO_TOR,
    NOTE_NONE,
    NOTE_TERM,
    PUBLISHED_NOTE,
    RETRY_AFTER_SECONDS,
    search_term,
)
from nightloom_shuttle_darkweb.tor import (
    OnionNetworkBackend,
    TorUnavailableError,
    create_onion_client,
)

DOMAIN = EntityType.DOMAIN
ORGANIZATION = EntityType.ORGANIZATION
DOCUMENT = EntityType.DOCUMENT
URL = EntityType.URL
META = DarkwebMentionsShuttle.meta


def onion(letter: str) -> str:
    return letter * 56 + ".onion"


LEAK = onion("b")
MARKET = onion("c")
OTHER = onion("d")
BOARD = onion("f")
COOKIE = "session=opaque-session-value"
SESSION = "a" * 32
SNIPPET = "all of example.com"
BOARD_SOURCE = Source(
    name="Example Board",
    kind=FORUM,
    search_url=f"http://{BOARD}/search.php?keywords={{query}}",
    cookie=COOKIE,
)

AHMIA_HOME = """
<html><body><form id="searchForm" action="/search/" method="get">
<input id="id_q" type="search" name="q"><input type="hidden" name="a1b2c3" value="d4e5f6">
<input type="submit" value="Search"></form></body></html>
"""


def ahmia_result(target: str, title: str, text: str = "") -> str:
    return f"""
      <li class="result"><h4>
        <a href="/search/redirect?search_term=example.com&redirect_url={target}">
          {title}
        </a></h4>
        <p>{text}</p><cite>{target.split("/")[2]}</cite>
      </li>"""


AHMIA_RESULTS = f"""
<html><head><style>a {{ color: red }}</style><script>var x = "<a href='http://{OTHER}/'>";</script>
</head><body><a href="/">Ahmia</a> <a href="/search/?q=example.com&amp;page=2">More</a>
<ol class="searchResults">
{ahmia_result(f"http://{LEAK}/post/7?sid={SESSION}#top", "Example Corp full dump", SNIPPET)}
{ahmia_result(f"http://{MARKET}/item.php?id=219&amp;page=item", "Access for sale: EXAMPLE.COM vpn")}
{ahmia_result(f"http://{LEAK}/post/9", "admin@example.com:hunter2 and more", "combo list")}
{ahmia_result(f"http://{OTHER}/about", "Notexample.com fan page", "about notexample.com")}
{ahmia_result(f"http://{LEAK}/post/7", "Example Corp full dump (again)", "example.com")}
{ahmia_result("https://clearnet.example.net/", "example.com on the clear web")}
</ol></body></html>
"""

BOARD_RESULTS = f"""
<html><body><div id="nav"><a href="/index.php">Home</a>
<a href="search.php?keywords=example.com&page=2">Next</a></div>
<table>
<tr><td><a href="showthread.php?tid=41&highlight=example.com">Selling example.com database</a></td>
    <td>by <a href="member.php?uid=5">seller</a></td></tr>
<tr><td><a href="showthread.php?tid=42">Fresh logs</a></td><td>includes www.example.com</td></tr>
<tr><td><a href="showthread.php?tid=43">Unrelated thread</a></td><td>nothing here</td></tr>
<tr><td><a href="http://{OTHER}/mirror">example.com mirror elsewhere</a></td></tr>
</table></body></html>
"""

Reply = str | httpx.Response | Exception


class FakeTime:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class FakeOnions:
    """Onion sites by ``host + path``; a list answers in turn, then repeats its last item."""

    def __init__(self, routes: dict[str, Reply | list[Reply]] | None = None) -> None:
        self.routes: dict[str, Reply | list[Reply]] = {
            f"{AHMIA_HOST}/": AHMIA_HOME,
            f"{AHMIA_HOST}/search/": AHMIA_RESULTS,
            f"{BOARD}/search.php": BOARD_RESULTS,
        }
        self.routes.update(routes or {})
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        reply = self.routes.get(f"{request.url.host}{request.url.path}", httpx.Response(404))
        if isinstance(reply, list):
            reply = reply.pop(0) if len(reply) > 1 else reply[0]
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, str):
            return httpx.Response(200, text=reply, headers={"Content-Type": "text/html"})
        return reply

    def to(self, host: str) -> list[httpx.Request]:
        return [request for request in self.requests if request.url.host == host]


class Run:
    def __init__(self, findings: list[Finding], ctx: ShuttleContext, time: FakeTime) -> None:
        self.findings = findings
        self.notes = ctx.notes
        self.time = time

    def values(self, entity_type: EntityType) -> list[str]:
        return [
            finding.value
            for finding in self.findings
            if isinstance(finding, EntityFinding) and finding.type == entity_type
        ]

    @property
    def relationships(self) -> list[RelationshipFinding]:
        return [f for f in self.findings if isinstance(f, RelationshipFinding)]


async def run(
    sites: FakeOnions,
    *,
    sources: tuple[Source, ...] = (AHMIA,),
    entity_type: EntityType = DOMAIN,
    value: str = "example.com",
    cancelled: bool = False,
) -> Run:
    time = FakeTime()
    http = create_onion_client(
        META,
        TorProxy("127.0.0.1", 9),
        transport=httpx.MockTransport(sites.handler),
        limiter=HostRateLimiter(META.rate_limit, clock=time, sleep=time.sleep),  # type: ignore[arg-type]
    )
    shuttle = DarkwebMentionsShuttle(http=http, sources=sources, sleep=time.sleep)
    ctx = fake_context(META, cancelled=cancelled)
    entity = entity_input(entity_type, value)
    try:
        findings = await collect(shuttle, entity, ctx=ctx)
    finally:
        await http.aclose()
    assert_declared(META, findings, entity)
    return Run(findings, ctx, time)


# --- metadata -----------------------------------------------------------------------------


def test_metadata() -> None:
    ShuttleRegistry([DarkwebMentionsShuttle])
    assert META.name == "darkweb-mentions"
    assert META.input_types == {DOMAIN, ORGANIZATION}
    assert META.sensitivity is Sensitivity.ORGANIZATION
    assert META.pivots is False
    assert META.default_admiralty == "C4"
    assert "account" in (META.usage_note or "")


def test_search_term() -> None:
    assert search_term(entity_input(DOMAIN, "Example.COM")) == "example.com"
    assert search_term(entity_input(ORGANIZATION, "Example   Corp")) == "Example Corp"
    assert search_term(entity_input(ORGANIZATION, "ABC")) is None
    assert search_term(entity_input(ORGANIZATION, "a & b.")) is None
    assert search_term(entity_input(ORGANIZATION, "x" * 101)) is None


# --- the built-in search engine -------------------------------------------------------------


async def test_search_engine_results_that_show_the_name() -> None:
    sites = FakeOnions()
    result = await run(sites)

    home, search = sites.to(AHMIA_HOST)
    assert home.url.path == "/"
    assert dict(search.url.params) == {"q": "example.com", "a1b2c3": "d4e5f6"}
    assert all(request.method == "GET" for request in sites.requests)
    assert "Cookie" not in search.headers
    assert search.headers["User-Agent"].startswith("Nightloom/")
    # One request every five seconds per host.
    assert result.time.sleeps == [5.0]

    assert result.values(URL) == [
        f"http://{LEAK}/post/7",
        f"http://{MARKET}/item.php?id=219&page=item",
        f"http://{LEAK}/post/9",
    ]
    assert result.values(DOCUMENT) == [
        "Example Corp full dump (Ahmia, dark web)",
        "Access for sale: EXAMPLE.COM vpn (Ahmia, dark web)",
        "[email] and more (Ahmia, dark web)",
    ]
    for finding in result.findings:
        if isinstance(finding, EntityFinding):
            build_entity(finding.type, finding.value, finding.properties or {})
    to_input, to_url = result.relationships[:2]
    assert to_input.type is RelationType.MENTIONS
    assert to_input.target.value == "example.com"
    assert "Ahmia (dark web search engine)" in (to_input.note or "")
    assert to_url.target.value == f"http://{LEAK}/post/7"
    assert to_url.note == PUBLISHED_NOTE
    assert NOTE_ELSEWHERE.format(count=1) in result.notes
    assert NOTE_LEAD in result.notes
    assert any(
        note.startswith("Asked 1 dark web source(s) over Tor: Ahmia") for note in result.notes
    )


async def test_nothing_leaked_is_kept() -> None:
    result = await run(FakeOnions())
    kept = json.dumps([finding.model_dump(mode="json") for finding in result.findings])
    kept += " ".join(result.notes)
    for secret in ("hunter2", "admin@", "combo list", SESSION, SNIPPET):
        assert secret not in kept


async def test_an_organization_is_matched_as_a_phrase() -> None:
    page = f"""<ul>
      <li><a href="http://{LEAK}/1">EXAMPLE   corp breach</a></li>
      <li><a href="http://{LEAK}/2">Example Corporation</a></li>
      <li><a href="http://{LEAK}/3">Thread</a> naming example corp inside</li></ul>"""
    sites = FakeOnions({f"{AHMIA_HOST}/search/": page})
    result = await run(sites, entity_type=ORGANIZATION, value="Example Corp")
    assert sites.to(AHMIA_HOST)[1].url.params["q"] == "Example Corp"
    assert result.values(URL) == [f"http://{LEAK}/1", f"http://{LEAK}/3"]


async def test_no_result() -> None:
    result = await run(FakeOnions({f"{AHMIA_HOST}/search/": "<p>No results</p>"}))
    assert result.findings == []
    assert NOTE_NONE in result.notes


async def test_search_without_the_form_field() -> None:
    sites = FakeOnions({f"{AHMIA_HOST}/": "<html>no form today</html>"})
    result = await run(sites)
    assert dict(sites.to(AHMIA_HOST)[1].url.params) == {"q": "example.com"}
    assert len(result.values(URL)) == 3


# --- forums -------------------------------------------------------------------------------


async def test_forum_with_the_operators_session() -> None:
    sites = FakeOnions()
    result = await run(sites, sources=(BOARD_SOURCE,))
    (request,) = sites.requests
    assert request.headers["Cookie"] == COOKIE
    assert request.url.params["keywords"] == "example.com"
    assert result.values(URL) == [
        f"http://{BOARD}/showthread.php?tid=41",
        f"http://{BOARD}/showthread.php?tid=42",
    ]
    assert result.values(DOCUMENT) == [
        "Selling example.com database (Example Board, dark web)",
        "Fresh logs (Example Board, dark web)",
    ]
    assert "dark web forum, signed in" in (result.relationships[0].note or "")
    assert COOKIE not in " ".join(result.notes)
    assert not any("Ignored" in note for note in result.notes)


async def test_forum_with_a_result_pattern_and_user_agent() -> None:
    source = Source(
        name="Example Board",
        kind=FORUM,
        search_url=BOARD_SOURCE.search_url,
        result_pattern=load_sources_from(
            [{**BOARD_JSON, "result_pattern": r"showthread\.php\?tid=[0-9]+"}]
        )[0].result_pattern,
        user_agent="ExampleBrowser/1.0",
    )
    sites = FakeOnions()
    result = await run(sites, sources=(source,))
    assert sites.requests[0].headers["User-Agent"] == "ExampleBrowser/1.0"
    assert [url.rsplit("=", 1)[1] for url in result.values(URL)] == ["41", "42", "43"]
    assert "signed in" not in (result.relationships[0].note or "")


async def test_both_sources_and_one_address_once() -> None:
    engine_page = (
        f'<li><a href="http://{BOARD}/showthread.php?tid=41">example.com database</a></li>'
    )
    sites = FakeOnions({f"{AHMIA_HOST}/search/": engine_page})
    result = await run(sites, sources=(AHMIA, BOARD_SOURCE))
    assert result.values(URL) == [
        f"http://{BOARD}/showthread.php?tid=41",
        f"http://{BOARD}/showthread.php?tid=42",
    ]
    assert not [request for request in sites.to(AHMIA_HOST) if "Cookie" in request.headers]


@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(403),
        httpx.Response(401),
        httpx.Response(302, headers={"Location": "/member.php?action=login"}),
        httpx.Response(302, headers={"Location": f"http://{BOARD}/login/"}),
    ],
)
async def test_a_source_that_wants_a_sign_in(reply: httpx.Response) -> None:
    sites = FakeOnions(
        {
            f"{BOARD}/search.php": reply,
            f"{BOARD}/member.php": "<form>sign in</form>",
            f"{BOARD}/login/": "<form>sign in</form>",
        }
    )
    result = await run(sites, sources=(AHMIA, BOARD_SOURCE))
    assert len(result.values(URL)) == 3
    assert any(
        note.startswith("1 source(s) want a sign-in") and "Example Board" in note
        for note in result.notes
    )


async def test_the_cookie_never_follows_a_redirect_to_another_host() -> None:
    sites = FakeOnions(
        {f"{BOARD}/search.php": httpx.Response(302, headers={"Location": f"http://{OTHER}/x"})}
    )
    with pytest.raises(ShuttleFailedError) as failure:
        await run(sites, sources=(BOARD_SOURCE,))
    assert failure.value.reason is FailureReason.SOURCE_UNAVAILABLE
    assert sites.to(OTHER) == []


async def test_redirects_on_the_same_host_are_followed() -> None:
    sites = FakeOnions(
        {
            f"{BOARD}/search.php": httpx.Response(302, headers={"Location": "/results.php?id=1"}),
            f"{BOARD}/results.php": BOARD_RESULTS,
        }
    )
    result = await run(sites, sources=(BOARD_SOURCE,))
    assert sites.requests[1].headers["Cookie"] == COOKIE
    assert len(result.values(URL)) == 2


async def test_endless_redirects() -> None:
    loop = httpx.Response(302, headers={"Location": "/search.php?again=1"})
    sites = FakeOnions({f"{BOARD}/search.php": loop})
    with pytest.raises(ShuttleFailedError):
        await run(sites, sources=(BOARD_SOURCE,))
    assert len(sites.requests) == 4


# --- errors -------------------------------------------------------------------------------


async def test_retry_then_answer() -> None:
    sites = FakeOnions({f"{BOARD}/search.php": [httpx.Response(503), BOARD_RESULTS]})
    result = await run(sites, sources=(BOARD_SOURCE,))
    assert len(sites.requests) == 2
    assert RETRY_AFTER_SECONDS in result.time.sleeps
    assert len(result.values(URL)) == 2


async def test_network_error_then_answer() -> None:
    sites = FakeOnions({f"{BOARD}/search.php": [httpx.ConnectError("down"), BOARD_RESULTS]})
    assert len((await run(sites, sources=(BOARD_SOURCE,))).values(URL)) == 2


@pytest.mark.parametrize(
    "reply", [httpx.Response(503), httpx.Response(410), httpx.ReadTimeout("slow")]
)
async def test_an_unclear_source_is_named_and_the_rest_counts(reply: Reply) -> None:
    sites = FakeOnions({f"{BOARD}/search.php": reply})
    result = await run(sites, sources=(AHMIA, BOARD_SOURCE))
    assert len(result.values(URL)) == 3
    assert "1 source(s) did not answer clearly: Example Board." in result.notes


async def test_no_source_answered() -> None:
    sites = FakeOnions({f"{AHMIA_HOST}/": httpx.Response(500)})
    with pytest.raises(ShuttleFailedError) as failure:
        await run(sites)
    assert failure.value.reason is FailureReason.SOURCE_UNAVAILABLE


async def test_tor_is_not_running() -> None:
    sites = FakeOnions({f"{AHMIA_HOST}/": TorUnavailableError("no proxy")})
    time = FakeTime()
    http = create_onion_client(
        META, TorProxy("127.0.0.1", 9), transport=httpx.MockTransport(sites.handler)
    )
    ctx = fake_context(META)
    shuttle = DarkwebMentionsShuttle(http=http, sources=(AHMIA,), sleep=time.sleep)
    with pytest.raises(ShuttleFailedError) as failure:
        await collect(shuttle, entity_input(DOMAIN, "example.com"), ctx=ctx)
    assert failure.value.reason is FailureReason.SOURCE_UNAVAILABLE
    assert ctx.notes == (NOTE_NO_TOR,)
    assert len(sites.requests) == 1


async def test_a_long_answer_is_read_in_part() -> None:
    first = f'<li><a href="http://{LEAK}/first">example.com first</a></li>'
    last = f'<li><a href="http://{LEAK}/last">example.com last</a></li>'
    page = first + "<p>" + "x" * MAX_PAGE_BYTES + "</p>" + last
    result = await run(FakeOnions({f"{AHMIA_HOST}/search/": page}))
    assert result.values(URL) == [f"http://{LEAK}/first"]
    assert NOTE_CUT.format(count=1, sources="Ahmia") in result.notes


async def test_an_unknown_charset() -> None:
    reply = httpx.Response(
        200, content=BOARD_RESULTS.encode(), headers={"Content-Type": "text/html; charset=nope"}
    )
    result = await run(FakeOnions({f"{BOARD}/search.php": reply}), sources=(BOARD_SOURCE,))
    assert len(result.values(URL)) == 2


async def test_unusable_name_and_no_sources() -> None:
    sites = FakeOnions()
    short = await run(sites, entity_type=ORGANIZATION, value="ABC")
    assert short.findings == [] and short.notes == (NOTE_TERM,)
    none = await run(sites, sources=())
    assert none.findings == [] and none.notes == (NOTE_NO_SOURCES,)
    assert sites.requests == []


async def test_cancelled() -> None:
    sites = FakeOnions()
    with pytest.raises(JobCancelledError):
        await run(sites, cancelled=True)
    assert sites.requests == []


async def test_sources_come_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(AHMIA_VARIABLE, "false")
    monkeypatch.delenv(SOURCES_VARIABLE, raising=False)
    ctx = fake_context(META)
    assert (
        await collect(DarkwebMentionsShuttle(), entity_input(DOMAIN, "example.com"), ctx=ctx) == []
    )
    assert ctx.notes == (NOTE_NO_SOURCES,)


# --- reading pages --------------------------------------------------------------------------


def test_links_and_their_blocks() -> None:
    page = (
        '<a href="/top">Top</a><div><ul><li><a href="/1">One</a> about one'
        '<li><a href="/2">Two <b>bold</b></a></ul><a href="/3">Loose</a></div>'
        '<a href="/open">never closed'
    )
    found = {link.href: link for link in links(page)}
    assert found["/top"].context == ""
    assert found["/1"].text == "One" and "about one" in found["/1"].context
    assert found["/2"].text == "Two bold"
    assert found["/3"].text == "Loose"
    assert found["/open"].text == "never closed"
    huge = f'<div><a href="/x">X</a>{"y" * (CONTEXT_LIMIT + 1)}</div>'
    assert links(huge)[0].context == ""
    assert links('<a>no address</a><script><a href="/s">s</a></script>') == []


def test_form_fields() -> None:
    assert form_fields(AHMIA_HOME, "q") == {"a1b2c3": "d4e5f6"}
    assert form_fields('<form><input name="other"></form>', "q") == {}
    assert form_fields('<input type="hidden" name="q" value="1">', "q") == {}


def test_term_pattern() -> None:
    matcher = term_pattern("example.com")
    for text in (
        "www.example.com",
        "admin@example.com",
        "see example.com.",
        "EXAMPLE.COM".casefold(),
    ):
        assert matcher.search(text)
    for text in ("notexample.com", "example.community", "exampleXcom".casefold()):
        assert not matcher.search(text)


def test_result_url() -> None:
    page = f"http://{BOARD}/search.php?keywords=x"
    assert result_url(page, "showthread.php?tid=1") == f"http://{BOARD}/showthread.php?tid=1"
    assert result_url(page, f"/r?url=http://{LEAK}/a?b=1&c=2") == f"http://{LEAK}/a?b=1&c=2"
    assert result_url(page, f"/r?u=http%3A%2F%2F{LEAK}%2Fa&x=1") == f"http://{LEAK}/a"
    assert (
        result_url(page, "/r?url=https://clearnet.example.net/")
        == f"http://{BOARD}/r?url=https://clearnet.example.net/"
    )
    for href in (
        "https://clearnet.example.net/",
        "mailto:a@example.com",
        "javascript:void(0)",
        f"http://user@{LEAK}/",
        "http://[bad",
    ):
        assert result_url(page, href) is None


def test_clean_url_and_title() -> None:
    matcher = term_pattern("example.com")
    url = f"http://{LEAK}/t.php?id=7&sid=abc&k={'0f' * 16}&highlight=x&q=example.com#post"
    assert clean_url(url, matcher) == f"http://{LEAK}/t.php?id=7"
    assert clean_url(f"http://{LEAK}/" + "a" * 2100, matcher) is None
    assert clean_url(f"http://{LEAK}:0/", matcher) is None
    assert clean_title("  jane.doe@example.com | pw123  leaked ") == "[email] leaked"
    assert clean_title("\x00 \n") is None
    long = clean_title("word " * 100)
    assert long is not None and len(long) <= TITLE_MAX_LENGTH and long.endswith("…")


def test_search_url() -> None:
    assert (
        search_url(BOARD_SOURCE, "Example & Co")
        == f"http://{BOARD}/search.php?keywords=Example+%26+Co"
    )
    path = Source(name="P", kind=SEARCH, search_url=f"http://{BOARD}/find/{{query}}")
    assert search_url(path, "a b", {"t": "1"}) == f"http://{BOARD}/find/a+b?t=1"


def test_mentions_are_capped_per_source() -> None:
    page = "".join(
        f'<li><a href="http://{LEAK}/{number}">example.com {number}</a></li>'
        for number in range(MAX_MENTIONS_PER_SOURCE + 5)
    )
    mentions, elsewhere = extract_mentions(
        f"http://{AHMIA_HOST}/search/", page, AHMIA, "example.com"
    )
    assert len(mentions) == MAX_MENTIONS_PER_SOURCE and elsewhere == 0


# --- configuration ----------------------------------------------------------------------------

BOARD_JSON: dict[str, Any] = {
    "name": "Example  Board",
    "kind": "forum",
    "search_url": f"http://{BOARD}/search.php?keywords={{query}}",
    "cookie": COOKIE,
}


def load_sources_from(value: Any) -> tuple[Source, ...]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv(SOURCES_VARIABLE, value if isinstance(value, str) else json.dumps(value))
        return load_sources()


def test_sources_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(SOURCES_VARIABLE, raising=False)
    monkeypatch.delenv(AHMIA_VARIABLE, raising=False)
    assert load_sources() == ()
    assert configured_sources() == (AHMIA,)
    (source,) = load_sources_from([BOARD_JSON])
    assert source.name == "Example Board" and source.host == BOARD and source.signed_in
    assert COOKIE not in repr(source)
    monkeypatch.setenv(SOURCES_VARIABLE, json.dumps([BOARD_JSON]))
    assert [source.name for source in configured_sources()] == ["Ahmia", "Example Board"]
    DarkwebMentionsShuttle.check_configuration()


@pytest.mark.parametrize(
    "value",
    [
        "not json",
        {"name": "x"},
        [BOARD_JSON] * 21,
        ["text"],
        [{**BOARD_JSON, "password": "x"}],
        [{**BOARD_JSON, "name": ""}],
        [{**BOARD_JSON, "name": "x" * 41}],
        [{**BOARD_JSON, "kind": "market"}],
        [{**BOARD_JSON, "search_url": None}],
        [{**BOARD_JSON, "search_url": f"http://{BOARD}/search"}],
        [{**BOARD_JSON, "search_url": "https://clearnet.example.net/?q={query}"}],
        [{**BOARD_JSON, "search_url": f"ftp://{BOARD}/?q={{query}}"}],
        [{**BOARD_JSON, "search_url": f"http://user@{BOARD}/?q={{query}}"}],
        [{**BOARD_JSON, "search_url": f"http://{BOARD}/?q={{query}} x"}],
        [{**BOARD_JSON, "search_url": f"http://{BOARD}:port/?q={{query}}"}],
        [{**BOARD_JSON, "search_url": f"http://{BOARD}/#{{query}}"}],
        [{**BOARD_JSON, "cookie": "a\r\nX-Injected: 1"}],
        [{**BOARD_JSON, "cookie": ""}],
        [{**BOARD_JSON, "user_agent": "ü"}],
        [{**BOARD_JSON, "result_pattern": "("}],
        [{**BOARD_JSON, "result_pattern": 5}],
        [BOARD_JSON, BOARD_JSON],
        [{**BOARD_JSON, "name": "ahmia"}],
    ],
)
def test_invalid_sources_are_refused_without_quoting_them(value: Any) -> None:
    with pytest.raises(ShuttleConfigurationError) as error:
        load_sources_from(value)
    assert SOURCES_VARIABLE in str(error.value)
    assert COOKIE not in str(error.value) and BOARD not in str(error.value)


def test_proxy_and_ahmia_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(TOR_VARIABLE, raising=False)
    assert load_tor_proxy() == TorProxy("tor", 9050)
    monkeypatch.setenv(TOR_VARIABLE, "socks5h://[::1]:9150/")
    assert load_tor_proxy() == TorProxy("::1", 9150)
    for bad in ("http://tor:9050", "socks5://tor", "socks5://tor:0", "socks5://tor:70000"):
        monkeypatch.setenv(TOR_VARIABLE, bad)
        with pytest.raises(ShuttleConfigurationError):
            load_tor_proxy()
    for value, expected in (("", True), ("TRUE", True), ("off", False), ("0", False)):
        monkeypatch.setenv(AHMIA_VARIABLE, value)
        assert load_ahmia_enabled() is expected
    monkeypatch.setenv(AHMIA_VARIABLE, "maybe")
    with pytest.raises(ShuttleConfigurationError):
        load_ahmia_enabled()


def test_onion_hosts() -> None:
    assert is_onion_host(AHMIA_HOST) and is_onion_host(f"WWW.{LEAK}")
    for host in (
        "example.com",
        "short.onion",
        "a" * 16 + ".onion",
        f"{LEAK}.example.com",
        "1" * 56 + ".onion",
        "",
    ):
        assert not is_onion_host(host)


# --- Tor ------------------------------------------------------------------------------------

Handler = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Any]


class FakeTor:
    """A SOCKS5 proxy on the loopback interface that answers every onion itself."""

    def __init__(
        self, *, greeting: bytes = b"\x05\x00", reply: bytes = b"\x05\x00\x00\x01" + bytes(6)
    ) -> None:
        self.greeting = greeting
        self.reply = reply
        self.asked: list[tuple[str, int]] = []
        self.port = 0

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            assert await reader.readexactly(3) == b"\x05\x01\x00"
            writer.write(self.greeting)
            if self.greeting == b"\x05\x00":
                head = await reader.readexactly(5)
                assert head[:4] == b"\x05\x01\x00\x03"
                name = await reader.readexactly(head[4])
                port = int.from_bytes(await reader.readexactly(2), "big")
                self.asked.append((name.decode(), port))
                writer.write(self.reply)
                if self.reply[1] == 0:
                    await reader.readuntil(b"\r\n\r\n")
                    body = b"hello from the onion"
                    writer.write(
                        b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%b"
                        % (len(body), body)
                    )
            await writer.drain()
        finally:
            writer.close()

    async def __aenter__(self) -> "FakeTor":
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *_: object) -> None:
        self._server.close()
        await self._server.wait_closed()


async def test_requests_go_through_the_proxy_by_name() -> None:
    async with FakeTor() as tor, create_onion_client(META, TorProxy("127.0.0.1", tor.port)) as http:
        response = await http.get(f"http://{LEAK}/page")
    assert response.text == "hello from the onion"
    assert tor.asked == [(LEAK, 80)]


async def test_a_reply_that_carries_a_name() -> None:
    reply = b"\x05\x00\x00\x03\x04host\x00\x50"
    async with (
        FakeTor(reply=reply) as tor,
        create_onion_client(META, TorProxy("127.0.0.1", tor.port)) as http,
    ):
        assert (await http.get(f"http://{LEAK}/")).status_code == 200


@pytest.mark.parametrize(
    "settings",
    [{"greeting": b"\x05\xff"}, {"reply": b"\x05\x04\x00\x01" + bytes(6)}, {"reply": b"\x05"}],
)
async def test_the_proxy_refuses(settings: dict[str, bytes]) -> None:
    async with (
        FakeTor(**settings) as tor,
        create_onion_client(META, TorProxy("127.0.0.1", tor.port)) as http,
    ):
        with pytest.raises(httpx.ConnectError) as error:
            await http.get(f"http://{LEAK}/")
    assert not isinstance(error.value, TorUnavailableError)


async def test_no_proxy_is_tor_unavailable() -> None:
    async with FakeTor() as tor:
        port = tor.port
    async with create_onion_client(META, TorProxy("127.0.0.1", port)) as http:
        with pytest.raises(TorUnavailableError):
            await http.get(f"http://{LEAK}/")


async def test_only_onion_hosts_are_reachable() -> None:
    async with FakeTor() as tor:
        async with create_onion_client(META, TorProxy("127.0.0.1", tor.port)) as http:
            for url in ("http://example.com/", "http://127.0.0.1/", "http://tor:9050/"):
                with pytest.raises(DestinationNotAllowedError):
                    await http.get(url)
        backend = OnionNetworkBackend(TorProxy("127.0.0.1", tor.port))
        with pytest.raises(DestinationNotAllowedError):
            await backend.connect_tcp("example.com", 80)
        with pytest.raises(DestinationNotAllowedError):
            await backend.connect_unix_socket("/var/run/docker.sock")
    assert tor.asked == []
