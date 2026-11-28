"""The commit email domains Shuttle: which organizations' addresses a repository publishes.

Every Git commit carries its author's and committer's email address, and a
public repository publishes them to anyone. This Shuttle reads the latest
:data:`MAX_COMMITS` commits of a public GitHub repository
(``GET /repos/<owner>/<name>/commits``) and reports, **per email domain**,
how much of an organization's mail the repository exposes:

- each domain with at least one address in those commits becomes a Domain
  (its registrable domain), with ``COMMIT_EMAILS_AT`` from the repository;
  the note says how many distinct addresses and commits, and the latest date;
- free mail providers (Gmail, Outlook, Proton...) are counted in a job note,
  never added: they say nothing about an organization.

**Counts only.** Unlike ``github-commits``, it never adds an address, an
account or a name: the Shuttle has the ``organization`` sensitivity and runs
in any case. Bots and GitHub's no-reply addresses are left out.

**Ratings.** The addresses are in the public commits whoever typed them, so
the exposure is **B2** (0.8); that a given address belongs to a real
employee is not checked.
"""

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

import httpx

from nightloom_core.entities import EntityType, Sensitivity
from nightloom_core.normalize import NormalizationError, normalize, registrable_domain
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
from nightloom_shuttle_github.client import (
    Clock,
    GithubClient,
    InvalidResponseError,
    RateLimitedError,
    Sleep,
    SourceUnavailableError,
    TokenRefusedError,
)
from nightloom_shuttle_github.config import TOKEN_VARIABLE, load_token

REPOSITORY = EntityType.REPOSITORY
DOMAIN = EntityType.DOMAIN
EMAIL = EntityType.EMAIL
COMMIT_EMAILS_AT = RelationType.COMMIT_EMAILS_AT

GITHUB = "github.com"
TIMEOUT_SECONDS = 60
REQUEST_BUDGET_SECONDS = 45
MAX_COMMITS = 100
MAX_DOMAINS = 50
ADMIRALTY, CONFIDENCE = "B2", 0.8
NOREPLY_SUFFIX = "@users.noreply.github.com"
NOREPLY_ADDRESSES = frozenset({"noreply@github.com"})
FREE_MAIL = frozenset(
    {
        "163.com", "aol.com", "fastmail.com", "gmail.com", "gmx.com", "gmx.de", "gmx.net",
        "googlemail.com", "hey.com", "hotmail.com", "icloud.com", "live.com", "mac.com",
        "mail.com", "mail.ru", "me.com", "msn.com", "outlook.com", "pm.me", "proton.me",
        "protonmail.com", "qq.com", "tutanota.com", "web.de", "yahoo.com", "yandex.com",
        "yandex.ru", "zoho.com",
    }
)  # fmt: skip

USAGE_NOTE = (
    "Counts the email domains in a public repository's latest commits, never the addresses. "
    f"Works without a token (60 GitHub requests an hour); {TOKEN_VARIABLE} raises the limit."
)
NOTE_NOT_GITHUB = "This Shuttle reads GitHub repositories only."
NOTE_UNKNOWN = "GitHub has no public repository at this address, or it has no commits."
NOTE_NONE = "None of the latest commits carries an address outside the free mail providers."
NOTE_FREE_MAIL = "{count:,} address(es) at free mail providers: counted, not added."
NOTE_LEFT_OUT = "Left out {count:,} commit(s) by bots or with GitHub's no-reply addresses only."
NOTE_CAPPED = "{count:,} domains found; kept the {limit:,} with the most addresses."
NOTE_RATE_LIMITED = (
    f"GitHub's rate limit was reached. Try again later, or set {TOKEN_VARIABLE} to raise it."
)
NOTE_TOKEN_REFUSED = f"GitHub refused the token in {TOKEN_VARIABLE}."


@dataclass
class DomainTally:
    """The distinct addresses and commits seen at one domain, and the latest commit."""

    addresses: set[str] = field(default_factory=set)
    commits: int = 0
    latest: date | None = None

    def note(self, read: int) -> str:
        latest = "" if self.latest is None else f", latest {self.latest.isoformat()}"
        return (
            f"{len(self.addresses):,} address(es) in {self.commits:,} of the latest "
            f"{read:,} commits{latest}"
        )


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _day(value: Any) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return (moment if moment.tzinfo else moment.replace(tzinfo=UTC)).astimezone(UTC).date()


def _address(value: Any) -> str | None:
    """A commit's address, normalized; ``None`` for no-reply, bot or invalid addresses."""
    if not isinstance(value, str) or "[bot]" in value:
        return None
    text = value.strip().lower()
    if text.endswith(NOREPLY_SUFFIX) or text in NOREPLY_ADDRESSES:
        return None
    try:
        return normalize(EMAIL, text).value
    except NormalizationError:
        return None


def _site(address: str) -> str | None:
    """The registrable domain of an address's domain, or ``None``."""
    host = address.rpartition("@")[2]
    try:
        name = normalize(DOMAIN, host).value
    except NormalizationError:
        return None
    return registrable_domain(name)


