"""The person footprint Shuttle: what is publicly findable under a person's name.

A security assessment of an organization includes its people: what an
attacker can learn about an executive or an administrator from public
sources is what a phishing or pretexting attempt would be built on. Run on a
**Person** (a name), this Shuttle asks a fixed list of public sources
(:mod:`nightloom_shuttle_person_footprint.sources`) and adds:

- **profiles** whose display name carries the name (GitHub, Bluesky,
  Mastodon), each a SocialProfile with ``ACCOUNT_OF`` to the Person; the
  bio and location the profile shows are in that relationship's note, and
  a public email address on a GitHub profile is an Email with
  ``ACCOUNT_OF`` to the Person;
- **mentions** that carry the name: news articles (GDELT), Hacker News
  stories, a Wikidata entry, and, with the operator's credentials, court
  records (CourtListener) and Reddit posts. Each is a Document that
  ``MENTIONS`` the Person, and the URL where it is published.

**Leads, not identity.** A name is not a person: most names have namesakes,
and nothing here proves that a profile or an article is about the person the
case means. Every finding is rated **C4** (confidence 0.3) with a note that
says so, and every run with results repeats it. Review each lead and delete
the ones about someone else.

**People.** It has the ``person`` sensitivity: it runs only in cases whose
owner allowed person-related entities (with a recorded reason), and never in
an auto-pivot (``pivots=False``, and auto-pivot never plans a person-related
Shuttle). What it keeps from each source is listed in
:mod:`~nightloom_shuttle_person_footprint.sources`; no result is left out
for what it is about. It asks no people-search site or data broker.

A name that carries quotes or other search operators is not searched: a
note says why. A source that answers unclearly is listed
in a note; the job fails as ``source_unavailable`` only when none answered.
"""

import asyncio
import time
from collections.abc import AsyncIterator

import httpx

from nightloom_core.entities import EntityType, Sensitivity
from nightloom_core.provenance import NOTE_MAX_LENGTH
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
from nightloom_shuttle_github.client import Clock, GithubClient, Sleep
from nightloom_shuttle_github.config import load_token
from nightloom_shuttle_person_footprint.config import (
    COURTLISTENER_VARIABLE,
    REDDIT_ID_VARIABLE,
    RedditCredentials,
    load_courtlistener_token,
    load_reddit_credentials,
)
from nightloom_shuttle_person_footprint.names import is_usable
from nightloom_shuttle_person_footprint.sources import (
    COURTLISTENER,
    REDDIT,
    Lookups,
    Mention,
    Profile,
)

PERSON = EntityType.PERSON
PROFILE = EntityType.SOCIAL_PROFILE
EMAIL = EntityType.EMAIL
DOCUMENT = EntityType.DOCUMENT
URL = EntityType.URL
ACCOUNT_OF = RelationType.ACCOUNT_OF
MENTIONS = RelationType.MENTIONS

LEAD = ("C4", 0.3)
TIMEOUT_SECONDS = 240
REQUEST_BUDGET_SECONDS = 200
MAX_PROFILES = 150
MAX_MENTIONS = 250

USAGE_NOTE = (
    "Leads only: a name has namesakes, so every finding is rated C4 and must be reviewed. "
    "Person-related: for authorized assessments, in cases that allow it. Follow each "
    "source's terms (GDELT, CourtListener, Reddit's Data API, GitHub, Bluesky, Mastodon)."
)
NOTE_NAME = (
    "Not searched: the name must be letters, digits, spaces and . ' - only, three characters "
    "or more, so it can be sent as a quoted phrase. Nothing was queried."
)
NOTE_ASKED = "Asked {count:,} source(s): {sources}."
NOTE_NOT_CONFIGURED = (
    "Not asked, no credentials configured: {sources}. "
    f"See {COURTLISTENER_VARIABLE} and {REDDIT_ID_VARIABLE}."
)
NOTE_UNCLEAR = "{count:,} source(s) did not answer clearly: {sources}."
NOTE_FOUND = "Found {profiles:,} profile(s) with this name and {mentions:,} mention(s) of it."
NOTE_NONE = "Found no profile with this name and no mention of it in the sources asked."
NOTE_LEAD = (
    "A name is not a person: these may be namesakes. Every finding is a lead rated C4; "
    "review each and delete the ones about someone else."
)
NOTE_CAPPED = "Kept the first {profiles:,} profile(s) and {mentions:,} mention(s)."
PROFILE_NOTE = "display name is this name; may be someone else"
EMAIL_NOTE = "public email address of a {platform} account with this name; may be someone else"
PUBLISHED_NOTE = "where it is published"


