"""The ransomware.live Shuttle: ransomware leak-site claims against a site.

ransomware.live (https://www.ransomware.live/) monitors ransomware groups'
leak sites and lists the victims they claim. Its free API v2 needs no key.
The Shuttle asks ``searchvictims/<site>`` through ``ctx.http`` only
(:mod:`nightloom_shuttle_ransomware_live.client`) and keeps **claim metadata
only** (:mod:`nightloom_shuttle_ransomware_live.victims`): never the group's
.onion page, its description text, screenshots or leaked data.

``ransomware-live`` (Domain, passive, free, no key)
    The claims *against the site*: the search is a loose keyword match, so
    only records whose own ``domain`` has the same registrable domain as the
    input are kept (a subdomain is looked up by its registrable domain, with
    ``HAS_SUBDOMAIN`` to the input). Each claim becomes a Breach named
    ``Ransomware claim: <victim> (<group>)`` with ``BREACH_OF`` to the
    domain, carrying the group (``threat_actor``), attack date
    (``breach_date``), when ransomware.live saw it (``added_at``), country,
    sector, whether press reports are linked and its ransomware.live page.

A leak-site post is a criminal group's **claim**, not a confirmed breach:
groups exaggerate, repost old data and sometimes name the wrong company. The
source is a reliable tracker, so a claim is rated **B3** (0.6), and **B2**
(0.75) when ransomware.live links press reports about it.
"""

import asyncio
import time
from collections.abc import AsyncIterator
from datetime import UTC

import httpx

from nightloom_core.entities import EntityType, Sensitivity
from nightloom_core.normalize import registrable_domain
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
from nightloom_shuttle_ransomware_live.client import (
    Clock,
    InvalidResponseError,
    RansomwareLiveClient,
    Sleep,
    SourceUnavailableError,
)
from nightloom_shuttle_ransomware_live.victims import (
    InvalidVictimError,
    VictimClaim,
    parse_victim,
)

DOMAIN = EntityType.DOMAIN
BREACH = EntityType.BREACH
BREACH_OF = RelationType.BREACH_OF
HAS_SUBDOMAIN = RelationType.HAS_SUBDOMAIN

MAX_CLAIMS = 200
ADMIRALTY, CONFIDENCE = "B3", 0.6
PRESS_REPORTED = ("B2", 0.75)

HOMEPAGE = "https://www.ransomware.live/apidocs"
TERMS_URL = "https://www.ransomware.live/t&c"
USAGE_NOTE = (
    "Data from ransomware.live: ransomware groups' leak-site claims, not confirmed "
    "breaches. Free API, no key, rate-limited; credit ransomware.live when you share it."
)

NOTE_NO_CLAIM = "ransomware.live lists no ransomware claim against this site."
NOTE_SITE_LOOKUP = "Asked about {domain}: claims are matched by the site's domain."
NOTE_OTHER_SITES = "Ignored {count:,} search result(s) for other sites or with no site."
NOTE_MALFORMED = "Ignored {count:,} malformed record(s) in ransomware.live's answer."
NOTE_CAPPED = "ransomware.live lists {count:,} claims; added the {limit:,} most recent."


def rating(claim: VictimClaim) -> tuple[str | None, float | None]:
    """The (admiralty, confidence) override of a claim's findings; ``None`` keeps B3/0.6."""
    if claim.press_coverage:
        return PRESS_REPORTED
    return None, None


def _recency(claim: VictimClaim) -> str:
    """A sort key: when ransomware.live saw the claim, else its attack date (UTC, ISO)."""
    if claim.discovered_at is not None:
        return claim.discovered_at.astimezone(UTC).isoformat()
    if claim.attack_date is not None:
        return claim.attack_date.isoformat()
    return ""


