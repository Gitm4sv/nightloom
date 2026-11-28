# nightloom-shuttle-impersonation

A Nightloom Shuttle that looks for **accounts that may impersonate an organization**: its brand on code-hosting and package platforms, and its executives on GitHub. Fake recruiter accounts, look-alike package publishers and "CEO" profiles usually start on platforms anyone can sign up to. It only uses public APIs that need no key.

| Shuttle | Input | Asks | Findings |
| --- | --- | --- | --- |
| `impersonation-watch` (passive, person) | Organization | For each brand term: GitHub `GET /search/users?q=<term> in:login`, GitLab `GET /api/v4/groups?search=<term>`, and an exact check of `<term>`, `<term>official`, `<term>careers`, `<term>hr` and `<term>dev` on Docker Hub, npm, PyPI and Codeberg. For each listed executive: GitHub `GET /search/users?q="<name>" in:name`, then `GET /users/<login>` for at most 5 results (15 with a token) | Each account to review as a SocialProfile (`platform`, `profile_url`, and for profiles `display_name`, `company`, `website`, `created_at`, `followers`, `public_repos`) with `MAY_IMPERSONATE` to the Organization, the reason in the note |

## Brand terms

The organization's own name gives the first term: lower-case letters and digits, legal suffixes left out (`Florida Blue, Inc.` becomes `floridablue`). Terms shorter than four characters are not searched. More brands come from the watch list.

## The watch list

`NIGHTLOOM_IMPERSONATION_WATCH` in the worker's environment is one line of JSON keyed by the Organization's name as the case stores it:

```
NIGHTLOOM_IMPERSONATION_WATCH='{"Florida Blue": {"brands": ["floridablue", "bcbsfl"], "executives": ["Jane Example"], "owned": ["github:floridablue", "dockerhub:floridablue"]}}'
```

- `brands`: up to 10 more brand names.
- `executives`: up to 10 full names. An executive is reported only when a GitHub profile's display name **is** that name **and** the profile names the brand in its company, website or bio. A namesake with no tie to the brand is never reported, and the bio is read for that test only, never kept.
- `owned`: up to 100 `<platform>:<handle>` accounts the organization owns (`github`, `gitlab`, `dockerhub`, `npm`, `pypi`, `codeberg`). The Organization's `github_login` property counts as owned too. Owned accounts are skipped and counted in a note.

The list is read from the environment, never stored with a case, and never quoted in an error.

## Ratings and guardrails

- A lead, not proof. An exact brand handle or an executive match is **C3** (0.5). A login or group that only contains the brand is **C4** (0.3). Exact handles are often the organization's own forgotten accounts, so list yours under `owned`.
- Person-related: it outputs SocialProfiles and matches executives' names, so it runs only in cases whose owner allowed person entities, and never in an auto-pivot.
- No social networks. LinkedIn, X and Facebook offer no keyless lookup and are not scraped.
- GitHub allows 60 requests an hour without a token. `NIGHTLOOM_GITHUB_TOKEN` (shared with the GitHub Shuttles) raises the limit and the number of profiles read per executive.
