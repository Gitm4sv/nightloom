# nightloom-shuttle-ransomware-live

A Nightloom Shuttle for **ransomware leak-site claims** against a site, from [ransomware.live](https://www.ransomware.live/) ([API v2](https://www.ransomware.live/apidocs), free, no key). It keeps **claim metadata only**: never the group's .onion page, its description text, screenshots, ransom or data-size figures, or anything leaked.

| Shuttle | Input | Asks | Findings |
| --- | --- | --- | --- |
| `ransomware-live` (passive, organization, no key) | Domain | `GET https://api.ransomware.live/v2/searchvictims/<site>` | The claims against the site, as Breaches with `BREACH_OF` to the domain. For a subdomain, the site's registrable domain is asked for (with `HAS_SUBDOMAIN` to the input) |

A claim is a Breach named `Ransomware claim: <victim> (<group>)`, so one group's claim against one victim is one entity however often it is listed. It carries `title` (the victim's name), `threat_actor` (the group), `breach_date` (the attack date), `added_at` (when ransomware.live saw the post), `country`, `sector`, `press_coverage` and `reference_url` (the claim's page on ransomware.live). Those fields were added to the core `BreachProperties` for this Shuttle.

## Matching

ransomware.live's search is a loose keyword match (a search for one company can return others whose description mentions it). The Shuttle keeps only records whose own `domain` field has the **same registrable domain** as the input (`www.example.com` and `https://example.com/about` both match `example.com`). Records for other sites, or with no site, are dropped and counted in a job note. Claims with no domain on ransomware.live are therefore not found from a Domain.

## Ratings

A leak-site post is a criminal group's **claim**, not a confirmed breach: groups exaggerate, repost old data and sometimes name the wrong company. ransomware.live is a reliable tracker, so a claim is rated **B3** (confidence 0.6), and **B2** (0.75) when ransomware.live links press reports about it.

## Errors and politeness

- One request a run, at most one every 3 seconds. Results are cached for 12 hours. `pivots=False`: auto-pivot never follows it.
- **404** means no match (a note says so). **429**: waits for `Retry-After` (10 seconds without one) at most twice and never longer than 30 seconds. **5xx** or a network error: retried twice, after 2 and 5 seconds, then `source_unavailable`. Any other status, or an answer that is not a list, is `source_invalid_response`.
- Only `api.ransomware.live` is contacted, through `ctx.http` (SSRF guard, 5 MB cap, Nightloom's `User-Agent`). At most 200 claims are kept, most recent first.

## Tests

`shuttles/ransomware-live/tests/` answer from a fake API (`httpx.MockTransport` behind the SDK's guarded client) with fictional claims. They cover matching by site, subdomains, duplicates, placeholders such as `N/A`, press-reported ratings, the cap, 404, 429, 5xx, unreadable answers, cancellation, and that no description, .onion link, screenshot or ransom figure reaches a finding or a note.

Licensed under the Apache License 2.0, like the rest of Nightloom.
