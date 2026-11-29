# nightloom-shuttle-person-footprint

A Nightloom Shuttle (`person-footprint`, *Public footprint of a person*): what is publicly findable under a person's name. A security assessment of an organization includes its people: what an attacker can learn about an executive or an administrator from public sources is what a phishing or pretexting attempt would be built on.

Every result is a **lead**, rated **C4** (confidence 0.3). A name is not a person: most names have namesakes, and nothing here proves that a profile or an article is about the person the case means. Review each lead and delete the ones about someone else.

| Input | Findings |
| --- | --- |
| Person (a full name, a single name or a handle) | Accounts whose display name carries the name, as SocialProfiles with `ACCOUNT_OF` to the Person (the profile's bio and location are in that relationship's note). A public email address on a GitHub profile, as an Email with `ACCOUNT_OF` to the Person. Pages that carry the name, each as a Document that `MENTIONS` the Person, and the URL where it is published (`MENTIONS` from the Document) |

## Sources

Each is a public API on a constant host, asked for the name as a quoted phrase. None is a people-search site or a data broker, and nothing behind a sign-in is read.

| Source | Asked at | Kept when | Needs |
| --- | --- | --- | --- |
| GitHub | `api.github.com/search/users?q="<name>" in:name type:user`, then `users/<login>` for at most 10 results (30 with a token) | the display name carries the name | `NIGHTLOOM_GITHUB_TOKEN` (optional) |
| Bluesky | `public.api.bsky.app/xrpc/app.bsky.actor.searchActors` | the display name carries the name | nothing |
| Mastodon | `mastodon.social/api/v2/search?type=accounts` | the display name carries the name | nothing |
| Wikidata | `wbsearchentities`, then `wbgetentities` for at most 20 items | the item is a person whose label carries the name | nothing |
| GDELT | `api.gdeltproject.org/api/v2/doc/doc?mode=artlist` (news of the last months) | GDELT matched the phrase in the article | nothing |
| Hacker News | `hn.algolia.com/api/v1/search?tags=story` | the story's title or text carries the name | nothing |
| CourtListener | `www.courtlistener.com/api/rest/v4/search/`, once for opinions (`type=o`) and once for federal dockets (`type=r`) | CourtListener matched the phrase in the record | `NIGHTLOOM_COURTLISTENER_TOKEN` |
| Reddit | application-only OAuth, then `oauth.reddit.com/search?type=link` | the post's title or text carries the name | `NIGHTLOOM_REDDIT_CLIENT_ID`, `NIGHTLOOM_REDDIT_CLIENT_SECRET` |

Sites that offer no public API for this, or forbid automated reading (LinkedIn, X, Facebook, Instagram, TikTok), are not asked: reading them would mean scraping behind a sign-in or a bot check.

## Credentials

Set in the worker's environment; all optional. A source without its credentials is skipped, and a job note says so.

- `NIGHTLOOM_COURTLISTENER_TOKEN`: the API token of a free [CourtListener](https://www.courtlistener.com/help/api/rest/) account (40 hexadecimal characters). A run makes two requests to CourtListener, at most one every two seconds; results are cached for 24 hours, so a person is asked about once a day at most. With an allowance of 5 requests a minute, 50 an hour and 125 a day, that is about 25 fresh runs an hour and 60 a day. A request over the allowance (429) counts as "did not answer clearly".
- `NIGHTLOOM_REDDIT_CLIENT_ID` and `NIGHTLOOM_REDDIT_CLIENT_SECRET`: a Reddit app you registered at <https://www.reddit.com/prefs/apps>. Reddit's Data API is not open to unregistered clients, and its terms apply to your use.
- `NIGHTLOOM_GITHUB_TOKEN`: the GitHub Shuttles' optional token, reused here.

## Guardrails

- **People.** The Shuttle has the `person` sensitivity: it runs only in cases whose owner allowed person-related entities, with a recorded reason, and never in an auto-pivot.
- **Names.** A full name, a single name or a handle is searched (three characters or more). Only a name carrying quotes or search operators is not sent, so the query stays a quoted phrase.
- **Loose matching.** A display name matches when it carries the name's words together, or starts with the first and ends with the last: `Alex Q. Example` and `Dr Alex Example` are `Alex Example`. Expect more namesakes.
- **What is kept.** A profile keeps its address, platform, display name, creation date, follower count, its bio and, on GitHub, the company, website, location and public email address its owner typed. A mention keeps its title, where and when it was published and its address and, in the relationship's note, who posted it and the first 300 characters of its text where the source shows them (Reddit, Hacker News, the matching passage of a court opinion).
- **Nothing is left out for what it is about.** Bankruptcy cases, posts marked adult, Wikidata entries of people who have died, and accounts flagged `noindex` (Mastodon) or signed-in-only (Bluesky) are kept like any other result. Only automated accounts (bots, groups, organizations) are skipped.
- **Unclear answers are not results.** A source that is blocked, rate limited or down is listed in a note. The job fails as *source unavailable* only when no source answered.

Documents and URLs are not person-related entity types in Nightloom's model, so an export does **not** redact them by default, although their titles carry the person's name. A profile's bio and location are in a relationship note, which an export removes together with the redacted profile. Review an export of a case that used this Shuttle before sharing it.

At most 50 profiles and 50 mentions per source, 150 and 250 per run. Timeout 240 seconds; no request starts after 200. One request every two seconds per host. Results are cached for 24 hours.

## Installing it

Like every built-in Shuttle, it must be a dependency of `apps/worker/pyproject.toml` (with a `[tool.uv.sources]` entry), have its `pyproject.toml` among the bind mounts of `apps/api/Dockerfile`, and be in `uv.lock` (`uv lock`). The three credentials must be passed to the `worker` service in `deploy/compose.yaml`. See [Adding a built-in Shuttle](../../CONTRIBUTING.md#adding-a-built-in-shuttle).

## Tests

`shuttles/person-footprint/tests/` answer from a fake for every source (`httpx.MockTransport` behind the SDK's guarded client), with a fictional person. They cover name matching, what is kept, names that are never sent, missing credentials, sources that are down, cancellation, and that nothing a source shows beyond the kept fields, and no credential, reaches a finding or a note.

Licensed under the Apache License 2.0, like the rest of Nightloom.
