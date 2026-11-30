"""The dark web mentions Shuttle: where a domain or an organization is named on the dark web.

Run on a **Domain** or an **Organization**, it searches a list of onion
sites for the name, over Tor, and adds every result that shows it as a
**Document** that ``MENTIONS`` the input, with the **URL** (a .onion address)
where it is published. Leak posts, access sales and target lists name their
victims; this is how a defender learns of one.

**Sources** (:mod:`nightloom_shuttle_darkweb.config`): the Ahmia search
engine, built in, and the operator's own list of search engines and forums
(``NIGHTLOOM_DARKWEB_SOURCES``). A forum that needs an account is searched
with the session cookie of an account the operator holds there. The Shuttle
never signs in, registers, posts, votes, messages or buys, never solves a
CAPTCHA, and sends ordinary ``GET`` requests only: one search per source and
run (two for Ahmia, whose search form is read first).

**Tor** (:mod:`nightloom_shuttle_darkweb.tor`): every request goes through
the Tor proxy (``NIGHTLOOM_TOR_PROXY``, the optional ``tor`` Compose
service) to a .onion host. Nothing else is reachable through this Shuttle.

**What is kept** (:mod:`nightloom_shuttle_darkweb.pages`): a result's title
and address. Email addresses in a title, and anything glued to one like a
password, become ``[email]``. The text around a result is only used to check
that it shows the name. A result's page is never opened: no post body, no
attachment, no leaked file ever reaches Nightloom.

**Leads.** Anyone can write anything on these sites, and a search engine's
index may be stale. Every finding is rated **C4** (confidence 0.3): review it
(in Tor Browser, on a machine meant for that) before acting on it.

**What the sources learn.** A search tells the source's operator the term:
running this on a name tells a search engine, or a forum together with the
account used, that someone is interested in it. The usage note says so
before every run.

A source that does not answer clearly is listed in a note; the job fails as
``source_unavailable`` only when none answered (or Tor is not running).
"""

import asyncio
import re
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit

import httpx

from nightloom_core.entities import EntityType, Sensitivity
from nightloom_core.relationships import RelationType
from nightloom_sdk import (
    EntityFinding,
    EntityInput,
    EntityRef,
    FailureReason,
    Finding,
    Mode,
    RateLimit,
    RelationshipFinding,
    Shuttle,
    ShuttleContext,
    ShuttleFailedError,
    ShuttleMeta,
)
from nightloom_sdk.http import DestinationNotAllowedError
from nightloom_sdk.ratelimit import Sleep
from nightloom_shuttle_darkweb.config import (
    FORUM,
    SOURCES_VARIABLE,
    TOR_VARIABLE,
    Source,
    TorProxy,
    configured_sources,
    load_ahmia_enabled,
    load_sources,
    load_tor_proxy,
)
from nightloom_shuttle_darkweb.pages import (
    Mention,
    extract_mentions,
    form_fields,
    search_url,
)
from nightloom_shuttle_darkweb.tor import TorUnavailableError, create_onion_client

DOMAIN = EntityType.DOMAIN
ORGANIZATION = EntityType.ORGANIZATION
DOCUMENT = EntityType.DOCUMENT
URL = EntityType.URL
MENTIONS = RelationType.MENTIONS

LEAD = ("C4", 0.3)
TIMEOUT_SECONDS = 300
# One source's whole turn (Tor circuits to an onion service are slow to build).
SOURCE_BUDGET_SECONDS = 200.0
REQUEST_TIMEOUT = httpx.Timeout(60.0, connect=45.0)
RETRY_AFTER_SECONDS = 5.0
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
SIGN_IN_STATUSES = frozenset({401, 403})
MAX_REDIRECTS = 3
# Read from an answer; a longer page is cut here and what was read is used.
MAX_PAGE_BYTES = 4 * 1024 * 1024
MAX_MENTIONS = 200
MIN_TERM_LENGTH = 4
MAX_TERM_LENGTH = 100
QUERY_FIELD = "q"

ANSWERED = "answered"
UNCLEAR = "unclear"
SIGNED_OUT = "signed_out"
NO_TOR = "no_tor"

# Where a source redirects to when it wants a sign-in (/login, member.php?action=login).
_SIGN_IN_PATH = re.compile(r"(?:^|[/_.=?-])(?:log-?in|sign-?in)(?:[/_.&-]|$)", re.IGNORECASE)