class RansomwareLiveShuttle(Shuttle):
    """Ransomware leak-site claims against a site. See the module docstring."""

    meta = ShuttleMeta(
        name="ransomware-live",
        version="1.0.0",
        title="Ransomware claims against a site (ransomware.live)",
        description=(
            "Lists the ransomware leak-site claims against a site from ransomware.live's free "
            "API (no key): each claim's victim, ransomware group, attack date, country, sector "
            "and whether the press reported it, as a Breach linked to the domain with "
            "BREACH_OF. Claims are the groups' own, not confirmed breaches. Metadata only: "
            "never .onion links, leaked files or the groups' text."
        ),
        input_types=frozenset({DOMAIN}),
        output_entity_types=frozenset({BREACH, DOMAIN}),
        output_relationship_types=frozenset({BREACH_OF, HAS_SUBDOMAIN}),
        mode=Mode.PASSIVE,
        sensitivity=Sensitivity.ORGANIZATION,
        network=True,
        rate_limit=RateLimit(requests=1, period_seconds=3),
        timeout_seconds=90,
        cache_ttl_seconds=12 * 3600,
        pivots=False,
        homepage=HOMEPAGE,
        terms_url=TERMS_URL,
        usage_note=USAGE_NOTE,
        default_admiralty=ADMIRALTY,
        default_confidence=CONFIDENCE,
    )

    def __init__(
        self,
        *,
        http: httpx.AsyncClient | None = None,
        sleep: Sleep = asyncio.sleep,
        clock: Clock = time.monotonic,
    ) -> None:
        """``http``, ``sleep`` and ``clock`` replace the real ones in tests.

        A given ``http`` client stays open: whoever made it closes it.
        """
        self._http = http
        self._sleep = sleep
        self._clock = clock

    def _client(self, ctx: ShuttleContext) -> RansomwareLiveClient:
        return RansomwareLiveClient(
            self._http or ctx.http,
            sleep=self._sleep,
            clock=self._clock,
            deadline=self._clock() + self.meta.timeout_seconds * 0.75,
            before_request=ctx.raise_if_cancelled,
        )

    @staticmethod
    def _claims(ctx: ShuttleContext, items: list[object], site: str) -> list[VictimClaim]:
        """The claims against ``site``, one per group and victim, most recent first."""
        kept: dict[str, VictimClaim] = {}
        malformed = elsewhere = 0
        for item in items:
            try:
                claim = parse_victim(item)
            except InvalidVictimError:
                malformed += 1
                continue
            if claim.site != site:
                elsewhere += 1
                continue
            kept.setdefault(claim.value.casefold(), claim)
        if elsewhere:
            ctx.note(NOTE_OTHER_SITES.format(count=elsewhere))
        if malformed:
            ctx.note(NOTE_MALFORMED.format(count=malformed))
        ordered = sorted(kept.values(), key=_recency, reverse=True)
        if len(ordered) > MAX_CLAIMS:
            ctx.note(NOTE_CAPPED.format(count=len(ordered), limit=MAX_CLAIMS))
        return ordered[:MAX_CLAIMS]

    async def run(self, ctx: ShuttleContext, entity: EntityInput) -> AsyncIterator[Finding]:
        client = self._client(ctx)
        site = registrable_domain(entity.value) or entity.value
        target = EntityRef(type=DOMAIN, value=site)
        try:
            if site != entity.value:
                ctx.note(NOTE_SITE_LOOKUP.format(domain=site))
                yield EntityFinding(type=DOMAIN, value=site)
                yield RelationshipFinding(type=HAS_SUBDOMAIN, source=target, target=entity.ref)
            ctx.progress("Asking ransomware.live for claims against the site.")
            items = await client.search_victims(site)
            claims = self._claims(ctx, items, site)
            if not claims:
                ctx.note(NOTE_NO_CLAIM)
            for claim in claims:
                admiralty, confidence = rating(claim)
                yield EntityFinding(
                    type=BREACH,
                    value=claim.value,
                    properties=claim.properties(),
                    admiralty=admiralty,
                    confidence=confidence,
                )
                yield RelationshipFinding(
                    type=BREACH_OF,
                    source=EntityRef(type=BREACH, value=claim.value),
                    target=target,
                    admiralty=admiralty,
                    confidence=confidence,
                )
        except InvalidResponseError as error:
            raise ShuttleFailedError(FailureReason.SOURCE_INVALID_RESPONSE) from error
        except SourceUnavailableError as error:
            raise ShuttleFailedError(FailureReason.SOURCE_UNAVAILABLE) from error
        finally:
            ctx.progress(
                f"{client.requests} ransomware.live request(s), {client.retries} retried, "
                f"{client.rate_limited} rate-limited."
            )


__all__ = [
    "ADMIRALTY",
    "CONFIDENCE",
    "MAX_CLAIMS",
    "PRESS_REPORTED",
    "RansomwareLiveShuttle",
    "rating",
]
