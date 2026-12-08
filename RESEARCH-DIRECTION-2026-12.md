# Landscape and Direction (December 2026)

Survey date: 7 December 2026. Covers what changed since the March–April surveys
([RESEARCH-DEEP-DIVE.md](RESEARCH-DEEP-DIVE.md), [RESEARCH-COMPETITIVE-2026.md](RESEARCH-COMPETITIVE-2026.md),
[COMPETITIVE-ANALYSIS-FIRECRAWL.md](COMPETITIVE-ANALYSIS-FIRECRAWL.md)) and what it means for site2cli.
The roadmap in RESEARCH-COMPETITIVE-2026.md (v0.8 "Deep Research", v0.9 "Ecosystem") is superseded by
the direction below.

Evidence marks: **[V]** read on the primary source (release notes, vendor page, GitHub API) on the
survey date; **[S]** secondhand (press, aggregator, search summary) and not confirmed.

## Summary

1. In April nobody else did "discover a site's API, then call it without a browser". Now several do,
   and the tier model itself (HTTP first, browser as fallback) is common.
2. Search, scrape, crawl, extract and monitor are owned by companies with nine-figure funding.
   Competing there is pointless.
3. What is still rare: **writes with evidence** on **logged-in, server-rendered back-office sites**,
   run **locally with no LLM at run time**, leaving **artifacts a person can inspect** (OpenAPI,
   HAR, spec history). That is where site2cli has put its last three months and where it should stay.

## What changed since April

### The website-to-API category filled up

