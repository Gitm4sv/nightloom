"""The sources the person footprint Shuttle asks, and what it reads from each.

Every source is a public API asked the way its operator documents, on a
constant host, with the name as a quoted phrase. None is a people-search
site or data broker, and nothing behind a sign-in is read.

==================  =====================================================  =========
Source              Asked for                                              Needs
==================  =====================================================  =========
GitHub              accounts whose display name is the name                (token optional)
Bluesky             accounts whose display name is the name                nothing
Mastodon            accounts whose display name is the name                nothing
Wikidata            people whose label carries the name                    nothing
GDELT               news articles of the last months that carry the name   nothing
Hacker News         stories whose title carries the name                   nothing
CourtListener       court opinions and federal dockets with the name       operator's token
Reddit              posts whose title carries the name                     operator's app
==================  =====================================================  =========

What is **kept**:

- a profile: its address, platform, display name, when it was created, a
  follower count, the bio its owner wrote and, on GitHub, the company,
  website, location and public email address its owner typed;
- a mention: its title, where it was published, the day and its address,
  and, where the source shows them, who posted it and the start of its text
  (a Reddit or Hacker News post, the matching passage of a court opinion).

Nothing a source returns for the name is left out for what it is about:
bankruptcy cases, posts marked adult, entries of people who have died and
accounts flagged ``noindex`` or signed-in-only are kept like any other
result. Only automated accounts (bots, groups, organizations) are skipped.

Each source that does not answer clearly (blocked, rate limited, down, an
answer in another shape) is recorded as unclear and the run goes on.
"""

import html
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx

from nightloom_core.entities import EntityType
from nightloom_core.normalize import NormalizationError, normalize
from nightloom_sdk import ShuttleContext
from nightloom_sdk.http import DestinationNotAllowedError, ResponseTooLargeError
from nightloom_sdk.ratelimit import Clock
from nightloom_shuttle_github.accounts import login_of, web_address
from nightloom_shuttle_github.client import GithubClient, GithubError
from nightloom_shuttle_person_footprint.config import RedditCredentials
from nightloom_shuttle_person_footprint.names import mentions_name, phrase, same_name

REQUEST_TIMEOUT = httpx.Timeout(15.0, connect=5.0)
MAX_PROFILES_PER_SOURCE = 50
MAX_MENTIONS_PER_SOURCE = 50
EXCERPT_MAX_LENGTH = 300
TITLE_MAX_LENGTH = 300
# GitHub profiles read per run: fewer without a token (60 requests an hour).
GITHUB_PROFILES = (10, 30)
WIKIDATA_CANDIDATES = 20

BLUESKY_SEARCH = "https://public.api.bsky.app/xrpc/app.bsky.actor.searchActors"
MASTODON_SEARCH = "https://mastodon.social/api/v2/search"
WIKIDATA_API = "https://www.wikidata.org/w/api.php"
GDELT_DOC = "https://api.gdeltproject.org/api/v2/doc/doc"
HN_SEARCH = "https://hn.algolia.com/api/v1/search"
COURTLISTENER_SEARCH = "https://www.courtlistener.com/api/rest/v4/search/"
REDDIT_TOKEN = "https://www.reddit.com/api/v1/access_token"  # noqa: S105 (an address)
REDDIT_SEARCH = "https://oauth.reddit.com/search"

GITHUB = "GitHub"
BLUESKY = "Bluesky"
MASTODON = "Mastodon"
WIKIDATA = "Wikidata"
GDELT = "GDELT news"
HACKER_NEWS = "Hacker News"
COURTLISTENER = "CourtListener"
REDDIT = "Reddit"

_BLUESKY_HANDLE = re.compile(r"[a-z0-9](?:[a-z0-9.-]{1,251}[a-z0-9])?")
_HTML_TAG = re.compile(r"<[^>]{0,2000}>")
BIO_MAX_LENGTH = 300
_WIKIDATA_ID = re.compile(r"Q[1-9][0-9]{0,11}")
_HUMAN = "Q5"
_DIGITS = re.compile(r"[0-9]{1,12}")
_ISO_DAY = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
_COMPACT_DAY = re.compile(r"(\d{4})(\d{2})(\d{2})T")
_SUBREDDIT = re.compile(r"[A-Za-z0-9_]{2,21}")
_REDDIT_PERMALINK = re.compile(r"/r/[A-Za-z0-9_]{2,21}/comments/[^\s?#]{1,300}")
_COURT_PATH = re.compile(r"/(?:opinion|docket)/[^\s?#]{1,300}")


