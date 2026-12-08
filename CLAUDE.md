# site2cli

Turn any website into a CLI/API for AI agents.

## Architecture

Progressive Formalization: 3-tier system that auto-graduates from browser automation (Tier 1) → cached workflows (Tier 2) → direct API calls (Tier 3).

## Project Structure

```
src/site2cli/
├── cli.py              # Typer CLI entry point
├── config.py           # Configuration management
├── models.py           # Pydantic v2 data models
├── registry.py         # SQLite site registry
├── router.py           # Tier router (picks best execution method)
├── outcome.py          # Execution outcomes shared by all tiers (success, rejected, unknown...)
├── har.py              # HAR 1.2 export of the requests a run makes (`run --har`), secrets redacted
├── graphql.py          # GraphQL detection, operation parsing, request body and error classification
├── streams.py          # SSE line parser, WebSocket frame-shape summary, stream bounds
├── serve.py            # `serve <site>`: actions as a local HTTP API (127.0.0.1, bearer token, reads only by default)
├── discovery/
│   ├── capture.py      # CDP-based network traffic capture
│   ├── analyzer.py     # LLM-assisted pattern analysis
│   ├── spec_generator.py  # OpenAPI 3.1 spec (JSON + YAML)
│   ├── client_generator.py # Python client code generation
│   ├── js_client_generator.py # Zero-dep ES-module JS client (.mjs)
│   ├── coverage_report.py  # Dark-theme HTML coverage report with gap detection
│   ├── trace.py        # Portable Trace JSON (save_trace / load_trace) for offline replay
│   ├── table_actions.py # Register a server-rendered HTML table, page or form as a runnable action (`discover --table|--page|--form|--form-submit`)
│   ├── spec_diff.py    # What a re-discovery changed, as plain records
│   └── interactive.py  # `discover --interactive`: pick elements, see which API calls each step causes; offer a captured form POST as a write action
├── browser/
│   ├── retry.py        # Async retry with delay for browser actions
│   ├── wait.py         # Rich wait conditions (network-idle, selector, stable)
│   ├── cookie_banner.py # Cookie consent auto-dismissal (3 strategies)
│   ├── detectors.py    # Auth/SSO/CAPTCHA page detection
│   ├── a11y.py         # Accessibility tree extraction + indexed [@N] notation
│   ├── context.py      # Unified browser context factory (profiles + sessions)
│   └── session.py      # Named browser session persistence and reuse
├── output_filter.py    # Output filtering (grep, limit, keys-only)
├── generators/
│   ├── cli_gen.py      # Dynamic CLI command generation
│   ├── mcp_gen.py      # MCP server generation
│   ├── test_gen.py     # pytest file for a discovered site's client (`generate tests`)
│   └── agent_config.py # Agent config generation (Claude MCP, generic)
├── content/
│   ├── converter.py    # HTML to markdown/text conversion, main content extraction
│   ├── chunker.py      # RAG chunking (fixed / sentence / heading strategies)
│   ├── tables.py       # HTML table parsing and selection (stdlib html.parser)
│   ├── pages.py        # Page action result: title, text, links
│   ├── forms.py        # Form parsing for form actions: read field values; build and judge an opt-in submission
│   ├── captured_forms.py # A form POST captured in `discover --interactive` as a replayable template (fields re-read per run)
│   └── pdf.py          # PDF parsing via pdfplumber (text / markdown / page count)
├── search/
│   └── engine.py       # DuckDuckGo search + chained scrape / extract
├── crawl/
│   ├── crawler.py      # Async BFS site crawler with resume and streaming
│   ├── links.py        # Link extraction and normalization from HTML
│   └── robots.py       # robots.txt parser and URL filtering
├── extract/
│   └── extractor.py    # LLM-powered structured extraction with schema validation
├── monitor/
│   ├── watcher.py      # Change detection with snapshot comparison and webhooks
│   └── differ.py       # Line-level diff engine (stdlib difflib)
├── screenshot/
│   └── capture.py      # Full-page and element screenshots via Playwright
├── auth/
│   ├── manager.py      # Auth flow management (Playwright cookie format)
│   ├── cookies.py      # Cookie CRUD, import/export (Playwright-compatible)
│   ├── profiles.py     # Chrome/Firefox profile detection & import
│   ├── device_flow.py  # OAuth device flow (RFC 8628)
│   └── providers.py    # Pre-configured OAuth providers (GitHub, Google, Microsoft)
├── tiers/
│   ├── browser_explorer.py  # Tier 1: LLM-driven browser
│   ├── cached_workflow.py   # Tier 2: Recorded workflow replay
│   ├── direct_api.py        # Tier 3: Direct API calls
│   ├── pagination.py        # Bounded page walk for `run --all-pages`
│   └── step_cache.py        # Save a successful Tier 1 run as a workflow and replay it
├── daemon/
│   ├── server.py       # Background browser daemon (JSON-RPC over Unix socket)
│   └── client.py       # Daemon client for CLI commands
├── mcp/
│   └── server.py       # Unified MCP server for ALL discovered sites
├── orchestration/
│   ├── data_flow.py    # JSONPath-like data extraction between pipeline steps
│   ├── loader.py       # YAML/JSON pipeline loading
│   └── orchestrator.py # Sequential pipeline executor with error policies
├── health/
│   ├── monitor.py      # API health checking
│   └── self_heal.py    # LLM-powered breakage repair
└── community/
    └── registry.py     # Community spec sharing

experiments/
├── experiment_8_live_validation.py   # Live validation against 5 real APIs
├── experiment_9_api_breadth.py       # Breadth test across 10 diverse APIs
├── experiment_10_unofficial_api_benchmark.py  # Coverage vs known unofficial APIs
├── experiment_11_speed_cost_benchmark.py      # Speed, cost, throughput benchmarks
├── experiment_12_mcp_validation.py   # Deep MCP server validation
├── experiment_13_spec_accuracy.py    # Spec accuracy vs ground truth
├── experiment_14_resilience.py       # Health monitoring & resilience
├── experiment_15_live_browser_validation.py  # Real Playwright browser → CDP capture pipeline
├── experiment_16_reliability_benchmark.py    # Local-fixture reliability benchmark → results/
└── run_all_experiments.py            # Master runner for all experiments
```

