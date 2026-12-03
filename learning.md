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
- `gh` shares a 5,000/hr API quota across all agents; avoid tight polling.
- zsh does not word-split a variable holding a command; `--include=*.py` needs quoting.

## Open questions

- Mutate and navigate tasks (96 of 182 on shop-admin) are untested.
- 54 of 86 retrieval tasks need data that exists only as server-rendered HTML tables (#50).
- If discovery itself runs logged out, the stub response is what gets recorded as "expected".
- Stored cookies are one jar per host. Two apps on one host that use the same cookie name and
  path overwrite each other, and `store_cookies` replaces the whole jar.
- HAR export covers the direct-API tier only; URL-path secrets (Magento `/key/<hash>/`) and nested
  JSON bodies are not redacted.
- `--header` is sent by the browser to every host the page contacts, third parties included.
- Colliding operation IDs (`_2` suffixes) fall back to raw HTTP because the executor is not given
  the action name.
