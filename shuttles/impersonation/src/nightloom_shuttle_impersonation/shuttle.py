"""The impersonation watch Shuttle: accounts that use an organization's brand or executives.

Fake recruiter accounts, look-alike package publishers and "CEO" profiles
usually start on platforms anyone can sign up to. Run on an
**Organization**, this Shuttle looks for accounts that may be pretending to
be it, on platforms with a public API that needs no key:

- **Brand handles.** For each brand term (:mod:`nightloom_shuttle_impersonation.names`):
  GitHub's user search (accounts and organizations whose login contains the
  term), GitLab's group search, and an exact check of the term and its
  variants (``<term>official``, ``<term>careers``...) on Docker Hub, npm,
  PyPI and Codeberg, reusing the username Shuttle's platform rules.
- **Executives** (only from the operator's watch list,
  :mod:`nightloom_shuttle_impersonation.config`): GitHub accounts whose
  display name *is* the executive's name **and** whose profile names the
  brand (in its company, website or bio). A namesake with no tie to the
  brand is never reported. The bio is read only for that test and never kept.

Accounts the organization owns (its ``github_login``, and the watch list's
``owned`` entries) are skipped. Each other account becomes a SocialProfile
with ``MAY_IMPERSONATE`` to the Organization, the reason in its note.

**Ratings.** A lead, not proof: an exact brand handle or an executive match
is **C3** (0.5), and a login that only contains the brand **C4** (0.3).
Many exact handles turn out to be the organization's own forgotten
accounts: review each, and list your own under ``owned``.

**People.** Executive matches are profiles of people, and every result is a
SocialProfile, so the Shuttle has the ``person`` sensitivity: it runs only in
cases whose owner allowed person-related entities, never in an auto-pivot.
"""

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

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
from nightloom_sdk.http import DestinationNotAllowedError, ResponseTooLargeError
from nightloom_shuttle_github.accounts import login_of, web_address
from nightloom_shuttle_github.client import Clock, GithubClient, GithubError, Sleep
from nightloom_shuttle_github.config import load_token
from nightloom_shuttle_impersonation.config import WATCH_VARIABLE, Watch, load_watch_list
from nightloom_shuttle_impersonation.names import (
    brand_terms,
    contains_term,
    handle_variants,
    names_brand,
    same_person_name,
    squeeze,
)
from nightloom_shuttle_usernames.platforms import PLATFORMS, Answer, Platform

ORGANIZATION = EntityType.ORGANIZATION
PROFILE = EntityType.SOCIAL_PROFILE
MAY_IMPERSONATE = RelationType.MAY_IMPERSONATE

EXACT = ("C3", 0.5)
CONTAINS = ("C4", 0.3)
TIMEOUT_SECONDS = 240
REQUEST_BUDGET_SECONDS = 200
REQUEST_TIMEOUT = httpx.Timeout(10.0, connect=5.0)
MAX_SEARCH_RESULTS = 50
MAX_PROFILES = 100
# GitHub profiles read per executive: fewer without a token (60 requests an hour).
PROFILES_PER_EXECUTIVE = (5, 15)
GITLAB_GROUPS = "https://gitlab.com/api/v4/groups"
EXACT_PLATFORMS: tuple[Platform, ...] = tuple(
    platform for platform in PLATFORMS if platform.name in {"Docker Hub", "npm", "PyPI", "Codeberg"}
)
PLATFORM_KEY = {
    "GitHub": "github",
    "GitLab": "gitlab",
    "Docker Hub": "dockerhub",
    "npm": "npm",
    "PyPI": "pypi",
    "Codeberg": "codeberg",
}

USAGE_NOTE = (
    "Leads for review, not proof: many matches are the organization's own or unrelated "
    f"accounts. Executive names come only from the operator's {WATCH_VARIABLE}."
)
NOTE_NO_TERMS = (
    "No usable brand name: the organization's name is too short. Add brands for it in "
    f"{WATCH_VARIABLE}."
)
NOTE_CHECKED = "Checked {terms:,} brand name(s) ({names}) and {executives:,} executive(s)."
NOTE_FOUND = "Found {count:,} account(s) to review: {platforms}."
NOTE_NONE = "Found no account that uses the brand or an executive's name with the brand."
NOTE_OWNED = "Skipped {count:,} account(s) the organization owns."
NOTE_UNCLEAR = "{count:,} lookup(s) did not answer clearly: {where}."
NOTE_CAPPED = "Found {count:,} accounts; kept the first {limit:,}."
NOTE_REVIEW = (
    "Exact brand handles are often your own forgotten accounts: list yours as owned in "
    f"{WATCH_VARIABLE} so they are skipped next time."
)