## Conventions

- Python >=3.10, type hints everywhere
- Pydantic v2 for all data models
- async/await for I/O-bound operations
- Typer for CLI, Rich for output formatting
- SQLite for local storage (no server deps)
- ruff for linting

## Testing

```bash
pytest                    # 1349 unit/integration tests (no network)
pytest -m live            # 6 live tests (hits jsonplaceholder + httpbin)
pytest -v                 # Verbose output
```

**Total: 1355 tests (1349 offline + 6 live; live tests require network access and are reported separately).**

**Test files:**
- `test_analyzer.py` — Traffic analysis & grouping (23 tests)
- `test_cli.py` — CLI commands via CliRunner (17 tests)
- `test_models.py` — Pydantic model validation (15 tests)
- `test_router.py` — Router execution, fallback, promotion (15 tests)
- `test_cookie_banner.py` — Cookie banner detection & dismissal (12 tests)
- `test_auth.py` — Keyring store/get, auth headers (11 tests)
- `test_integration_pipeline.py` — Full pipeline with mock data (11 tests)
- `test_registry.py` — SQLite registry CRUD; processes opening a fresh registry at once (#133) (11 tests)
- `test_wait_conditions.py` — Rich wait conditions (10 tests)
- `test_detectors.py` — Auth/CAPTCHA page detection (10 tests)
- `test_tier_promotion.py` — Tier fallback & auto-promotion (9 tests)
- `test_config.py` — Config singleton, dirs, YAML save/load (8 tests)
- `test_health.py` — Health check with mock httpx (8 tests)
- `test_generated_code.py` — compile() validation (8 tests)
- `test_retry.py` — Async retry utility (8 tests)
- `test_a11y.py` — Accessibility tree extraction; the LLM text does not gain the interactive list's state (9 tests)
- `test_output_filter.py` — Output filtering (grep, limit, keys-only); `run` applies the filters to the site's answer (`data`), not to the result envelope, and never to a failure (11 tests)
- `test_agent_config.py` — Agent config generation (8 tests)
- `test_spec_generator.py` — OpenAPI spec generation (6 tests)
- `test_community.py` — Export/import roundtrip (6 tests)
- `test_integration_live.py` — Live API tests, marked `@pytest.mark.live` (6 tests)
- `test_client_generator.py` — Python client code gen (4 tests)
- `test_cookies.py` — Cookie CRUD, import/export, migration (23 tests)
- `test_workflow_recorder.py` — Workflow recording, parameterization, CRUD (15 tests)
- `test_mcp_server.py` — Unified MCP server, tool schemas, registry (14 tests)
- `test_profiles.py` — Chrome/Firefox profile detection, import (12 tests)
- `test_daemon.py` — Daemon server lifecycle, JSON-RPC protocol (12 tests)
- `test_session.py` — Named session persistence and reuse (11 tests)
- `test_content_converter.py` — HTML-to-markdown/text conversion, main content extraction (21 tests)
- `test_extract.py` — Schema loading, validation, extraction prompt building (26 tests)
- `test_proxy.py` — ProxyConfig: URL building, Playwright/httpx formats, auth (13 tests)
- `test_data_flow.py` — JSONPath extraction, data flow between pipeline steps (17 tests)
- `test_device_flow.py` — OAuth device code request, polling, token refresh (14 tests)
- `test_orchestrator.py` — Pipeline execution, error policies, step result tracking (12 tests)
- `test_providers.py` — OAuth provider configs (GitHub, Google, Microsoft) (8 tests)
- `test_crawl.py` — Link extraction, BFS crawler, dedup, resume, formats (35 tests)
- `test_crawl_robots.py` — robots.txt parsing, allow/disallow, sitemaps (12 tests)
- `test_monitor.py` — Diff computation, watcher, webhook, registry CRUD (41 tests)
- `test_screenshot.py` — Screenshot model, CLI help, formats (8 tests)
- `test_outcomes.py` — Execution outcomes, safe cross-tier fallback, no duplicate sends (local HTTP server)
- `test_cookie_jar.py` — Stored cookies to scoped HTTPX jars (real HTTPX request preparation)
- `test_session_browser.py` — Named sessions through the daemon with real Chromium (skips if absent)
- `test_reliability_benchmark.py` — Runs experiment 16 once; fails if any scenario regresses
- `test_transport_gate.py` — Transport status, evidence-based promotion, registry migration
- `test_api_first_fixes.py` — Regressions from driving a real admin site API-first (headers, Accept, JSON output, unknown arguments, generated client)
- `test_rediscovery_merge.py` — Re-discovery merges into existing actions and never across ports
- `test_site_key.py` — Sites keyed by host plus non-default port; legacy rows; cookies per host
- `test_discover_diagnostics.py` — Capture statistics and "why nothing was kept" output
- `test_multi_page_discover.py` — Several pages of one site in one discover run (real Chromium, skips if absent)
- `test_extra_headers.py` — `--header` on discover/run/scrape, never saved or printed
- `test_har_export.py` — `run --har` output and redaction
- `test_html_table_actions.py` — HTML table parsing, table actions through the API tier
- `test_har_browser_tiers.py` — HAR recording for workflow, browser and `--session` runs (real Chromium, skips if absent)
- `test_stored_headers.py` — `auth header set|list|remove`: keyring storage, exact host:port scoping, redaction
- `test_table_path_params.py` — Table actions with path parameters; path arguments validated before dispatch
- `test_rediscovery_diff.py` — What changed on a re-discovery (added endpoints, parameters, not seen this run)
- `test_completion.py` — Shell completion of site and action names from the registry
- `test_rate_limit_retry.py` — Bounded retry on HTTP 429: Retry-After parsing, budgets, no retry of writes
- `test_all_pages.py` — `run --all-pages`: page, offset and Link styles; bounds and stop conditions
- `test_usage_stats.py` — Per-attempt metrics and the `stats` command
- `test_spec_history.py` — Spec versions across discoveries, breaking-change classification, retention, `sites history`
- `test_test_gen.py` — `generate tests`: the generated pytest file is run in a subprocess (no request by default, writes never called)
- `test_graphql_operations.py` — One action per GraphQL operation; queries retryable, mutations never
- `test_response_shape.py` — Response shape recorded for large and body-less captures (real Chromium, skips if absent)
- `test_string_path_params.py` — String path parameters inferred from one capture; sibling resources stay separate
- `test_quiet_wait.py` — Capture stops when the network is quiet (real Chromium, skips if absent)
- `test_a11y_real_browser.py` — Accessibility tree and indexed actions against a real page; `ask_nodes` answers from each node's own DOM element (#133); checked/mixed, value and expanded are read from the tree (#133)
- `test_webmcp_discovery.py` — Listing tools a page declares via WebMCP (`discover --webmcp`)
- `test_step_cache.py` — Saving and replaying LLM-driven browser steps; writes and secrets never saved by default
- `test_interactive_discover.py` — `discover --interactive` with scripted commands; confirmation before writes, typed secrets scrubbed; multi-selects listed with their options, `select N A,B` (#127); controls sharing a role and name get a hint (name, stable id, row header) that `find` matches, and a disabled form control is listed, refuses a step and names its likely enabler (#133); the list shows each control's state (`[x]`, `= "value"`, chosen option, expanded) and `= (hidden)` for a password or secret-named box (#133)
- `test_interactive_workflow_replay.py` — A workflow saved by `discover --interactive` runs on another record (#138): a unique `name` before a per-load id, typed values and URL ids saved as arguments with the session's values as defaults, unknown or missing arguments refused, the replay waits for the save the session saw and fails with `requires_review` without it, a workflow that may write runs only with `run --submit` (router, pipelines and CLI) and takes no value from the session (every argument required), a successful write says which save request was answered, a switch is saved as a state and not flipped when already there; a request is credited to the last confirmed click of the document that sent it (late navigations too), an ambiguous one is asked about, a per-session hex key in the expected path is a wildcard; #127 leftovers: a run whose value steps change nothing does not click the save (`submitted: false`), a save sent as JSON by fetch is expected and awaited (4xx or a JSON error flag fails), and `done` waits for a quiet page when the last confirmed click has shown no effect; every matching save of one click must be accepted, an answer whose body never finishes fails, and a skipped save followed by a switch that saves itself is not "nothing sent" (29 tests; real Chromium, skips if absent)
- `test_page_actions.py` — `discover --page`: a table-less page as an action (HTML navigation, login page is not success)
- `test_html_form_actions.py` — `discover --form`: read a form's field values, never submit; secrets redacted
- `test_serve.py` — `serve`: loopback bind, bearer token, Host check, writes refused by default, unknown action/argument, credentials scrubbed (13 tests)
- `test_form_submit_actions.py` — `discover --form-submit` / `run --submit`: a form submitted over HTTP only when confirmed, sent once, never retried or handed to another tier; login page or error after it is not success (12 tests)
- `test_form_submit_evidence.py` — After a submit (#123): a `Domain=localhost` cookie from the page read reaches the POST and no other host:port; a redirect away without a success message is `unexpected_response`; hidden or static error markup is not an error, nor is error text the landed page shows on a plain GET or repeats in a template, beside a success message (#126) (12 tests)
- `test_captured_form_submit.py` — `discover --interactive` (#122): a form POST made by a script-built form is captured and offered as a write action; session and secret values never stored, key re-read per run, ids become arguments after a second record; text-only multipart sent as multipart, file parts refused, but a file input left empty is kept as a marker and sent as the same empty part (#133); named by POST target, replacement asks; a single capture's path id can be given, and then the target record's own values are sent; page-held fields are never arguments; hidden fields read from the submitted form when it is in the HTML; not exported to the spec or clients; a body field that is the page URL's id selects that record's page, an unpassed field takes the fresh page's value, and an empty captured value the page does not offer is left out and reported; fresh values are read only from the form posting to the target, a repeated name as one group (#126) (41 tests; 5 use real Chromium and skip if absent)
- `test_captured_form_submit.py`, `test_interactive_discover.py`, `test_a11y_real_browser.py` also cover #127: multi-selects and listboxes listed with options (`select N a,b`), and a form POST sent by fetch/XHR offered as a write action (JSON error answers are failures); a fetch/XHR pre-check (validate) sent before the real save in one step is skipped, the navigating POST is offered first, and the step line counts form POSTs; captures of one step on several records merge whatever their field sets (three like two), differing fields become required arguments, a field only some captures posted is an optional one, and registration notes a field posted empty that held a value; a single capture run on another record sends that record's own numbered fields (`shipment[items][N]`) in place of the captured ones (`record_fields`), and registers from the page as read before the step when the page is gone after it; a switch drawn as a hidden checkbox is toggled through its label; a field the session edited during the capture is a required argument with no stored value, and a run result lists `captured_values_sent`
- The same three files also cover #133's menu and Save notes: role-less items with a click handler that appear after a step are listed as `clickable` and clicked, `find` reads the page again, and registration says what a confirmed Save changed against the page read before it (line endings only, another value, posted empty) or that no comparison could be made
- The same two files cover #133: a create form (a `new`/`create`/`add` segment in its page path; anything else, a session-identified edit included, still omits) sends its captured-empty fields while an edit form still omits them, and a 5xx after omitted fields names them; on another record a fetch/XHR step reads controls outside any `<form>`, never another form's; a fetch/XHR form POST sent by the page a confirmed click opened is not offered, and an offered one is worded as possibly only loading data; `fill` reads the value back and retypes once when the page's script changed it, also when a saved workflow replays it; a POST sent after pushState is still the click's; a loose name held with different values or owned by a form through `form=` is refused; the 5xx hint offers `name=` only for fields that take an argument
- `test_scrape_cookies.py` — `scrape` sends stored cookies (path-scoped, dropped on a redirect to another host or port); a login page exits 1 with a warning
- `test_meta_tag_token.py` — A CSRF token the page keeps in a `<meta name=...>` tag (#133): a posted field or an `X-CSRF-Token`/`X-XSRF-TOKEN` header of a captured form POST whose value is that tag's content is stored as the meta name and re-read on every run; never stored or in the HAR; a page without exactly one such tag refuses before sending; short or coincidental values are not tokens, nor is a value two meta names hold or one that aligned captures read from different tags (12 tests; 2 use real Chromium and skip if absent)
- `test_sse_parser.py`, `test_stream_run.py`, `test_stream_discovery.py` — Event-stream parsing, bounded stream reads, SSE/WebSocket discovery


## Live Validation (8 Experiments)

Full pre-launch validation suite: `python experiments/run_all_experiments.py`

| # | Experiment | What It Proves |
|---|-----------|----------------|
| 8 | Live Validation | 5 APIs, full pipeline end-to-end |
| 9 | API Breadth | 10 diverse APIs (33 endpoints), 7 categories |
| 10 | Unofficial API Benchmark | 62% coverage of known APIs, 2M x faster than manual |
| 11 | Speed & Cost | 74% cheaper than browser-use, 80% time in HTTP capture |
| 12 | MCP Validation | 20 tools, 14/14 quality checks, schema-spec match |
| 13 | Spec Accuracy | 80% accuracy vs ground truth (5 APIs) |
| 14 | Resilience | 100% health check accuracy, drift detection, bundle integrity |
| 15 | Live Browser Discovery | Real Playwright browser → CDP capture → full pipeline (5 sites) |
| 16 | Reliability Benchmark | Outcome classification, session reuse and no duplicate sends on a local fixture ([results](experiments/results/reliability_report.md)); synthetic challenge only, no protection provider tested |

Experiments 8-14 pass in ~74 seconds. Experiment 15 requires `site2cli[browser]` + Chromium.

## Backward Compatibility (webcli → site2cli)

The project was renamed from `webcli` to `site2cli`. These migration paths exist:
- **Data dir**: `config.py` auto-migrates `~/.webcli/` → `~/.site2cli/` on first run
- **Keyring**: `auth/manager.py` falls back to old `"webcli"` keyring service when credentials aren't found under `"site2cli"`
- **Community bundles**: `community/registry.py` accepts both `.site2cli.json` and `.webcli.json` bundle formats

## Optional Dependencies

Heavy deps are optional to keep base install lightweight:
- `site2cli[browser]` — Playwright, browser-cookie3
- `site2cli[llm]` — Anthropic SDK
- `site2cli[mcp]` — MCP Python SDK
- `site2cli[content]` — markdownify for HTML conversion
- `site2cli[rag]` — pdfplumber for PDF parsing
- `site2cli[search]` — duckduckgo-search for web search
- `site2cli[all]` — Everything (browser, llm, mcp, content, rag, search)
- `site2cli[dev]` — All + pytest, ruff, mypy

## Bug Fixes

- **client_generator.py**: Fixed Python syntax error where required params could follow optional params in generated methods. Required params are now sorted before optional ones.

## Key Docs

- `PLAN.md` — Full architecture plan, research bible, implementation phases
- `RESEARCH-EXPERIMENT.md` — Experiment records, findings, learnings & mistakes
- `RESEARCH-DEEP-DIVE.md` — Market analysis (Perplexity, WebMCP, competitive landscape)
- `RESEARCH-DIRECTION-2026-12.md` — December 2026 landscape (website-to-API competitors, agentic browsers, web-data tooling) and the direction that follows
- `CLAUDE.md` — This file; conventions and project structure
- `learning.md` — Running notes from driving real sites API-first: design rules, process notes, open questions

## Running

```bash
pip install -e ".[dev]"
pytest
site2cli --help
```