USAGE_NOTE = (
    "Searches onion sites over Tor. Each source learns the name you search; a forum also "
    "knows which account asked. Unverified leads (C4): anyone can post anything there. "
    "Use only accounts you hold, and follow the law that applies to you."
)
NOTE_TERM = (
    f"Not searched: the name must be {MIN_TERM_LENGTH} to {MAX_TERM_LENGTH} characters with "
    "at least three letters or digits, so that results can be matched. Nothing was queried."
)
NOTE_NO_SOURCES = (
    f"Not searched: no dark web source is configured (see {SOURCES_VARIABLE}). Nothing was queried."
)
NOTE_NO_TOR = (
    f"The Tor proxy is not reachable: start it with `make up DARKWEB=1` or set {TOR_VARIABLE}."
)
NOTE_ASKED = "Asked {count:,} dark web source(s) over Tor: {sources}."
NOTE_SIGNED_OUT = (
    "{count:,} source(s) want a sign-in (no session cookie, or it ended): {sources}. "
    f"Sign in with Tor Browser and update {SOURCES_VARIABLE}."
)
NOTE_UNCLEAR = "{count:,} source(s) did not answer clearly: {sources}."
NOTE_CUT = "{count:,} answer(s) were too long and were read in part: {sources}."
NOTE_ELSEWHERE = "Ignored {count:,} search result(s) that do not show the name."
NOTE_NONE = "Found no page that shows the name at the sources that answered."
NOTE_FOUND = "Found {count:,} page(s) that show the name."
NOTE_LEAD = (
    "Unverified leads rated C4: the pages were not opened. Review each with Tor Browser on a "
    "machine meant for it; never download what they offer."
)
NOTE_CAPPED = "Kept the first {limit:,} of {count:,} pages."
PUBLISHED_NOTE = "where it is published: a .onion address, reachable with Tor only"


def search_term(entity: EntityInput) -> str | None:
    """What to search for ``entity``: its value on one line, or ``None`` if unusable.

    A short or mostly symbolic name matches too much to be told apart.
    """
    term = " ".join(entity.value.split())
    if not MIN_TERM_LENGTH <= len(term) <= MAX_TERM_LENGTH:
        return None
    if sum(character.isalnum() for character in term) < 3:
        return None
    return term


def _document_value(mention: Mention) -> str:
    return f"{mention.title} ({mention.source}, dark web)"


def _mention_note(mention: Mention) -> str:
    place = "forum" if mention.kind == FORUM else "search engine"
    how = ", signed in" if mention.signed_in else ""
    return (
        f"found by searching {mention.source} (dark web {place}{how}) for this name; "
        "an unverified lead, the page was not opened"
    )


@dataclass
class Outcome:
    """How one source's turn ended."""

    source: Source
    status: str = UNCLEAR
    mentions: list[Mention] = field(default_factory=list)
    elsewhere: int = 0
    cut: bool = False
    requests: int = 0


@dataclass(frozen=True)
class _Page:
    url: str
    status: int
    text: str
    cut: bool


class _SignInNeededError(Exception):
    """The source answered with its sign-in page, or refused without a session."""


