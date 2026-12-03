# Learnings

Running notes from driving site2cli API-first against real sites and fixing what broke.
Newest entries at the bottom of each section. Tracking issue: #52.

## Method

- **API-first, no LLM in the loop.** `discover` turns a page's traffic into actions; the calling
  agent (Claude Code) then drives `site2cli run`. On WebArena-Verified shop-admin this answered
  31 of 32 attempted retrieval tasks from one discovered endpoint. That is not a benchmark score:
  the 32 were picked because that endpoint could answer them.
- **A benchmark finds bugs unit tests do not.** Every bug below was invisible to 620 passing tests
  because the fixtures were friendlier than a real server (lower-case headers, dotted hostnames,
  JSON regardless of `Accept`, honest status codes).
- **Reproduce on the real site, then pin it with a local server.** Each fix has a test that fails
  with the source change stashed. A test that was never seen failing proves nothing.

## What real servers do that fixtures did not

| Assumption in the code | What the real site did | Fix |
|---|---|---|
| Response header is `content-type` | HTTP/1.1 keeps `Content-Type`; only HTTP/2 lower-cases | #53 |
| Cookie domain matches request host | stdlib cookie jar treats `localhost` as `localhost.local` | #53 |
| An API endpoint returns JSON | Same URL serves a page or data depending on `Accept` | #53 |
| `--json` output is JSON | Rich wrapped long lines and ate `[...]` as markup | #53 |
| Discovery sees every parameter | It sees one page load; filters and sort were never recorded | #54 |
| HTTP 200 means it worked | Logged-out calls return 200 with `{"ajaxExpired": 1}` | #55 |
| An endpoint's method can be found by its description | Without an LLM pass there is no description; the generated client was never used | #57 |
| Python-safe names are fine on the wire | `paging[pageSize]` was sent as `paging_pagesize` | #57 |
| A hostname identifies a site | Two apps on one host, different ports, shared one registry row, spec and client | #60 |
| Re-discovering a site refreshes it | It replaced parameters, spec and client with one page's view and reset the stats | #61 |
| Every page's data arrives as JSON | Reviews, search terms, reports and order lines are server-rendered tables with no data request at all | #65 |
| One page shows what a site can do | Each admin grid is its own page; one run now loads several in one browser session | #64 |

## Design rules that came out of it

- **Never drop input silently.** An argument the tool does not recognise is forwarded (safe
  methods) or rejected before dispatch (writes). A plausible, successful, wrong answer is the
  worst outcome for an agent, because it cannot tell.
- **A caller error is not evidence about the action.** It must not bump failure counters and
  must not fall through to another tier that would act on the same arguments.
- **Success needs evidence, not just a status code.** Compare the response's top-level shape with
  what discovery recorded before promoting a transport to `http_verified`.
- **Fix both paths.** The generated-client path and the raw HTTP path drifted twice (Accept
  header, shape check). When changing one, test both — parametrise the test over the two.
- **Features collide where they meet, not where they are written.** Five branches built in
  parallel were each correct alone. The bugs appeared on merging: HAR export wrote a `--header`
  secret in clear text (neither branch knew of the other), and re-discovery merged a port-80
  discovery into another port's site once bare hosts could resolve fuzzily. Re-run the suite and
  re-read the seams after every merge, not just the diff of each branch.
- **A fuzzy lookup is for reads.** `get_site("localhost")` resolving to the only site on that
  host is friendly; a write through the same alias silently touched nothing, and a merge through
  it touched the wrong site. Writes need the exact stored key.
- **A credential is a credential whatever it is named.** Name-based redaction (`auth`, `token`,
  `cookie`) missed `X-M2-Admin-Auto-Login`. Anything the user passed as a secret is redacted by
  provenance, not by pattern.
- **Say what was not done.** A PR that says "Closes #N" closes the issue even when half of its
  "Done when" is untouched; #51 was reopened for the workflow/browser part.
