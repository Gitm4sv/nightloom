# nightloom-shuttle-darkweb

A Nightloom Shuttle for **mentions of a domain or an organization on the dark web**. It searches onion sites for the name, over Tor, and keeps each result's **title and .onion address only**: a result's page is never opened, and nothing is downloaded or posted.

| Shuttle | Input | Asks | Findings |
| --- | --- | --- | --- |
| `darkweb-mentions` (passive, organization) | Domain, Organization | One search per source, over Tor: the Ahmia search engine (built in) and your own list of onion search engines and forums | Each result that shows the name, as a Document that `MENTIONS` the input, and its URL (a .onion address) |

## Setting it up

1. **Start Tor.** `make up DARKWEB=1` starts the optional `tor` Compose service (profile `darkweb`, [`deploy/tor`](../../deploy/tor/Dockerfile)). Only the worker can reach it, and it accepts connections to .onion addresses only (`OnionTrafficOnly`). To use a Tor you run elsewhere, set `NIGHTLOOM_TOR_PROXY=socks5://<host>:<port>`.
2. **Optionally add sources** in `.env` as one line of JSON, `NIGHTLOOM_DARKWEB_SOURCES`:

   ```
   NIGHTLOOM_DARKWEB_SOURCES='[{"name": "Example Forum", "kind": "forum", "search_url": "http://<56 characters>.onion/search.php?keywords={query}", "cookie": "session=...", "result_pattern": "showthread\\.php\\?tid=[0-9]+"}]'
   ```

   | Field | Meaning |
   | --- | --- |
   | `name` | What findings and notes call the source (1 to 40 characters). |
   | `kind` | `search`: a search engine, whose results are pages on other onion sites. `forum`: a site searched for its own pages. |
   | `search_url` | The address of the source's search on a v3 .onion host, with `{query}` once where the term goes. Run a search there in Tor Browser and copy the address. |
   | `cookie` (optional) | The `Cookie` header of a session **you** opened there, signed in with an account you hold. Copy it from Tor Browser's network tools. |
   | `result_pattern` (optional) | A regular expression that a result's address matches. With it every matching link on the answer is a result (the source's own search is trusted); without it only links whose text, or the box around them, shows the name. |
   | `user_agent` (optional) | Sent to this source instead of Nightloom's `User-Agent`, for sites that tie a session to the browser that opened it. |

   At most 20 sources. `NIGHTLOOM_DARKWEB_AHMIA=false` turns the built-in Ahmia source off. The worker refuses to start on a malformed value and says which rule it breaks, without quoting it.

No onion addresses of forums ship with Nightloom: they change often, and a wrong one is usually a phishing copy. Take each from a source you trust.

## Forums that need an account

A forum is searched with a **session cookie you supply**, never with a username and password: the Shuttle does not sign in, register, solve a CAPTCHA or pass a waiting page. You do that once in Tor Browser and copy the cookie. When the session ends, the job's note names the source and asks for a new one.

With the cookie the Shuttle sends one `GET` request to the forum's search per run (at most one request every 5 seconds per host) and reads the list of results. It never posts, replies, votes, messages, buys or opens a result. The cookie is sent to that one host only, never follows a redirect to another, and is never logged, stored with a case or shown.

Use only accounts you hold, and check what applies to you first: a forum's rules, your employer's and the law where you are. This is the one place Nightloom reads behind a sign-in; see [ETHICS.md](../../ETHICS.md).

## What the sources learn

A search tells the source the term. Searching a name tells Ahmia, or a forum **together with the account used**, that someone is interested in it. Tor hides where the request comes from, not what it asks. Results are cached for 6 hours, and auto-pivot never runs this Shuttle (`pivots=False`).

Ahmia's `robots.txt` asks crawlers to stay out of `/search/`. The Shuttle is not a crawler: it sends the one search a person asked for and follows no result. If you would rather not, turn Ahmia off.

## What is kept

- **Kept:** a result's title (at most 200 characters) and its address, without its fragment, session parameters or parameters that carry the search term.
- **Replaced:** every email address in a title, and a password or hash glued to one (`name@example.com:secret`), becomes `[email]`.
- **Never kept:** the text around a result (used only to check that it shows the name), a result's page, post bodies, attachments, leaked files, or anything about the forum account.

## Matching

Only results that show the name are kept: `example.com` matches `www.example.com` and `admin@example.com`, but neither `notexample.com` nor `example.community`. An organization's name is matched as a whole phrase, whatever its case. Names shorter than 4 characters are not searched. Results that do not show the name are counted in a job note.

## Ratings

Anyone can write anything on these sites, and a search engine's index may be stale. Every finding is rated **C4** (confidence 0.3): an unverified lead. Review each in Tor Browser on a machine meant for it, and never download what a page offers.

## Errors

- **Tor is not running:** a note says how to start it; the job fails as `source_unavailable`.
- **A source wants a sign-in** (401, 403, or a redirect to its sign-in page), or does not answer clearly (down, slow, another status): it is named in a note and the others still count. The job fails only when no source answered.
- A network error or a 429/5xx is retried once after 5 seconds. Each source gets 200 seconds. An answer longer than 4 MB is read in part.
- Redirects are followed on the source's own host only, at most 3.

## Tests

`shuttles/darkweb/tests/` answer from fake onion sites (`httpx.MockTransport` behind the onion client) and a fake SOCKS5 proxy on the loopback interface. No test uses Tor or the network.

Licensed under the Apache License 2.0, like the rest of Nightloom.