def _profile_note(profile: Profile) -> str:
    """The lead warning, then the location and bio the profile shows."""
    note = ". ".join((PROFILE_NOTE, *profile.details))
    return note if len(note) <= NOTE_MAX_LENGTH else note[: NOTE_MAX_LENGTH - 1].rstrip() + "…"


def _document_value(mention: Mention) -> str:
    where = f"{mention.source}, {mention.day}" if mention.day else mention.source
    return f"{mention.title} ({where})"


def _mention_note(mention: Mention) -> str:
    when = f", {mention.day}" if mention.day else ""
    note = f"{mention.kind} ({mention.source}{when}) found by name; may be about someone else"
    if mention.detail:
        note = f"{note}. {mention.detail}"
    return note if len(note) <= NOTE_MAX_LENGTH else note[: NOTE_MAX_LENGTH - 1].rstrip() + "…"


class PersonFootprintShuttle(Shuttle):
    """What is publicly findable under a person's name. See the module docstring."""

    meta = ShuttleMeta(
        name="person-footprint",
        version="1.0.0",
        title="Public footprint of a person",
        description=(
            "Looks up a person's name in public sources: accounts with that display "
            "name on GitHub, Bluesky and Mastodon (SocialProfiles, ACCOUNT_OF), and mentions "
            "of the name in news (GDELT), Hacker News, Wikidata and, with the operator's "
            "credentials, court records (CourtListener) and Reddit (Documents that MENTION "
            "the person, with their URLs). Every finding is a lead rated C4: a name has "
            "namesakes. Keeps what a profile shows (bio, location, public email) and the title "
            "and link of each mention. Person-related: runs only in cases that allow it."
        ),
        input_types=frozenset({PERSON}),
        output_entity_types=frozenset({PROFILE, EMAIL, DOCUMENT, URL}),
        output_relationship_types=frozenset({ACCOUNT_OF, MENTIONS}),
        mode=Mode.PASSIVE,
        sensitivity=Sensitivity.PERSON,
        network=True,
        # Per host. GDELT asks for at most one request every five seconds; it gets one a run.
        rate_limit=RateLimit(requests=1, period_seconds=2),
        timeout_seconds=TIMEOUT_SECONDS,
        cache_ttl_seconds=24 * 3600,
        pivots=False,
        homepage=(
            "https://github.com/TheRealNightmare/nightloom/tree/main/shuttles/person-footprint"
        ),
        usage_note=USAGE_NOTE,
        default_admiralty=LEAD[0],
        default_confidence=LEAD[1],
    )

    def __init__(
        self,
        *,
        http: httpx.AsyncClient | None = None,
        github_token: str | None = None,
        courtlistener_token: str | None = None,
        reddit: RedditCredentials | None = None,
        use_environment: bool = True,
        sleep: Sleep = asyncio.sleep,
        clock: Clock = time.monotonic,
    ) -> None:
        """Every argument replaces the real one in tests.

        ``use_environment=False`` keeps the credentials to the ones given here.
        """
        self._http = http
        self._github_token = github_token
        self._courtlistener_token = courtlistener_token
        self._reddit = reddit
        self._use_environment = use_environment
        self._sleep = sleep
        self._clock = clock

    @classmethod
    def check_configuration(cls) -> None:
        """Credentials that are set must be well-formed; none is required."""
        load_token()
        load_courtlistener_token()
        load_reddit_credentials()

    async def run(self, ctx: ShuttleContext, entity: EntityInput) -> AsyncIterator[Finding]:
        name = " ".join(entity.value.split())
        if not is_usable(name):
            ctx.note(NOTE_NAME)
            return
        env = self._use_environment
        github_token = self._github_token or (load_token() if env else None)
        court_token = self._courtlistener_token or (load_courtlistener_token() if env else None)
        reddit = self._reddit or (load_reddit_credentials() if env else None)
        http = self._http or ctx.http
        deadline = self._clock() + REQUEST_BUDGET_SECONDS
        run = Lookups(
            ctx=ctx,
            http=http,
            github=GithubClient(
                http,
                token=github_token,
                sleep=self._sleep,
                clock=self._clock,
                deadline=deadline,
                before_request=ctx.raise_if_cancelled,
            ),
            clock=self._clock,
            deadline=deadline,
            name=name,
        )
        not_configured: list[str] = []
        try:
            await run.github_profiles(with_token=github_token is not None)
            await run.bluesky_profiles()
            await run.mastodon_profiles()
            await run.wikidata_entries()
            await run.news_articles()
            await run.hacker_news_stories()
            if court_token is not None:
                await run.court_records(court_token)
            else:
                not_configured.append(f"{COURTLISTENER} (court records)")
            if reddit is not None:
                await run.reddit_posts(reddit)
            else:
                not_configured.append(REDDIT)
        finally:
            ctx.progress(f"{run.requests + run.github.requests} request(s).")

        asked = sorted(run.answered | run.unclear)
        ctx.note(NOTE_ASKED.format(count=len(asked), sources=", ".join(asked)))
        if not_configured:
            ctx.note(NOTE_NOT_CONFIGURED.format(sources=", ".join(not_configured)))
        unclear = sorted(run.unclear - run.answered)
        if unclear:
            ctx.note(NOTE_UNCLEAR.format(count=len(unclear), sources=", ".join(unclear)))
        if not run.answered:
            raise ShuttleFailedError(FailureReason.SOURCE_UNAVAILABLE)

        profiles = list(run.profiles.values())
        mentions = list(run.mentions.values())
        if not profiles and not mentions:
            ctx.note(NOTE_NONE)
            return
        ctx.note(NOTE_FOUND.format(profiles=len(profiles), mentions=len(mentions)))
        ctx.note(NOTE_LEAD)
        if len(profiles) > MAX_PROFILES or len(mentions) > MAX_MENTIONS:
            profiles, mentions = profiles[:MAX_PROFILES], mentions[:MAX_MENTIONS]
            ctx.note(NOTE_CAPPED.format(profiles=len(profiles), mentions=len(mentions)))

        emails: set[str] = set()
        for profile in profiles:
            yield EntityFinding(
                type=PROFILE,
                value=profile.url,
                properties={
                    "platform": profile.platform,
                    "profile_url": profile.url,
                    **profile.properties,
                },
            )
            yield RelationshipFinding(
                type=ACCOUNT_OF,
                source=EntityRef(type=PROFILE, value=profile.url),
                target=entity.ref,
                note=_profile_note(profile),
            )
            if profile.email is not None and profile.email.casefold() not in emails:
                emails.add(profile.email.casefold())
                yield EntityFinding(type=EMAIL, value=profile.email)
                yield RelationshipFinding(
                    type=ACCOUNT_OF,
                    source=EntityRef(type=EMAIL, value=profile.email),
                    target=entity.ref,
                    note=EMAIL_NOTE.format(platform=profile.platform),
                )
        for mention in mentions:
            document = _document_value(mention)
            yield EntityFinding(type=DOCUMENT, value=document, properties={"title": mention.title})
            yield RelationshipFinding(
                type=MENTIONS,
                source=EntityRef(type=DOCUMENT, value=document),
                target=entity.ref,
                note=_mention_note(mention),
            )
            yield EntityFinding(type=URL, value=mention.url, properties={"title": mention.title})
            yield RelationshipFinding(
                type=MENTIONS,
                source=EntityRef(type=DOCUMENT, value=document),
                target=EntityRef(type=URL, value=mention.url),
                note=PUBLISHED_NOTE,
            )


__all__ = ["LEAD", "PersonFootprintShuttle"]