def tally(commits: list[Any]) -> tuple[dict[str, DomainTally], int, int]:
    """Per-domain tallies, the free-mail address count and the commits left out."""
    domains: dict[str, DomainTally] = {}
    free_mail: set[str] = set()
    left_out = 0
    for item in commits:
        commit = _dict(_dict(item).get("commit"))
        when = _day(_dict(commit.get("author")).get("date"))
        addresses = {
            address
            for role in ("author", "committer")
            if (address := _address(_dict(commit.get(role)).get("email"))) is not None
        }
        if _dict(_dict(item).get("author")).get("type") == "Bot" or not addresses:
            left_out += 1
            continue
        seen: set[str] = set()
        for address in addresses:
            site = _site(address)
            if site is None:
                continue
            if site in FREE_MAIL:
                free_mail.add(address)
                continue
            entry = domains.setdefault(site, DomainTally())
            entry.addresses.add(address)
            if site not in seen:
                seen.add(site)
                entry.commits += 1
                if when is not None and (entry.latest is None or when > entry.latest):
                    entry.latest = when
    return domains, len(free_mail), left_out


class GithubEmailDomainsShuttle(Shuttle):
    """The email domains a repository's latest commits expose. See the module docstring."""

    meta = ShuttleMeta(
        name="github-email-domains",
        version="1.0.0",
        title="Email domains in a repository's commits (GitHub)",
        description=(
            "Reads the latest 100 commits of a public GitHub repository and counts, per email "
            "domain, how many distinct addresses its commits publish: each domain as a Domain "
            "with COMMIT_EMAILS_AT from the repository, the counts in the note. Free mail "
            "providers are only counted. Counts only: never an address, account or name."
        ),
        input_types=frozenset({REPOSITORY}),
        output_entity_types=frozenset({DOMAIN}),
        output_relationship_types=frozenset({COMMIT_EMAILS_AT}),
        mode=Mode.PASSIVE,
        sensitivity=Sensitivity.ORGANIZATION,
        network=True,
        rate_limit=RateLimit(requests=1, period_seconds=1),
        timeout_seconds=TIMEOUT_SECONDS,
        cache_ttl_seconds=24 * 3600,
        pivots=False,
        homepage="https://docs.github.com/en/rest/commits/commits",
        terms_url="https://docs.github.com/en/site-policy/github-terms/github-terms-of-service",
        usage_note=USAGE_NOTE,
        default_admiralty=ADMIRALTY,
        default_confidence=CONFIDENCE,
    )

    def __init__(
        self,
        *,
        http: httpx.AsyncClient | None = None,
        token: str | None = None,
        sleep: Sleep = asyncio.sleep,
        clock: Clock = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        """Every argument replaces the real one in tests."""
        self._http = http
        self._token = token
        self._sleep = sleep
        self._clock = clock
        self._wall_clock = wall_clock

    @classmethod
    def check_configuration(cls) -> None:
        """A set token must look like one; no token is fine."""
        load_token()

    async def run(self, ctx: ShuttleContext, entity: EntityInput) -> AsyncIterator[Finding]:
        host, owner, name = entity.value.split("/", 2)
        if host != GITHUB:
            ctx.note(NOTE_NOT_GITHUB)
            return
        client = GithubClient(
            self._http or ctx.http,
            token=self._token or load_token(),
            sleep=self._sleep,
            clock=self._clock,
            wall_clock=self._wall_clock,
            deadline=self._clock() + REQUEST_BUDGET_SECONDS,
            before_request=ctx.raise_if_cancelled,
        )
        try:
            ctx.progress("Reading the repository's latest commits.")
            body = await client.get(f"repos/{owner}/{name}/commits", {"per_page": str(MAX_COMMITS)})
            if body is None:
                ctx.note(NOTE_UNKNOWN)
                return
            if not isinstance(body, list):
                raise InvalidResponseError("the commit list is not a list")
            commits = body[:MAX_COMMITS]
            domains, free_mail, left_out = tally(commits)
            if left_out:
                ctx.note(NOTE_LEFT_OUT.format(count=left_out))
            if free_mail:
                ctx.note(NOTE_FREE_MAIL.format(count=free_mail))
            if not domains:
                ctx.note(NOTE_NONE)
                return
            ranked = sorted(
                domains.items(),
                key=lambda item: (-len(item[1].addresses), -item[1].commits, item[0]),
            )
            if len(ranked) > MAX_DOMAINS:
                ctx.note(NOTE_CAPPED.format(count=len(ranked), limit=MAX_DOMAINS))
            for site, entry in ranked[:MAX_DOMAINS]:
                yield EntityFinding(type=DOMAIN, value=site)
                yield RelationshipFinding(
                    type=COMMIT_EMAILS_AT,
                    source=entity.ref,
                    target=EntityRef(type=DOMAIN, value=site),
                    note=entry.note(len(commits)),
                )
        except RateLimitedError as error:
            ctx.note(NOTE_RATE_LIMITED)
            raise ShuttleFailedError(FailureReason.SOURCE_UNAVAILABLE) from error
        except TokenRefusedError as error:
            ctx.note(NOTE_TOKEN_REFUSED)
            raise ShuttleFailedError(FailureReason.SOURCE_UNAVAILABLE) from error
        except InvalidResponseError as error:
            raise ShuttleFailedError(FailureReason.SOURCE_INVALID_RESPONSE) from error
        except SourceUnavailableError as error:
            raise ShuttleFailedError(FailureReason.SOURCE_UNAVAILABLE) from error
        finally:
            ctx.progress(
                f"{client.requests} GitHub request(s), {client.retries} retried, "
                f"{client.rate_limited} rate-limited."
            )


__all__ = ["FREE_MAIL", "GithubEmailDomainsShuttle", "tally"]