class DarkwebMentionsShuttle(Shuttle):
    """Mentions of a domain or an organization on the dark web. See the module docstring."""

    meta = ShuttleMeta(
        name="darkweb-mentions",
        version="1.0.0",
        title="Dark web mentions (over Tor)",
        description=(
            "Searches onion sites for a domain or an organization's name, over Tor (the "
            "optional tor service, make up DARKWEB=1): the Ahmia search engine and the "
            "operator's own list of search engines and forums, a forum with the session of an "
            "account the operator holds there. Every result that shows the name becomes a "
            "Document that MENTIONS the input, with its .onion URL. Titles and addresses only: "
            "result pages are never opened, email addresses in titles are replaced, nothing is "
            "downloaded or posted. Every finding is an unverified lead rated C4."
        ),
        input_types=frozenset({DOMAIN, ORGANIZATION}),
        output_entity_types=frozenset({DOCUMENT, URL}),
        output_relationship_types=frozenset({MENTIONS}),
        mode=Mode.PASSIVE,
        sensitivity=Sensitivity.ORGANIZATION,
        network=True,
        # Per onion host: slow on purpose, these are small sites behind Tor.
        rate_limit=RateLimit(requests=1, period_seconds=5),
        timeout_seconds=TIMEOUT_SECONDS,
        cache_ttl_seconds=6 * 3600,
        pivots=False,
        homepage="https://github.com/TheRealNightmare/nightloom/tree/main/shuttles/darkweb",
        usage_note=USAGE_NOTE,
        default_admiralty=LEAD[0],
        default_confidence=LEAD[1],
    )

    def __init__(
        self,
        *,
        http: httpx.AsyncClient | None = None,
        proxy: TorProxy | None = None,
        sources: Sequence[Source] | None = None,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        """Every argument replaces the real one in tests.

        A given ``http`` client stays open: whoever made it closes it.
        Without ``sources`` or ``proxy``, they come from the environment.
        """
        self._http = http
        self._proxy = proxy
        self._sources = None if sources is None else tuple(sources)
        self._sleep = sleep

    @classmethod
    def check_configuration(cls) -> None:
        """The proxy address and the sources that are set must be well-formed."""
        load_tor_proxy()
        load_ahmia_enabled()
        load_sources()

    # --- asking one source -----------------------------------------------------------

    async def _get(
        self,
        ctx: ShuttleContext,
        http: httpx.AsyncClient,
        source: Source,
        url: str,
        outcome: Outcome,
    ) -> _Page:
        """The page at ``url``, following redirects on the source's own host only.

        The session cookie is a header of each request, so it can never follow
        a redirect to another host.
        """
        headers = {"Accept": "text/html,application/xhtml+xml"}
        if source.cookie is not None:
            headers["Cookie"] = source.cookie
        if source.user_agent is not None:
            headers["User-Agent"] = source.user_agent
        for _ in range(MAX_REDIRECTS + 1):
            ctx.raise_if_cancelled()
            outcome.requests += 1
            async with http.stream(
                "GET", url, headers=headers, timeout=REQUEST_TIMEOUT, follow_redirects=False
            ) as response:
                location = response.headers.get("Location")
                if response.is_redirect and location:
                    url = urljoin(url, location)
                    if (urlsplit(url).hostname or "").lower() != source.host:
                        raise httpx.TooManyRedirects("The source redirects to another host.")
                    continue
                chunks: list[bytes] = []
                size = 0
                async for chunk in response.aiter_bytes():
                    chunks.append(chunk)
                    size += len(chunk)
                    if size >= MAX_PAGE_BYTES:
                        break
                body = b"".join(chunks)[:MAX_PAGE_BYTES]
                try:
                    text = body.decode(response.charset_encoding or "utf-8", errors="replace")
                except LookupError:
                    text = body.decode("utf-8", errors="replace")
                return _Page(
                    url=url, status=response.status_code, text=text, cut=size >= MAX_PAGE_BYTES
                )
        raise httpx.TooManyRedirects("The source redirects too often.")

    async def _page(
        self,
        ctx: ShuttleContext,
        http: httpx.AsyncClient,
        source: Source,
        url: str,
        outcome: Outcome,
    ) -> _Page:
        """A page that answered 200, after at most one retry; else an ``httpx.HTTPError``."""
        for attempt in range(2):
            try:
                page = await self._get(ctx, http, source, url, outcome)
            except (TorUnavailableError, DestinationNotAllowedError, httpx.TooManyRedirects):
                raise
            except httpx.TransportError:
                if attempt:
                    raise
            else:
                parts = urlsplit(page.url)
                moved = page.url != url and _SIGN_IN_PATH.search(f"{parts.path}?{parts.query}")
                if page.status in SIGN_IN_STATUSES or moved:
                    raise _SignInNeededError
                if page.status == httpx.codes.OK:
                    return page
                if page.status not in RETRY_STATUSES or attempt:
                    raise httpx.HTTPError(f"HTTP {page.status}")
            await self._sleep(RETRY_AFTER_SECONDS)
        raise AssertionError("unreachable")  # pragma: no cover

    async def _search(
        self,
        ctx: ShuttleContext,
        http: httpx.AsyncClient,
        source: Source,
        term: str,
        outcome: Outcome,
    ) -> None:
        extra: dict[str, str] = {}
        if source.form_url is not None:
            form = await self._page(ctx, http, source, source.form_url, outcome)
            extra = form_fields(form.text, QUERY_FIELD)
        page = await self._page(ctx, http, source, search_url(source, term, extra), outcome)
        outcome.mentions, outcome.elsewhere = extract_mentions(page.url, page.text, source, term)
        outcome.cut = page.cut
        outcome.status = ANSWERED

    async def _ask(
        self, ctx: ShuttleContext, http: httpx.AsyncClient, source: Source, term: str
    ) -> Outcome:
        """Search one source. Never raises for what the source does (only for cancellation)."""
        outcome = Outcome(source=source)
        try:
            async with asyncio.timeout(SOURCE_BUDGET_SECONDS):
                await self._search(ctx, http, source, term, outcome)
        except TorUnavailableError:
            outcome.status = NO_TOR
        except _SignInNeededError:
            outcome.status = SIGNED_OUT
        except (httpx.HTTPError, TimeoutError) as error:
            ctx.logger.info("%s did not answer clearly: %s", source.name, type(error).__name__)
        return outcome

    # --- the run -----------------------------------------------------------------------

    async def run(self, ctx: ShuttleContext, entity: EntityInput) -> AsyncIterator[Finding]:
        term = search_term(entity)
        if term is None:
            ctx.note(NOTE_TERM)
            return
        sources = self._sources if self._sources is not None else configured_sources()
        if not sources:
            ctx.note(NOTE_NO_SOURCES)
            return
        ctx.progress(f"Searching {len(sources)} dark web source(s) over Tor.")
        http = self._http or create_onion_client(self.meta, self._proxy or load_tor_proxy())
        try:
            outcomes = await asyncio.gather(
                *(self._ask(ctx, http, source, term) for source in sources)
            )
        finally:
            if self._http is None:
                await http.aclose()
        ctx.progress(f"{sum(outcome.requests for outcome in outcomes)} request(s) over Tor.")

        def names(status: str) -> list[str]:
            return [outcome.source.name for outcome in outcomes if outcome.status == status]

        answered = names(ANSWERED)
        if names(NO_TOR):
            ctx.note(NOTE_NO_TOR)
        if answered:
            ctx.note(NOTE_ASKED.format(count=len(answered), sources=", ".join(answered)))
        for status, note in ((SIGNED_OUT, NOTE_SIGNED_OUT), (UNCLEAR, NOTE_UNCLEAR)):
            if names(status):
                ctx.note(note.format(count=len(names(status)), sources=", ".join(names(status))))
        if not answered:
            raise ShuttleFailedError(FailureReason.SOURCE_UNAVAILABLE)
        cut = [outcome.source.name for outcome in outcomes if outcome.cut]
        if cut:
            ctx.note(NOTE_CUT.format(count=len(cut), sources=", ".join(cut)))
        elsewhere = sum(outcome.elsewhere for outcome in outcomes)
        if elsewhere:
            ctx.note(NOTE_ELSEWHERE.format(count=elsewhere))

        found: dict[str, Mention] = {}
        for outcome in outcomes:
            for mention in outcome.mentions:
                found.setdefault(mention.url, mention)
        if not found:
            ctx.note(NOTE_NONE)
            return
        ctx.note(NOTE_FOUND.format(count=len(found)))
        ctx.note(NOTE_LEAD)
        mentions = list(found.values())
        if len(mentions) > MAX_MENTIONS:
            ctx.note(NOTE_CAPPED.format(limit=MAX_MENTIONS, count=len(mentions)))
            mentions = mentions[:MAX_MENTIONS]

        for mention in mentions:
            document = _document_value(mention)
            reference = EntityRef(type=DOCUMENT, value=document)
            yield EntityFinding(type=DOCUMENT, value=document, properties={"title": mention.title})
            yield RelationshipFinding(
                type=MENTIONS, source=reference, target=entity.ref, note=_mention_note(mention)
            )
            yield EntityFinding(type=URL, value=mention.url, properties={"title": mention.title})
            yield RelationshipFinding(
                type=MENTIONS,
                source=reference,
                target=EntityRef(type=URL, value=mention.url),
                note=PUBLISHED_NOTE,
            )


__all__ = [
    "LEAD",
    "MAX_MENTIONS",
    "MAX_PAGE_BYTES",
    "DarkwebMentionsShuttle",
    "Outcome",
    "search_term",
]