| Project | State on 7 Dec 2026 [V] | How it works | Writes |
|---|---|---|---|
| [agent-browser](https://github.com/vercel-labs/agent-browser) (Vercel) | 55.8k stars, Apache-2.0 | v0.42.0 (10 Nov) added experimental "saved flows": record once, then direct HTTP, then the same request from the page, then replay of recorded commands; saves the tier that worked | Not documented in the release notes |
| [api-anything](https://github.com/goodnight000/api-anything) | 4.3k stars, MIT, created 27 Sep | Learns an operation from two example page loads, no LLM; three tiers; self-repair; MCP, CLI, local HTTP server; shared catalog | Off unless allowed, sent once, repeats refused as `duplicate`, `applied` only when a read finds the result |
| [Pomerado](https://github.com/Pomerado/pomerado) (YC F26) | 1.9k stars, MIT core, created 5 Oct | An LLM "mints" a deterministic MCP integration; hosted cloud | Read or write chosen per mint [S] |
| [OpenCLI](https://github.com/jackwener/OpenCLI) | 32.4k stars, Apache-2.0 | 100+ site adapters, reuses the logged-in Chrome through an extension | No confirmation gate documented [S] |
| [reverse-api-engineer](https://github.com/kalil0321/reverse-api-engineer) | 5.3k stars, MIT | HAR to typed client, LLM-written | Not addressed [S] |
| [Unbrowse](https://github.com/unbrowse-ai/unbrowse) | 1.0k stars, Apache-2.0 | Local route learning, shared route index with fees | No write gate documented [S] |

Also [S]: Rindler (YC S26, hosted "site to typed actions behind a remote MCP"); Browserbase
Authenticated Fetch (27 Oct, stored login cookies without a browser session); Integuru,
mitmproxy2swagger and webctl are inactive.

The agent-browser release matters most. It is site2cli's three tiers, shipped inside a tool with
roughly a hundred times the reach. The feature is marked experimental.

### Web-data tooling consolidated around funded vendors

- Firecrawl [V]: 218k stars, AGPL-3.0. Since April: `/monitor`, research and developer indexes,
  a paid data marketplace, MCP v3, and **Firecrawl Local** (open-source local scraper, 18 Nov; local
  crawl 2 Dec). $75M Series B announced 22 Sep.
- Exa [V]: $250M Series C, May 2026. Parallel [S]: $100M Series B, April 2026.
- Kernel (browser infrastructure, YC S25) [S]: $60M Series B reported 1 Dec 2026.

Firecrawl Local removes the "local and free" argument for site2cli's own `scrape` and `crawl`.

### Agentic browsers consolidated into extensions

- OpenAI Atlas is retired [V]. Project Mariner and Edge Copilot Mode were shut down or folded into
  other products in May [S]. Claude in Chrome reached general availability on 26 Aug [V].
- Benchmarks are saturated and self-reported: 97–99% on Online-Mind2Web and WebVoyager on the
  Steel leaderboard [V]. A cost-controlled run of Online-Mind2Web tops out near 42% [S]. Cost and
  time per task now say more than success rate.

### Standards

- WebMCP [V]: Chrome origin trial since 149; about 0.5% of Chrome page loads registered a tool
  (28 Oct); not shipped; no signal from Firefox or Safari. Edge has it behind a flag [S].
  No named production site was found.
- Web Bot Auth [V]: now an IETF working-group draft (29 Oct). Cloudflare pairs it with HTTP 402
  charging (waitlist since 1 Jul). Direct-HTTP callers may meet signed-request requirements later;
  nothing to build yet.

### What people ask for

From Hacker News threads on the Pomerado, Frigade and Context.dev launches [S]:

- Where do my cookies live? (Refusal to run closed-source agents on authenticated sessions.)
- "How can I be sure it does not delete my account or subscribe to another plan?"
- Blind retries of a failed call.
- Bot detection: "layout changes were easy to self-heal, anti-bot was where it got hard".
- Terms-of-service exposure, and "what stops the model vendors doing this natively?"

## Where site2cli stands

Ahead of the projects above, on what could be checked:

- **Form writes on server-rendered sites.** Captured form POSTs replayed on another record, hidden
  fields and CSRF tokens (form field or `<meta>` tag) re-read per run, text-only multipart (a form
  with a file to upload is refused), a write judged by
  the answer it got (login page, error markup and silent redirects are not success). No project in
  the table documents this.
- **Write rules in the router**, which differ by kind of action:
  - A form submission runs only with `run --submit`, is sent once, and is never handed to
    another tier.
  - A workflow saved by `discover --interactive` that may write also runs only with `--submit`.
    It may contain several write steps, and another tier may take over only when no step that
    may write was reached.
  - Steps remembered from an LLM-driven run replay without `--submit`; when they may write, the
    opt-in was `--cache-steps` at the time they were saved.
  - Any other write (a non-GET API action, a GraphQL mutation) has no confirmation. It is not
    retried, and another tier attempts it only when the request provably did not run.

  Only api-anything documents something comparable.
- **Inspectable output.** OpenAPI spec, spec history with breaking-change classification,
  re-discovery diff, HAR export with redaction, per-attempt metrics.
- **A real back-office target.** The WebArena-Verified shop-admin work ([#52](https://github.com/lonexreb/site2cli/issues/52)).

Behind:

- **Read-back verification.** api-anything reports a write `applied` only after reading the result.
  site2cli judges the response and says "the saved values were not read back".
- **Confirmation does not cover every write.** A discovered non-GET API action, a GraphQL
  mutation, and remembered LLM-driven steps saved with `--cache-steps` are sent without `--submit`;
  api-anything keeps all writes off unless allowed.
- **Time to first call.** api-anything installs as a skill plus MCP server in two commands and ships
  a catalog of learned sites. site2cli needs `pip install`, a browser extra and a discover run.
- **Reach.** Every project in the table except Unbrowse has more users.

## Direction

**Position site2cli as the safe way to let an agent operate a logged-in back-office site:**
admin panels, intranets and legacy apps with server-rendered forms and tables, where a wrong write
costs something and the user will not hand cookies to a hosted service.

### Do

1. **Finish the shop-admin benchmark including the 78 change-data tasks** (#52), scored by the
   official evaluator, reporting time and LLM tokens per task next to the pass count. No competitor
   publishes a write-task result on an admin site.
2. **Put every write behind the same confirmation**, not only form submissions and
   workflows saved by `discover --interactive`, and **add read-back verification**: after a confirmed submit, read the record again and
   report `applied` or `not confirmed`. These are the two write-safety gaps against api-anything; the
   read-back fits the existing `--form` read actions.
3. **Write the write-safety contract down as one document**: outcome classes, what is never
   retried, what counts as evidence, what is never stored. Today it is spread across
   `learning.md` and test names.
4. **Cut time to first call**: one install command for Claude Code (skill plus `claude mcp add`),
   and a "discover one page, run one read" path in the README's first screen.
5. **Keep WebMCP discovery current** (#22) as the cheap path when a site declares tools; it is not
   yet a substitute for traffic capture.

### Stop

- **New work on `search`, `scrape`, `crawl`, `extract`, `monitor`, RAG chunking and a `research`
  command.** Keep what exists; fix bugs only.
- **Stealth and CAPTCHA solving** (#15, #17). Anti-bot is the unsolved part for funded companies.
  The honest answer for a local tool is the user's own browser session, which the profile import
  and named sessions already provide. Recommend narrowing both issues to human handoff and
  diagnostics, or closing them.
- **A trained endpoint classifier** (#6) and **a CDP-native engine** (#14): neither moves the
  position above.

### Watch

- agent-browser saved flows leaving experimental status, and whether they gain write handling.
  If they do, consider making site2cli's write path usable from agent-browser rather than competing
  on capture.
- Web Bot Auth reaching sites site2cli users call.
- Model vendors shipping request replay in their own browser extensions.

## Risks

- A 55k-star tool ships the same tier model; "progressive formalization" is no longer a
  differentiator by itself.
- The chosen niche (back-office writes) is smaller than "any website" and harder to demo.
- Evidence for the niche is indirect: launch-thread comments, and the absence of documented write
  handling elsewhere. Absence from a README is not absence from the product.

## Sources

- agent-browser v0.42.0: https://github.com/vercel-labs/agent-browser/releases/tag/v0.42.0
- api-anything README: https://github.com/goodnight000/api-anything
- Firecrawl changelog and pricing: https://www.firecrawl.dev/changelog , https://www.firecrawl.dev/pricing
- Exa Series C: https://exa.ai/blog/announcing-series-c
- Kernel Series B: https://www.semafor.com/article/11/30/2026/ai-browser-startup-kernel-raises-60m
- Browserbase changelog: https://www.browserbase.com/changelog
- Atlas retirement: https://help.openai.com/en/articles/12591856-chatgpt-atlas-release-notes
- Claude in Chrome GA: https://claude.com/blog/claude-in-chrome-generally-available
- WebMCP origin trial and status: https://developer.chrome.com/blog/ai-webmcp-origin-trial ,
  https://groups.google.com/a/chromium.org/g/blink-dev/c/lkdLdy5VPoA/m/i7z0TIoUCQAJ
- Web Bot Auth draft: https://datatracker.ietf.org/doc/draft-ietf-webbotauth-httpsig-protocol/
- Cloudflare Monetization Gateway: https://blog.cloudflare.com/monetization-gateway/
- Benchmarks: https://leaderboard.steel.dev/ , https://hal.cs.princeton.edu/online_mind2web
- Launch threads: https://news.ycombinator.com/item?id=50455811 ,
  https://news.ycombinator.com/item?id=48847834 , https://news.ycombinator.com/item?id=48847562
- Rindler: https://www.ycombinator.com/launches/RHN-rindler-turn-any-website-into-an-api-for-ai-agents