@dataclass
class Candidate:
    """An account that may impersonate the organization, and why."""

    platform: str
    handle: str
    url: str
    reason: str
    rating: tuple[str, float]
    properties: dict[str, Any] = field(default_factory=dict)


def _moment(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _short(value: Any, limit: int = 200) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = " ".join(value.split())
    return text if len(text) <= limit else None


class ImpersonationWatchShuttle(Shuttle):
    """Accounts that may impersonate an organization or its executives. See the module docstring."""

    meta = ShuttleMeta(
        name="impersonation-watch",
        version="1.0.0",
        title="Brand and executive impersonation watch",
        description=(
            "Looks for accounts that may impersonate the organization: GitHub accounts and "
            "GitLab groups whose name contains the brand, exact brand handles on Docker Hub, "
            "npm, PyPI and Codeberg, and GitHub profiles that carry an executive's name and "
            "claim the brand (executives come from the operator's watch list). Skips accounts "
            "the organization owns. Each is a lead: a SocialProfile with MAY_IMPERSONATE."
        ),
        input_types=frozenset({ORGANIZATION}),
        output_entity_types=frozenset({PROFILE}),
        output_relationship_types=frozenset({MAY_IMPERSONATE}),
        mode=Mode.PASSIVE,
        sensitivity=Sensitivity.PERSON,
        network=True,
        rate_limit=RateLimit(requests=1, period_seconds=2),
        timeout_seconds=TIMEOUT_SECONDS,
        cache_ttl_seconds=24 * 3600,
        pivots=False,
        homepage="https://docs.github.com/en/rest/search/search#search-users",
        terms_url="https://docs.github.com/en/site-policy/github-terms/github-terms-of-service",
        usage_note=USAGE_NOTE,
        default_admiralty=EXACT[0],
        default_confidence=EXACT[1],
    )

    def __init__(
        self,
        *,
        http: httpx.AsyncClient | None = None,
        token: str | None = None,
        watch: dict[str, Watch] | None = None,
        sleep: Sleep = asyncio.sleep,
        clock: Clock = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        """Every argument replaces the real one in tests (``watch``: the operator's list)."""
        self._http = http
        self._token = token
        self._watch = watch
        self._sleep = sleep
        self._clock = clock
        self._wall_clock = wall_clock

    @classmethod
    def check_configuration(cls) -> None:
        """A set watch list and GitHub token must be valid; neither is required."""
        load_watch_list()
        load_token()

    async def run(self, ctx: ShuttleContext, entity: EntityInput) -> AsyncIterator[Finding]:
        watches = self._watch if self._watch is not None else load_watch_list()
        watch = watches.get(" ".join(entity.value.split()).casefold(), Watch())
        terms = brand_terms(entity.value, watch)
        if not terms:
            ctx.note(NOTE_NO_TERMS)
            return
        token = self._token or load_token()
        http = self._http or ctx.http
        run = _Run(
            ctx=ctx,
            http=http,
            github=GithubClient(
                http,
                token=token,
                sleep=self._sleep,
                clock=self._clock,
                wall_clock=self._wall_clock,
                deadline=self._clock() + REQUEST_BUDGET_SECONDS,
                before_request=ctx.raise_if_cancelled,
            ),
            clock=self._clock,
            deadline=self._clock() + REQUEST_BUDGET_SECONDS,
            terms=terms,
            owned=set(watch.owned),
        )
        own_login = login_of(entity.properties.get("github_login"))
        if own_login is not None:
            run.owned.add(f"github:{own_login}")
        ctx.note(
            NOTE_CHECKED.format(
                terms=len(terms), names=", ".join(terms), executives=len(watch.executives)
            )
        )
        try:
            for term in terms:
                await run.github_logins(term)
                await run.gitlab_groups(term)
                await run.exact_handles(term)
            per_executive = PROFILES_PER_EXECUTIVE[token is not None]
            for executive in watch.executives:
                await run.executive(executive, entity.value, per_executive)
        finally:
            ctx.progress(
                f"{run.requests} request(s); {run.github.requests} to GitHub, "
                f"{run.github.rate_limited} rate-limited."
            )
        if run.skipped_owned:
            ctx.note(NOTE_OWNED.format(count=run.skipped_owned))
        if run.unclear:
            where = ", ".join(sorted(set(run.unclear)))
            ctx.note(NOTE_UNCLEAR.format(count=len(run.unclear), where=where))
            if run.answered == 0:
                raise ShuttleFailedError(FailureReason.SOURCE_UNAVAILABLE)
        found = sorted(run.found.values(), key=lambda c: (c.rating != EXACT, c.platform, c.handle))
        if not found:
            ctx.note(NOTE_NONE)
            return
        if len(found) > MAX_PROFILES:
            ctx.note(NOTE_CAPPED.format(count=len(found), limit=MAX_PROFILES))
            found = found[:MAX_PROFILES]
        platforms = sorted({candidate.platform for candidate in found})
        ctx.note(NOTE_FOUND.format(count=len(found), platforms=", ".join(platforms)))
        if any(candidate.rating == EXACT for candidate in found):
            ctx.note(NOTE_REVIEW)
        for candidate in found:
            admiralty, confidence = candidate.rating
            properties = {"platform": candidate.platform, "profile_url": candidate.url}
            properties.update(candidate.properties)
            yield EntityFinding(
                type=PROFILE,
                value=candidate.url,
                properties=properties,
                admiralty=admiralty,
                confidence=confidence,
            )
            yield RelationshipFinding(
                type=MAY_IMPERSONATE,
                source=EntityRef(type=PROFILE, value=candidate.url),
                target=entity.ref,
                admiralty=admiralty,
                confidence=confidence,
                note=candidate.reason,
            )


@dataclass
class _Run:
    """One run's lookups and what they found."""

    ctx: ShuttleContext
    http: httpx.AsyncClient
    github: GithubClient
    clock: Clock
    deadline: float
    terms: tuple[str, ...]
    owned: set[str]
    found: dict[str, Candidate] = field(default_factory=dict)
    unclear: list[str] = field(default_factory=list)
    answered: int = 0
    requests: int = 0
    skipped: set[str] = field(default_factory=set)

    @property
    def skipped_owned(self) -> int:
        return len(self.skipped)

    def add(self, candidate: Candidate) -> None:
        key = f"{PLATFORM_KEY[candidate.platform]}:{candidate.handle.lower()}"
        if key in self.owned:
            self.skipped.add(key)
            return
        if candidate.url not in self.found or candidate.rating == EXACT:
            self.found[candidate.url] = candidate

    def _out_of_time(self, where: str) -> bool:
        self.ctx.raise_if_cancelled()
        if self.clock() >= self.deadline:
            self.unclear.append(where)
            return True
        return False

    async def _github(self, path: str, params: dict[str, str], where: str) -> Any | None:
        if self._out_of_time(where):
            return None
        self.requests += 1
        try:
            body = await self.github.get(path, params)
        except GithubError:
            self.unclear.append(where)
            return None
        self.answered += 1
        return body

    async def _json(self, url: str, params: dict[str, str], where: str) -> Any | None:
        if self._out_of_time(where):
            return None
        self.requests += 1
        try:
            response = await self.http.get(
                url,
                params=params,
                headers={"Accept": "application/json"},
                timeout=REQUEST_TIMEOUT,
                follow_redirects=False,
            )
        except (httpx.HTTPError, ResponseTooLargeError, DestinationNotAllowedError):
            self.unclear.append(where)
            return None
        if response.status_code != httpx.codes.OK:
            self.unclear.append(where)
            return None
        try:
            body = response.json()
        except ValueError:
            self.unclear.append(where)
            return None
        self.answered += 1
        return body

    async def github_logins(self, term: str) -> None:
        self.ctx.progress(f"Searching GitHub for logins with '{term}'.")
        body = await self._github(
            "search/users",
            {"q": f"{term} in:login", "per_page": str(MAX_SEARCH_RESULTS)},
            "GitHub search",
        )
        items = body.get("items") if isinstance(body, dict) else None
        for item in items if isinstance(items, list) else []:
            login = login_of(item.get("login")) if isinstance(item, dict) else None
            if login is None or contains_term(login, (term,)) is None:
                continue
            exact = login in handle_variants(term) or squeeze(login) in handle_variants(term)
            kind = "organization" if item.get("type") == "Organization" else "account"
            self.add(
                Candidate(
                    platform="GitHub",
                    handle=login,
                    url=f"https://github.com/{login}",
                    reason=f"GitHub {kind} whose login {'is' if exact else 'contains'} "
                    f"the brand name '{term}'",
                    rating=EXACT if exact else CONTAINS,
                )
            )

    async def gitlab_groups(self, term: str) -> None:
        self.ctx.progress(f"Searching GitLab for groups with '{term}'.")
        body = await self._json(
            GITLAB_GROUPS,
            {"search": term, "per_page": str(MAX_SEARCH_RESULTS), "top_level_only": "true"},
            "GitLab search",
        )
        for item in body if isinstance(body, list) else []:
            if not isinstance(item, dict):
                continue
            path = item.get("full_path")
            if not isinstance(path, str) or "/" in path or contains_term(path, (term,)) is None:
                continue
            handle = path.lower()
            exact = squeeze(handle) in handle_variants(term)
            properties: dict[str, Any] = {}
            name = _short(item.get("name"))
            if name is not None:
                properties["display_name"] = name
            created = _moment(item.get("created_at"))
            if created is not None:
                properties["created_at"] = created
            self.add(
                Candidate(
                    platform="GitLab",
                    handle=handle,
                    url=f"https://gitlab.com/{handle}",
                    reason=f"GitLab group whose path {'is' if exact else 'contains'} "
                    f"the brand name '{term}'",
                    rating=EXACT if exact else CONTAINS,
                    properties=properties,
                )
            )

    async def exact_handles(self, term: str) -> None:
        for platform in EXACT_PLATFORMS:
            for handle in handle_variants(term):
                if not platform.accepts(handle) or self._out_of_time(platform.name):
                    continue
                self.ctx.progress(f"Asking {platform.name} about '{handle}'.")
                self.requests += 1
                try:
                    response = await self.http.get(
                        platform.check_url(handle),
                        headers={"Accept": "application/json"},
                        timeout=REQUEST_TIMEOUT,
                        follow_redirects=False,
                    )
                except (httpx.HTTPError, ResponseTooLargeError, DestinationNotAllowedError):
                    self.unclear.append(platform.name)
                    continue
                answer = platform.read(response.status_code, response.content)
                if answer is Answer.UNCLEAR:
                    self.unclear.append(platform.name)
                    continue
                self.answered += 1
                if answer is Answer.FOUND:
                    self.add(
                        Candidate(
                            platform=platform.name,
                            handle=handle,
                            url=platform.profile_url(handle),
                            reason=f"{platform.name} account named '{handle}', "
                            f"a variant of the brand name '{term}'",
                            rating=EXACT,
                        )
                    )

    async def executive(self, executive: str, organization: str, limit: int) -> None:
        self.ctx.progress("Searching GitHub for an executive's name.")
        body = await self._github(
            "search/users",
            {"q": f'"{executive}" in:name', "per_page": str(MAX_SEARCH_RESULTS)},
            "GitHub search",
        )
        items = body.get("items") if isinstance(body, dict) else None
        logins = [
            login
            for item in (items if isinstance(items, list) else [])
            if isinstance(item, dict) and (login := login_of(item.get("login"))) is not None
        ]
        for login in logins[:limit]:
            profile = await self._github(f"users/{login}", {}, "GitHub profiles")
            if not isinstance(profile, dict):
                continue
            display = _short(profile.get("name"))
            if display is None or not same_person_name(display, executive):
                continue
            company = _short(profile.get("company"))
            website = web_address(profile.get("blog"))
            bio = profile.get("bio") if isinstance(profile.get("bio"), str) else ""
            texts = [text for text in (company, website, bio) if text]
            if not names_brand(texts, self.terms, organization):
                continue
            properties: dict[str, Any] = {"display_name": display}
            if company is not None:
                properties["company"] = company
            if website is not None:
                properties["website"] = website
            created = _moment(profile.get("created_at"))
            if created is not None:
                properties["created_at"] = created
            for key in ("followers", "public_repos"):
                count = _count(profile.get(key))
                if count is not None:
                    properties[key] = count
            self.add(
                Candidate(
                    platform="GitHub",
                    handle=login,
                    url=f"https://github.com/{login}",
                    reason=f"display name is the executive {executive} and the profile "
                    "names the brand",
                    rating=EXACT,
                    properties=properties,
                )
            )


__all__ = ["CONTAINS", "EXACT", "ImpersonationWatchShuttle"]