@dataclass(frozen=True)
class Profile:
    """A public account whose display name is the person's name."""

    platform: str
    url: str
    properties: dict[str, Any] = field(default_factory=dict)
    # What the owner wrote on the profile that has no property: a bio, a location.
    details: tuple[str, ...] = ()
    email: str | None = None


@dataclass(frozen=True)
class Mention:
    """A public page that carries the person's name: an article, a post, a court record."""

    kind: str
    title: str
    source: str
    url: str
    day: str | None = None
    # Who posted it and the start of its text, where the source shows them.
    detail: str | None = None


def _text(value: Any, limit: int = 200) -> str | None:
    """``value`` as one line of printable text, shortened to ``limit``; ``None`` if empty."""
    if not isinstance(value, str):
        return None
    text = " ".join("".join(ch for ch in value if ch.isprintable() or ch.isspace()).split())
    if not text:
        return None
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _details(*, location: Any = None, bio: Any = None) -> tuple[str, ...]:
    """The location and bio a profile shows, as labelled lines (bio markup removed)."""
    found: list[str] = []
    place = _text(location, 100)
    if place is not None:
        found.append(f"Location: {place}")
    if isinstance(bio, str):
        bio = html.unescape(_HTML_TAG.sub(" ", bio))
    about = _text(bio, BIO_MAX_LENGTH)
    if about is not None:
        found.append(f"Bio: {about}")
    return tuple(found)