- **Heuristics that pick "the biggest" are unstable.** The largest table on a page is the data
  table until the result is empty, when a layout table wins. Table actions remember the column
  names seen at discovery and prefer a table that shares them. Ids are no better: Magento's
  best-seller table id is random per request.
- **An empty result and a login page must not look alike.** A table action with no matching
  table on a 200 page is `unexpected_response`, or `auth_required` when it is a login page —
  never a successful empty list.
- **A secret configured once needs a narrower blast radius than one typed now.** `--header` goes
  to every host the page contacts and says so. A header stored with `auth header set` is easy to
  forget, so it is sent only to its exact host and port, and dropped on a redirect that leaves it.
- **Redirects carry secrets too.** A `Location: /home?token=...` put the token into the HAR's
  response header and `redirectURL` even though request URLs were redacted. Redact every place a
  URL is written, not just the request line.
- **Errors must say why.** A bad API key surfaced as "did not reach the goal"; "No API traffic
  captured" appeared on a page making 20+ XHR calls.

## Process notes

- CodeRabbit is rate-limited often; a green "Review rate limited" check means *not reviewed*.
- Its useful finding so far was a path the fix missed (generated client), not style.
- **Worktrees and editable installs.** `pip install -e` points at the main checkout, so
  `python3 -m pytest` inside a git worktree imports main's source and tests the wrong code.
  Use `PYTHONPATH=src` in a worktree. All five parallel agents hit this independently.
- **Parallel branches on one file mean serial merges.** Five PRs touching `cli.py` and
  `direct_api.py` had to be merged one at a time, with main merged into each next one. Parallel
  writing saved time; integration did not parallelise. Split by file where possible.
- A `git stash` is shared across worktrees; agents used a patch file or `git checkout main -- src`
  to prove a test fails without the fix.
- CodeRabbit's best findings were again about seams and legacy data (a legacy row being repointed
  at another port, IPv6 hosts losing their cookie file), not style.
- A new feature in a new module cannot be seen failing "without the fix" test by test: the test
  file fails at import. Disable one branch of the new code instead to prove a test bites.
- Registry actions come back in name order, not insertion order; do not rely on position.
- Playwright facts that cost time: `route.continue_(headers=...)` re-sends the headers on every
  redirect hop (a stored secret reached another host); `route.fetch` + `fulfill` makes Chromium
  block the page's requests to other loopback hosts; `request.headers` omits `Cookie` (use
  `headers_array()` after the response); page event handlers run in the context of whoever started
  the browser, so in a daemon session a ContextVar must be read at attach time.
- Test stubs that replace a whole collaborator (`DirectAPIExecutor._auth`) break silently when
  that collaborator gains a method: the tier raised, and the router fell through to the browser.
- Do not exercise credential storage against the developer's real keychain; patch `keyring` with
  an in-memory dict and drive the CLI in-process.
- `gh` shares a 5,000/hr API quota across all agents; avoid tight polling.
- zsh does not word-split a variable holding a command; `--include=*.py` needs quoting.

## Open questions

- Mutate and navigate tasks (96 of 182 on shop-admin) are untested.
- HTML table actions (#65) reach the 54 retrieval tasks that had no JSON endpoint, but this is
  not yet measured against the scorer. Known gaps: the review grid truncates review text, an
  order page is one action per order (literal paths), and the best-seller report takes its filter
  in a path segment, so it returns the unfiltered report.
- Multi-page discover waits the full capture window on every page (about 15 s each).
- If discovery itself runs logged out, the stub response is what gets recorded as "expected".
- Stored cookies are one jar per host. Two apps on one host that use the same cookie name and
  path overwrite each other, and `store_cookies` replaces the whole jar.
- HAR export now covers all tiers and `--session`; URL-path secrets (Magento `/key/<hash>/`),
  nested JSON bodies, popups and service-worker requests are not covered.
- Stored headers are Chromium-only in the browser and are not sent by crawl, monitor or extract.
- `--header` is sent by the browser to every host the page contacts, third parties included.
- Colliding operation IDs (`_2` suffixes) fall back to raw HTTP because the executor is not given
  the action name.