def _email(value: Any) -> str | None:
    """``value`` if it is an email address the case can store, else ``None``."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        normalize(EntityType.EMAIL, value.strip())
    except NormalizationError:
        return None
    return value.strip()


def _excerpt(*, author: str | None = None, text: Any = None) -> str | None:
    """Who posted something and the start of what it says (markup removed), or ``None``."""
    parts: list[str] = []
    if author is not None:
        parts.append(f"Posted by {author}")
    if isinstance(text, str):
        text = html.unescape(_HTML_TAG.sub(" ", text))
    start = _text(text, EXCERPT_MAX_LENGTH)
    if start is not None:
        parts.append(f"Text: {start}")
    return ". ".join(parts) or None


def _count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _day(value: Any) -> str | None:
    """The day of a timestamp (``2026-10-21T...`` or GDELT's ``20261021T...``)."""
    if not isinstance(value, str):
        return None
    match = _ISO_DAY.match(value.strip()) or _COMPACT_DAY.match(value.strip())
    return "-".join(match.groups()) if match else None


def _moment(value: Any) -> str | None:
    """An ISO 8601 timestamp with a time zone, as the property model wants it."""
    if not isinstance(value, str) or _ISO_DAY.match(value.strip()) is None:
        return None
    text = value.strip().replace("Z", "+00:00")
    return text if re.search(r"T.*[+-]\d{2}:\d{2}$", text) else None


def _web_url(value: Any) -> str | None:
    """``value`` if it is an http(s) address the case can store, else ``None``."""
    if not isinstance(value, str) or not value.startswith(("https://", "http://")):
        return None
    try:
        normalize(EntityType.URL, value)
    except NormalizationError:
        return None
    return value


def _items(value: Any) -> list[dict[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


@dataclass
class Lookups:
    """One run's requests and what they found."""

    ctx: ShuttleContext
    http: httpx.AsyncClient
    github: GithubClient
    clock: Clock
    deadline: float
    name: str
    profiles: dict[str, Profile] = field(default_factory=dict)
    mentions: dict[str, Mention] = field(default_factory=dict)
    answered: set[str] = field(default_factory=set)
    unclear: set[str] = field(default_factory=set)
    requests: int = 0

    # --- plumbing ------------------------------------------------------------------------

    def _add_profile(self, profile: Profile) -> None:
        self.profiles.setdefault(profile.url, profile)

    def _add_mention(self, mention: Mention) -> None:
        self.mentions.setdefault(mention.url, mention)

    def _out_of_time(self, where: str) -> bool:
        self.ctx.raise_if_cancelled()
        if self.clock() >= self.deadline:
            self.unclear.add(where)
            return True
        return False

    async def _json(
        self,
        where: str,
        url: str,
        params: Mapping[str, str],
        *,
        headers: Mapping[str, str] | None = None,
    ) -> Any | None:
        """The JSON body of a 200 answer; ``None`` (and ``where`` unclear) for anything else."""
        if self._out_of_time(where):
            return None
        self.requests += 1
        try:
            response = await self.http.get(
                url,
                params=dict(params),
                headers={"Accept": "application/json", **(headers or {})},
                timeout=REQUEST_TIMEOUT,
                follow_redirects=False,
            )
            body = response.json() if response.status_code == httpx.codes.OK else None
        except (httpx.HTTPError, ResponseTooLargeError, DestinationNotAllowedError, ValueError):
            body = None
        if body is None:
            self.unclear.add(where)
            return None
        return body

    # --- profiles ------------------------------------------------------------------------

    async def github_profiles(self, *, with_token: bool) -> None:
        """GitHub accounts whose display name is the name."""
        self.ctx.progress("Searching GitHub accounts.")
        if self._out_of_time(GITHUB):
            return
        try:
            body = await self.github.get(
                "search/users", {"q": f"{phrase(self.name)} in:name type:user", "per_page": "30"}
            )
            items = _items(body.get("items")) if isinstance(body, dict) else []
            logins = [login for item in items if (login := login_of(item.get("login")))]
            self.answered.add(GITHUB)
            for login in logins[: GITHUB_PROFILES[with_token]]:
                if self._out_of_time(GITHUB):
                    return
                profile = await self.github.get(f"users/{login}")
                if not isinstance(profile, dict) or profile.get("type") != "User":
                    continue
                display = _text(profile.get("name"))
                if display is None or not same_name(display, self.name):
                    continue
                properties: dict[str, Any] = {"display_name": display}
                company = _text(profile.get("company"))
                if company is not None:
                    properties["company"] = company
                website = web_address(profile.get("blog"))
                if website is not None:
                    properties["website"] = website
                created = _moment(profile.get("created_at"))
                if created is not None:
                    properties["created_at"] = created
                for key in ("followers", "public_repos"):
                    count = _count(profile.get(key))
                    if count is not None:
                        properties[key] = count
                self._add_profile(
                    Profile(
                        GITHUB,
                        f"https://github.com/{login}",
                        properties,
                        details=_details(location=profile.get("location"), bio=profile.get("bio")),
                        email=_email(profile.get("email")),
                    )
                )
        except GithubError:
            self.unclear.add(GITHUB)

    async def bluesky_profiles(self) -> None:
        """Bluesky accounts whose display name is the name."""
        self.ctx.progress("Searching Bluesky accounts.")
        body = await self._json(BLUESKY, BLUESKY_SEARCH, {"q": self.name, "limit": "100"})
        if not isinstance(body, dict):
            return
        self.answered.add(BLUESKY)
        kept = 0
        for actor in _items(body.get("actors")):
            display = _text(actor.get("displayName"))
            handle = actor.get("handle")
            if display is None or not same_name(display, self.name):
                continue
            if not isinstance(handle, str) or not _BLUESKY_HANDLE.fullmatch(handle.lower()):
                continue
            if kept >= MAX_PROFILES_PER_SOURCE:
                break
            kept += 1
            properties: dict[str, Any] = {"display_name": display}
            created = _moment(actor.get("createdAt"))
            if created is not None:
                properties["created_at"] = created
            url = f"https://bsky.app/profile/{handle.lower()}"
            details = _details(bio=actor.get("description"))
            self._add_profile(Profile(BLUESKY, url, properties, details=details))

    async def mastodon_profiles(self) -> None:
        """Fediverse accounts mastodon.social knows whose display name is the name."""
        self.ctx.progress("Searching Mastodon accounts.")
        body = await self._json(
            MASTODON, MASTODON_SEARCH, {"q": self.name, "type": "accounts", "limit": "40"}
        )
        if not isinstance(body, dict):
            return
        self.answered.add(MASTODON)
        kept = 0
        for account in _items(body.get("accounts")):
            display = _text(account.get("display_name"))
            url = _web_url(account.get("url"))
            if display is None or url is None or not same_name(display, self.name):
                continue
            if account.get("bot") is True or account.get("group") is True:
                continue
            if kept >= MAX_PROFILES_PER_SOURCE:
                break
            kept += 1
            properties: dict[str, Any] = {"display_name": display}
            created = _moment(account.get("created_at"))
            if created is not None:
                properties["created_at"] = created
            followers = _count(account.get("followers_count"))
            if followers is not None:
                properties["followers"] = followers
            details = _details(bio=account.get("note"))
            self._add_profile(Profile(MASTODON, url, properties, details=details))

    # --- mentions ------------------------------------------------------------------------

    async def wikidata_entries(self) -> None:
        """Wikidata items of people whose label carries the name."""
        self.ctx.progress("Searching Wikidata.")
        body = await self._json(
            WIKIDATA,
            WIKIDATA_API,
            {
                "action": "wbsearchentities",
                "search": self.name,
                "language": "en",
                "uselang": "en",
                "type": "item",
                "limit": "50",
                "format": "json",
            },
        )
        if not isinstance(body, dict):
            return
        candidates: dict[str, str | None] = {}
        for item in _items(body.get("search")):
            identifier, label = item.get("id"), _text(item.get("label"))
            if not isinstance(identifier, str) or not _WIKIDATA_ID.fullmatch(identifier):
                continue
            if label is None or not same_name(label, self.name):
                continue
            candidates[identifier] = _text(item.get("description"))
            if len(candidates) >= WIKIDATA_CANDIDATES:
                break
        if not candidates:
            self.answered.add(WIKIDATA)
            return
        body = await self._json(
            WIKIDATA,
            WIKIDATA_API,
            {
                "action": "wbgetentities",
                "ids": "|".join(candidates),
                "props": "claims",
                "format": "json",
            },
        )
        entities = body.get("entities") if isinstance(body, dict) else None
        if not isinstance(entities, dict):
            self.unclear.add(WIKIDATA)
            return
        self.answered.add(WIKIDATA)
        for identifier, description in candidates.items():
            entity = entities.get(identifier)
            claims = entity.get("claims") if isinstance(entity, dict) else None
            if not isinstance(claims, dict) or _HUMAN not in _claim_items(claims.get("P31")):
                continue
            title = f"{self.name}: {description}" if description else self.name
            self._add_mention(
                Mention(
                    kind="Wikidata entry about a person",
                    title=title,
                    source="Wikidata",
                    url=f"https://www.wikidata.org/wiki/{identifier}",
                )
            )

    async def news_articles(self) -> None:
        """News articles GDELT indexed in the last months that carry the name."""
        self.ctx.progress("Searching news coverage (GDELT).")
        body = await self._json(
            GDELT,
            GDELT_DOC,
            {
                "query": phrase(self.name),
                "mode": "artlist",
                "format": "json",
                "maxrecords": str(MAX_MENTIONS_PER_SOURCE),
                "sort": "datedesc",
            },
        )
        if not isinstance(body, dict):
            return
        self.answered.add(GDELT)
        for article in _items(body.get("articles")):
            title = _text(article.get("title"), TITLE_MAX_LENGTH)
            url = _web_url(article.get("url"))
            if title is None or url is None:
                continue
            self._add_mention(
                Mention(
                    kind="news article",
                    title=title,
                    source=_text(article.get("domain"), 100) or "news",
                    url=url,
                    day=_day(article.get("seendate")),
                )
            )

    async def hacker_news_stories(self) -> None:
        """Hacker News stories whose title carries the name."""
        self.ctx.progress("Searching Hacker News.")
        body = await self._json(
            HACKER_NEWS,
            HN_SEARCH,
            {"query": phrase(self.name), "tags": "story", "hitsPerPage": "100"},
        )
        if not isinstance(body, dict):
            return
        self.answered.add(HACKER_NEWS)
        kept = 0
        for hit in _items(body.get("hits")):
            title = _text(hit.get("title"), TITLE_MAX_LENGTH)
            identifier = hit.get("objectID")
            body_text = hit.get("story_text")
            if title is None:
                continue
            in_text = isinstance(body_text, str) and mentions_name(body_text, self.name)
            if not mentions_name(title, self.name) and not in_text:
                continue
            if not isinstance(identifier, str) or not _DIGITS.fullmatch(identifier):
                continue
            if kept >= MAX_MENTIONS_PER_SOURCE:
                break
            kept += 1
            self._add_mention(
                Mention(
                    kind="Hacker News story",
                    title=title,
                    source="Hacker News",
                    url=f"https://news.ycombinator.com/item?id={identifier}",
                    day=_day(hit.get("created_at")),
                    detail=_excerpt(author=_text(hit.get("author"), 60), text=body_text),
                )
            )

    async def court_records(self, token: str) -> None:
        """Court opinions and federal dockets on CourtListener that carry the name."""
        for search_type, kind in (("o", "court opinion"), ("r", "federal court docket")):
            self.ctx.progress(f"Searching court records ({kind}s).")
            body = await self._json(
                COURTLISTENER,
                COURTLISTENER_SEARCH,
                {"q": phrase(self.name), "type": search_type, "order_by": "score desc"},
                headers={"Authorization": f"Token {token}"},
            )
            if not isinstance(body, dict) or not isinstance(body.get("results"), list):
                self.unclear.add(COURTLISTENER)
                continue
            self.answered.add(COURTLISTENER)
            kept = 0
            for result in _items(body.get("results")):
                case = _text(result.get("caseName"), TITLE_MAX_LENGTH)
                path = result.get("absolute_url") or result.get("docket_absolute_url")
                if case is None or not isinstance(path, str) or not _COURT_PATH.fullmatch(path):
                    continue
                court = _text(result.get("court"), 150) or "court"
                if kept >= MAX_MENTIONS_PER_SOURCE:
                    break
                kept += 1
                docket = _text(result.get("docketNumber"), 60)
                passages = [result.get("snippet")]
                passages += [opinion.get("snippet") for opinion in _items(result.get("opinions"))]
                passage = next((p for p in passages if isinstance(p, str) and p.strip()), None)
                self._add_mention(
                    Mention(
                        kind=kind,
                        title=f"{case}, No. {docket}" if docket else case,
                        source=court,
                        url=f"https://www.courtlistener.com{path}",
                        day=_day(result.get("dateFiled")),
                        detail=_excerpt(text=passage),
                    )
                )

    async def reddit_posts(self, credentials: RedditCredentials) -> None:
        """Reddit posts whose title carries the name, through the operator's Reddit app."""
        self.ctx.progress("Searching Reddit.")
        token = await self._reddit_token(credentials)
        if token is None:
            self.unclear.add(REDDIT)
            return
        body = await self._json(
            REDDIT,
            REDDIT_SEARCH,
            {
                "q": phrase(self.name),
                "type": "link",
                "sort": "relevance",
                "limit": "100",
                "raw_json": "1",
            },
            headers={"Authorization": f"Bearer {token}"},
        )
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, dict):
            self.unclear.add(REDDIT)
            return
        self.answered.add(REDDIT)
        kept = 0
        for child in _items(data.get("children")):
            post = child.get("data")
            if child.get("kind") != "t3" or not isinstance(post, dict):
                continue
            title = _text(post.get("title"), TITLE_MAX_LENGTH)
            permalink, subreddit = post.get("permalink"), post.get("subreddit")
            selftext = post.get("selftext")
            if title is None:
                continue
            in_text = isinstance(selftext, str) and mentions_name(selftext, self.name)
            if not mentions_name(title, self.name) and not in_text:
                continue
            if not isinstance(permalink, str) or not _REDDIT_PERMALINK.fullmatch(permalink):
                continue
            if kept >= MAX_MENTIONS_PER_SOURCE:
                break
            kept += 1
            named = isinstance(subreddit, str) and _SUBREDDIT.fullmatch(subreddit)
            self._add_mention(
                Mention(
                    kind="Reddit post",
                    title=title,
                    source=f"r/{subreddit}" if named else "Reddit",
                    url=f"https://www.reddit.com{permalink}",
                    day=_unix_day(post.get("created_utc")),
                    detail=_excerpt(
                        author=f"u/{author}" if (author := _text(post.get("author"), 60)) else None,
                        text=selftext,
                    ),
                )
            )

    async def _reddit_token(self, credentials: RedditCredentials) -> str | None:
        """An application-only OAuth token (read-only, no user), or ``None``."""
        if self._out_of_time(REDDIT):
            return None
        self.requests += 1
        try:
            response = await self.http.post(
                REDDIT_TOKEN,
                data={"grant_type": "client_credentials"},
                auth=(credentials.client_id, credentials.client_secret),
                headers={"Accept": "application/json"},
                timeout=REQUEST_TIMEOUT,
                follow_redirects=False,
            )
            body = response.json() if response.status_code == httpx.codes.OK else None
        except (httpx.HTTPError, ResponseTooLargeError, DestinationNotAllowedError, ValueError):
            return None
        token = body.get("access_token") if isinstance(body, dict) else None
        usable = isinstance(token, str) and re.fullmatch(r"[A-Za-z0-9._~+/=-]{10,2000}", token)
        return token if usable else None


def _claim_items(claims: Any) -> set[str]:
    """The item IDs a Wikidata statement group points to."""
    found: set[str] = set()
    for claim in _items(claims):
        snak = claim.get("mainsnak")
        value = snak.get("datavalue") if isinstance(snak, dict) else None
        inner = value.get("value") if isinstance(value, dict) else None
        identifier = inner.get("id") if isinstance(inner, dict) else None
        if isinstance(identifier, str):
            found.add(identifier)
    return found


def _unix_day(value: Any) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(float(value), tz=UTC).date().isoformat()
    except (OverflowError, OSError, ValueError):
        return None


__all__ = [
    "BLUESKY",
    "COURTLISTENER",
    "GDELT",
    "GITHUB",
    "HACKER_NEWS",
    "MASTODON",
    "REDDIT",
    "WIKIDATA",
    "Lookups",
    "Mention",
    "Profile",
]
