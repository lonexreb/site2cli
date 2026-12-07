"""site2cli — Turn any website into a CLI/API for AI agents."""

from __future__ import annotations

import asyncio
import atexit
import contextvars
import json
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Optional
from urllib.parse import urlparse

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from site2cli import __version__
from site2cli.config import extra_headers, get_config
from site2cli.models import CaptureStats, WebMCPTool, WebSocketInfo

if TYPE_CHECKING:
    from site2cli.discovery.spec_diff import EndpointChange
    from site2cli.models import EndpointInfo, ParameterInfo, SiteAction, SiteEntry
    from site2cli.registry import SiteRegistry

app = typer.Typer(
    name="site2cli",
    help="Turn any website into a CLI/API for AI agents.",
    invoke_without_command=True,
    no_args_is_help=True,
)
console = Console()


@app.callback()
def main_callback(
    mcp: bool = typer.Option(False, "--mcp", help="Run as unified MCP server for all sites"),
) -> None:
    """site2cli — Turn any website into a CLI/API for AI agents."""
    if mcp:
        mcp_serve_all()
        raise typer.Exit()


def _get_registry():
    from site2cli.config import get_config
    from site2cli.registry import SiteRegistry

    config = get_config()
    return SiteRegistry(config.db_path)


def _complete_rows(sql: str, args: tuple[str, ...] = ()) -> list[tuple[str, str]]:
    """Registry rows for shell completion. Runs on every TAB: never raises, never prints."""
    try:
        if not get_config().db_path.exists():
            return []
        registry = _get_registry()
        try:
            return [(row[0], row[1] or "") for row in registry.conn.execute(sql, args)]
        finally:
            registry.close()
    except Exception:  # a broken registry means no suggestions, not a traceback in the prompt
        return []


def _complete_site(incomplete: str) -> list[tuple[str, str]]:
    """Complete a site argument to registry keys (host or host:port)."""
    rows = _complete_rows("SELECT domain, base_url FROM sites ORDER BY domain")
    return [row for row in rows if row[0].startswith(incomplete)]


def _complete_action(ctx: typer.Context, incomplete: str) -> list[tuple[str, str]]:
    """Complete an action argument to the actions of the site already typed as ``domain``."""
    typed = ctx.params.get("domain") or ""
    sites = [key for key, _ in _complete_rows("SELECT domain, base_url FROM sites")]
    # Same reading as SiteRegistry.matching_sites: an exact key, else a bare host
    # that means exactly one stored site.
    keys = [typed] if typed in sites else [k for k in sites if k.split(":")[0] == typed]
    if len(keys) != 1:
        return []
    rows = _complete_rows(
        "SELECT name, description FROM actions WHERE site_domain = ? ORDER BY name", (keys[0],)
    )
    return [row for row in rows if row[0].startswith(incomplete)]


def _daemon_call(method: str, params: dict) -> dict:
    """Call the daemon, which owns named browser sessions.

    A session only outlives a command inside the daemon, so there is no
    in-process fallback: without a daemon the user is told how to start one.
    """
    from site2cli.daemon.client import DaemonClient

    try:
        return _run_async(DaemonClient(get_config().daemon_socket_path).send(method, params))
    except (ConnectionError, OSError):
        console.print(
            "[red]Named sessions live in the site2cli daemon, which is not running.[/red]\n"
            "Start it with: site2cli daemon start"
        )
        raise typer.Exit(1)
    except RuntimeError as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(1)


def _browser_options(headless: bool, profile: str | None, proxy: str | None) -> dict:
    """Browser flags to forward to the daemon; used when it creates the session."""
    options: dict = {}
    if not headless:
        options["headless"] = False
    if profile:
        options["profile"] = profile
    if proxy:
        options["proxy"] = proxy
    return options


_HEADER_HELP = (
    'Extra request header as "Name: value" (repeatable). Sent with every request, '
    "including browser requests to other hosts; never saved. To set one once for a "
    "site, and only that site: site2cli auth header set."
)


def _parse_headers(values: list[str] | None) -> dict[str, str]:
    """Validate --header values. The input may hold a secret, so errors never echo it."""
    headers: dict[str, str] = {}
    for raw in values or []:
        name, sep, value = raw.partition(":")
        name, value = name.strip(), value.strip()
        is_token = re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name)
        if not sep or not is_token or not value.isprintable():
            raise typer.BadParameter(
                'expected "Name: value" (a header name, a colon, then the value)',
                param_hint="--header",
            )
        headers[name] = value
    return headers


def _run_async(coro):
    """Run an async function from sync context."""
    # Only loop acquisition is guarded: an error raised by the coroutine itself
    # must propagate, not trigger a second run of an already-awaited coroutine.
    try:
        loop = asyncio.get_event_loop()
    except RuntimeError:
        return asyncio.run(coro)
    if loop.is_closed():
        return asyncio.run(coro)
    if loop.is_running():
        import concurrent.futures

        with concurrent.futures.ThreadPoolExecutor() as pool:
            # Carry context variables (e.g. --header values) into the worker thread.
            return pool.submit(contextvars.copy_context().run, asyncio.run, coro).result()
    return loop.run_until_complete(coro)


def _record_discovery_tokens(
    registry: SiteRegistry, domain: str, usage: dict[str, int], outcome: str, started: float
) -> None:
    """Store the LLM tokens one discover run spent, as one metrics row (issue #21).

    No row when no tokens were spent: without an LLM there is nothing to count.
    ponytail: a run that raises between the LLM call and its end writes no row,
    and tokens spent inside a daemon session (--session with --action) are not
    seen here. Upgrade: write from a try/finally, and return usage from the daemon.
    """
    if not usage["input_tokens"] + usage["output_tokens"]:
        return
    try:
        from site2cli.registry import DISCOVERY_TIER

        registry.record_metric(
            domain,
            "(discover)",
            DISCOVERY_TIER,
            "",
            outcome,
            int((time.monotonic() - started) * 1000),
            usage["input_tokens"],
            usage["output_tokens"],
        )
    except Exception:
        pass  # bookkeeping, as in Router._record_metric: never fail the discovery it describes


def _print_capture_stats(stats: CaptureStats) -> None:
    """Say what a capture saw and why it kept nothing (issue #49)."""
    unanswered = stats.seen - stats.static - stats.other_domain - stats.non_api - stats.kept
    console.print(
        f"  Saw {stats.seen} requests: {stats.static} static assets, "
        f"{stats.other_domain} on other domains, {stats.non_api} non-API (HTML/other), "
        f"{stats.kept} API-like, {max(unanswered, 0)} without a response",
        soft_wrap=True,
    )
    if stats.final_url:
        console.print(f"  Landed on: {escape(stats.final_url)}", soft_wrap=True)
    labels = {"static": "static", "other_domain": "other domain", "non_api": "non-API"}
    for d in stats.dropped:
        console.print(
            f"    dropped ({labels.get(d.reason, d.reason)}, "
            f"{escape(d.content_type or 'no content type')}): {escape(d.url[:200])}",
            soft_wrap=True,
        )


def _print_rediscovery_diff(domain: str, changes: list[EndpointChange]) -> None:
    """Say what a re-discovery changed about a known site (issue #13)."""
    marks = {"added": "[green]+[/green]", "not_seen": "[dim]?[/dim]"}
    unseen = sum(c.kind == "not_seen" for c in changes)
    changed = len(changes) - unseen
    summary = f"{changed} change{'s' * (changed != 1)}" if changed else "no changes"
    if unseen:
        summary += f", {unseen} known endpoint{'s' * (unseen != 1)} not seen this run"
    console.print(f"  Re-discovered {escape(domain)}: {summary}", soft_wrap=True)
    for c in changes:
        detail = f" ({c.detail})" if c.kind in marks else f": {c.detail}"
        console.print(
            f"    {marks.get(c.kind, '[yellow]~[/yellow]')} {c.method}"
            f" {escape(c.path + detail)}",
            soft_wrap=True,
            highlight=False,
        )


def _record_spec_version(
    registry: SiteRegistry,
    domain: str,
    spec: dict,
    changes: list[EndpointChange],
    old_spec_path: str | None,
) -> None:
    """Keep this discovery's spec in the site's history (issue #10).

    Called before the spec file is overwritten. A version is added when the spec
    differs from the latest one, or when the run saw breaking drift the latest
    version does not already record: the merge keeps the stored types and
    response shape, so such drift never changes the spec itself.
    """
    from site2cli.discovery.spec_diff import is_breaking
    from site2cli.discovery.spec_generator import load_spec

    versions = registry.list_spec_versions(domain)
    if not versions and old_spec_path and Path(old_spec_path).is_file():
        # A site discovered before history existed: its current spec is version 1.
        try:
            baseline = json.dumps(load_spec(Path(old_spec_path)), sort_keys=True)
        except Exception as e:  # unreadable or hand-edited file: start from this run
            console.print(f"  [yellow]Previous spec not kept in history: {escape(str(e))}[/yellow]")
        else:
            registry.add_spec_version(domain, baseline)
            versions = registry.list_spec_versions(domain)
    canonical = json.dumps(spec, sort_keys=True)
    breaking = [f"{c.method} {c.path}: {c.detail}" for c in changes if is_breaking(c)]
    if breaking:
        console.print(
            f"  [bold red]Breaking changes: {len(breaking)}[/bold red]"
            " (callers written against the stored spec may fail; nothing was repaired)",
            soft_wrap=True,
        )
    latest = versions[-1] if versions else None
    if (
        latest
        and latest["spec_json"] == canonical
        and (not breaking or breaking == latest["breaking"])
    ):
        return
    unseen = sum(c.kind == "not_seen" for c in changes)
    added = sum(c.kind == "added" for c in changes)
    version = registry.add_spec_version(
        domain,
        canonical,
        added=added,
        changed=len(changes) - added - unseen,
        not_seen=unseen,
        breaking=breaking,
    )
    console.print(f"  Spec history: version {version} (site2cli sites history {escape(domain)})")


def _merge_endpoints(
    known: list[EndpointInfo], seen: list[EndpointInfo]
) -> list[EndpointInfo]:
    """Fold a new capture's endpoints into those earlier runs found (same site).

    ``known`` endpoints keep their position and description, so their operation
    IDs (and with them the registry action names) do not change. An endpoint is
    the same when method and path pattern (and GraphQL operation) match; its parameters
    become the union.
    A parameter only one run used cannot be mandatory, so it stops being required.
    """
    # ponytail: the first run's example values and response schema win; recording
    # every observed example per parameter needs a list field on ParameterInfo.
    from site2cli.discovery.spec_diff import endpoint_key as key

    def optional(param: ParameterInfo) -> ParameterInfo:
        if param.location == "path":
            return param
        return param.model_copy(update={"required": False})

    fresh = {key(ep): ep for ep in reversed(seen)}
    merged = []
    for old in known:
        new = fresh.pop(key(old), None)
        if new is None:
            merged.append(old)
            continue
        had = {(p.name, p.location) for p in old.parameters}
        now = {(p.name, p.location) for p in new.parameters}
        params = [p if (p.name, p.location) in now else optional(p) for p in old.parameters]
        params += [optional(p) for p in new.parameters if (p.name, p.location) not in had]
        update: dict = {"parameters": params}
        if old.pagination is None and new.pagination is not None:
            # A hint an earlier run recorded is kept; a first one is adopted.
            update["pagination"] = new.pagination
        if new.stream is not None and not (old.stream or {}).get("events"):
            # Same for a stream hint; one recorded before any event was seen is replaced.
            update["stream"] = new.stream
        old_props = (old.request_schema or {}).get("properties")
        new_props = (new.request_schema or {}).get("properties")
        if isinstance(old_props, dict) and isinstance(new_props, dict):
            required = [
                r for r in old.request_schema.get("required", [])
                if r in new.request_schema.get("required", [])
            ]
            update["request_schema"] = {
                **old.request_schema,
                "properties": {**new_props, **old_props},
                "required": required,
            }
        merged.append(old.model_copy(update=update))
    return merged + [ep for ep in seen if fresh.get(key(ep)) is ep]


def _merge_websockets(
    previous: SiteEntry | None, seen: list[WebSocketInfo]
) -> list[WebSocketInfo]:
    """This run's WebSockets plus those an earlier run listed in the site's spec.

    They are not actions, so the spec's ``x-websockets`` is their only store.
    """
    from site2cli.discovery.spec_generator import load_spec

    merged = {ws.url: ws for ws in reversed(seen)}  # the first of each URL this run
    known: list[dict] = []
    if previous and previous.openapi_spec_path:
        try:
            known = load_spec(Path(previous.openapi_spec_path)).get("x-websockets") or []
        except Exception:  # a missing or hand-edited spec: this run's sockets only
            known = []
    for old in known:
        merged.setdefault(
            old["url"],
            WebSocketInfo(
                url=old["url"],
                frames_received=old.get("framesReceived", 0),
                frames_sent=old.get("framesSent", 0),
                message_shapes=old.get("messageShapes") or [],
            ),
        )
    return list(merged.values())


def _merge_webmcp_tools(previous: SiteEntry | None, stats: CaptureStats | None) -> list[WebMCPTool]:
    """This run's WebMCP tools plus those the spec lists for pages not loaded this run.

    A tool list is a snapshot of one page, so a page loaded again replaces its
    own entries (a tool it no longer declares is dropped) and other pages keep
    theirs. Like WebSockets they are not actions; ``x-webmcp-tools`` is their store.
    """
    from site2cli.discovery.spec_generator import load_spec

    seen = list(stats.webmcp_tools) if stats else []
    loaded = set(stats.webmcp_pages) if stats else set()  # a page left unread keeps its tools
    known: list[dict] = []
    if previous and previous.openapi_spec_path:
        try:
            known = load_spec(Path(previous.openapi_spec_path)).get("x-webmcp-tools") or []
        except Exception:  # a missing or hand-edited spec: this run's tools only
            known = []
    return seen + [
        WebMCPTool(
            name=old["name"],
            description=old.get("description") or "",
            input_schema=old.get("inputSchema"),
            annotations=old.get("annotations"),
            page=old.get("page") or "",
            source=old.get("source") or "",
        )
        for old in known
        if old.get("page") not in loaded
    ]


def _superseded_literals(
    known_actions: list[SiteAction], seen: list[EndpointInfo]
) -> list[tuple[EndpointInfo, list[str]]]:
    """New string-parameter patterns with the known literal-path actions each covers (#6).

    An earlier capture that saw one value stored a literal path; nothing is
    removed or folded here, so its name and statistics stay. The caller says so.
    """
    from site2cli.discovery.spec_diff import endpoint_key

    known = {endpoint_key(a.endpoint) for a in known_actions}
    found = []
    for ep in seen:
        named = any(p.location == "path" and p.name != "id" for p in ep.parameters)
        if not named or ep.graphql is not None or endpoint_key(ep) in known:
            continue
        parts = re.split(r"\{[^/{}]+\}", ep.path_pattern)
        covers = re.compile(r"[^/]+".join(re.escape(part) for part in parts))
        names = [
            a.name
            for a in known_actions
            if a.endpoint.graphql is None
            and a.endpoint.method.upper() == ep.method.upper()
            and covers.fullmatch(a.endpoint.path_pattern)
        ]
        if names:
            found.append((ep, names))
    return found


# --- Core Commands ---


@app.command()
def discover(
    urls: list[str] = typer.Argument(
        help="URL or domain to discover APIs for. Several pages of one site may be"
        " given: they are loaded in turn in one browser session and merged."
    ),
    action: Optional[str] = typer.Option(
        None, "--action", "-a", help="Specific action to discover"
    ),
    headless: bool = typer.Option(True, help="Run browser in headless mode"),
    enhance: bool = typer.Option(True, help="Use LLM to enhance discovered endpoints"),
    output: Optional[str] = typer.Option(
        None, "--output", "-o", help="Output spec to file (.json/.yaml)"
    ),
    profile: Optional[str] = typer.Option(None, "--profile", help="Browser profile to use"),
    session: Optional[str] = typer.Option(None, "--session", help="Session name to reuse"),
    proxy: Optional[str] = typer.Option(None, "--proxy", help="Proxy URL for requests"),
    replay: Optional[str] = typer.Option(
        None, "--replay", help="Replay from a saved trace JSON instead of capturing"
    ),
    save_trace_path: Optional[str] = typer.Option(
        None, "--save-trace", help="Save raw captured exchanges to a trace JSON file"
    ),
    report: Optional[str] = typer.Option(
        None, "--report", help="Write HTML coverage report to this path"
    ),
    js_client: Optional[str] = typer.Option(
        None, "--js-client", help="Write JS ES-module client (client.mjs) to this path"
    ),
    spec_format: str = typer.Option(
        "json", "--spec-format", help="Spec output format: json or yaml"
    ),
    header: Optional[list[str]] = typer.Option(None, "--header", "-H", help=_HEADER_HELP),
    table: Optional[str] = typer.Option(
        None,
        "--table",
        help="Register the page's HTML table as an action instead of capturing traffic: "
        "'auto' (a table with named columns first, then the largest), a 1-based index, "
        "or a table id / class",
    ),
    page: bool = typer.Option(
        False,
        "--page",
        help="Register the page itself as an action instead of capturing traffic: a run "
        "requests it as HTML and returns its title, final URL, main text and same-site links. "
        "For a page with no table to read; not with --table",
    ),
    wait: Optional[float] = typer.Option(
        None,
        "--wait",
        min=0,
        help="Stay on each page exactly this many seconds after it loads. By default the wait"
        " ends when the network has been quiet (3 s minimum, 15 s maximum), so a call the"
        " page makes more than about 3 s after its last request is not captured: use this"
        " for pages that load lazily or on a slow timer.",
    ),
    interactive: bool = typer.Option(
        False,
        "--interactive",
        "-i",
        help="Drive the page yourself, no LLM: list its elements, click / fill / select by"
        " number, and see which API calls each step causes. 'done' saves what was discovered"
        " (and offers to save the steps as a workflow), 'quit' saves nothing",
    ),
    commands: Optional[Path] = typer.Option(
        None,
        "--commands",
        exists=True,
        dir_okay=False,
        readable=True,
        help="With --interactive: read the commands (and the answers to its questions) from"
        " this file, one per line, instead of the terminal",
    ),
    form: Optional[str] = typer.Option(
        None,
        "--form",
        help="Register an action that reads the current field values of the page's HTML form "
        "(it never submits): 'auto' (the form with the most visible fields), a 1-based index, "
        "or a form id / class. Password and token fields are listed without their value",
    ),
    form_submit: Optional[str] = typer.Option(
        None,
        "--form-submit",
        help="Register an action that SUBMITS the page's HTML form over HTTP (a write; chosen "
        "like --form). Discovery only reads the page. The action sends nothing unless it is "
        "run with --submit",
    ),
    webmcp: bool = typer.Option(
        False,
        "--webmcp",
        help="Launch Chromium with its experimental WebMCP support on and list the tools "
        "the page declares. The page then sees a WebMCP browser and may behave differently. "
        "Tools are listed, not runnable: each needs its live page to call",
    ),
) -> None:
    """Discover API endpoints for a website by capturing network traffic."""
    # What the page is registered as, without a browser: at most one of these.
    html_flags = [
        flag
        for flag, given in [
            ("--page", page),
            ("--table", table is not None),
            ("--form", form),
            ("--form-submit", form_submit),
        ]
        if given not in (None, False)
    ]
    if len(html_flags) > 1:
        console.print(
            f"[red]{' and '.join(html_flags)} cannot be combined:[/red] one page is registered"
            " as its table's rows, as the page itself, or as its form's fields."
        )
        raise typer.Exit(2)
    if html_flags and (session or action or replay):
        console.print(
            f"[red]{html_flags[0]} fetches the page over HTTP:[/red]"
            " it cannot be combined with --session, --action or --replay."
        )
        raise typer.Exit(2)
    if webmcp and (session or action or replay or html_flags):
        # None of these launch the capture browser this flag configures.
        console.print(
            "[red]--webmcp needs a fresh capture browser:[/red]"
            " it cannot be combined with --session, --action, --replay, --table, --page or --form."
        )
        raise typer.Exit(2)
    if interactive or commands:
        import sys

        refused = [
            why
            for bad, why in [
                (not interactive, "--commands is only read by --interactive."),
                (replay, "--replay reads a saved trace: there is no live page to drive."),
                (table is not None, "--table fetches the page over HTTP: there is no browser."),
                (page, "--page fetches the page over HTTP: there is no browser."),
                (form is not None, "--form fetches the page over HTTP: there is no browser."),
                (form_submit is not None, "--form-submit fetches the page over HTTP."),
                (action, "--action hands the page to the LLM; --interactive hands it to you."),
                (session, "--session captures inside the daemon, which has no terminal."),
                (len(urls) > 1, "it starts from one URL; use 'go URL' inside the session."),
                (
                    not commands and not sys.stdin.isatty(),
                    "stdin is not a terminal, so nobody could answer the prompts:"
                    " give --commands FILE (one command per line).",
                ),
            ]
            if bad
        ]
        for why in refused:
            console.print(f"[red]--interactive cannot be used here:[/red] {why}")
        if refused:
            raise typer.Exit(2)
    headers = _parse_headers(header)
    extra_headers.set(headers)
    from site2cli.config import get_config
    from site2cli.discovery.analyzer import TrafficAnalyzer
    from site2cli.discovery.capture import TrafficCapture
    from site2cli.discovery.client_generator import generate_client_code, save_client
    from site2cli.discovery.coverage_report import save_report
    from site2cli.discovery.js_client_generator import (
        generate_js_client,
        save_js_client,
    )
    from site2cli.discovery.spec_generator import (
        generate_openapi_spec,
        make_unique_operation_ids,
        save_spec,
    )
    from site2cli.discovery.trace import load_trace, save_trace
    from site2cli.models import (
        DiscoveredAPI,
        SiteAction,
        SiteEntry,
        Tier,
    )
    from site2cli.registry import site_key

    # Normalize URLs
    urls = [u if u.startswith("http") else f"https://{u}" for u in urls]
    url, more_urls = urls[0], urls[1:]
    strangers = [u for u in more_urls if site_key(u) != site_key(url)]
    if strangers:
        console.print(
            f"[red]All pages must belong to one site ({site_key(url)}).[/red]"
            f" Not on it: {escape(', '.join(strangers))}",
            soft_wrap=True,
        )
        raise typer.Exit(1)
    if more_urls and action:
        console.print(
            "[red]--action explores from a single start URL.[/red]"
            " Give one URL, or drop --action to load each page as it is."
        )
        raise typer.Exit(1)
    parsed = urlparse(url)
    host = parsed.hostname or url
    base_url = f"{parsed.scheme}://{parsed.netloc}"
    # A non-default port is part of the key: two apps on one host are two sites.
    # A site registered before that (bare host, same base_url) keeps its key.
    registry = _get_registry()
    previous = registry.get_site(site_key(url))
    domain = previous.domain if previous and previous.base_url == base_url else site_key(url)
    taken = registry.get_site(domain)
    if taken and taken.domain == domain and taken.base_url != base_url:
        # Writing would repoint an existing site at another port or scheme.
        console.print(
            f"[red]'{domain}' is already registered for {taken.base_url}.[/red]"
            f" Remove it first with: site2cli sites remove {domain}"
        )
        raise typer.Exit(1)
    file_stem = domain.replace(":", "_")  # ":" is not allowed in Windows file names

    config = get_config()
    config.browser.headless = headless
    if profile:
        config.browser.profile = profile
    if proxy:
        config.proxy.url = proxy

    if html_flags:
        # A server-rendered page makes no API call to capture (#50): fetch it
        # over plain HTTP and register its table, with --page the page itself
        # (#110), or with --form a read of its form's fields (#111; nothing is
        # ever submitted). No browser, spec or client.
        from site2cli.discovery.table_actions import TableDiscoveryError, discover_table_action

        flag = html_flags[0][2:]
        kind = flag.replace("-", "_")
        select = (form_submit if kind == "form_submit" else form if kind == "form" else table) or ""
        try:
            added, data = _run_async(
                discover_table_action(registry, domain, base_url, url, select, kind=kind)
            )
        except TableDiscoveryError as exc:
            console.print(f"[red]{escape(str(exc))}[/red]", soft_wrap=True)
            raise typer.Exit(1)
        if kind == "page":
            found = (
                f"title: {escape(data['title']) or '(none)'}; {len(data['text'])} characters of"
                f" text, {len(data['links'])} same-site links"
            )
        elif kind == "form":
            # Names only: a value shown here would also end up in logs and transcripts.
            names = ", ".join(dict.fromkeys(f["name"] for f in data["fields"]))
            found = f"{len(data['fields'])} fields: {escape(names)}"
        elif kind == "form_submit":
            names = ", ".join(p.name for p in added.endpoint.parameters if p.location == "body")
            found = f"{added.endpoint.method} form; settable fields: {escape(names) or 'none'}"
        else:
            found = f"{len(data['items'])} rows; columns: {escape(', '.join(data['columns']))}"
        console.print(
            f"[bold green]Registered {kind} action for {domain}:[/bold green]"
            f" {added.name} ({found})",
            soft_wrap=True,
        )
        path_args = "".join(
            f" {p.name}={p.example}" for p in added.endpoint.parameters if p.location == "path"
        )
        if kind == "form_submit":
            path_args += " <field>=<value> --submit"
        console.print(f"  run: site2cli run {domain} {added.name}{escape(path_args)}")
        if kind == "form_submit":
            console.print(
                "  Nothing was submitted. Every run with --submit sends the form once; it is"
                " never retried or replayed.",
                soft_wrap=True,
            )
        if data.get("same_page_as"):
            console.print(
                f"  Same page as {escape(', '.join(data['same_page_as']))}: one action per"
                f" kind, so this one is named with a _{kind} suffix.",
                soft_wrap=True,
            )
        if data.get("candidates"):
            console.print(f"  Not chosen (re-run with --{flag} <index, id or class>):")
        for other in data.get("candidates") or []:
            label = " ".join([f"#{other['id']}"] * bool(other["id"]) + other["classes"])
            holds = (
                f"{other['fields']} fields"
                if kind in ("form", "form_submit")
                else f"{other['rows']} rows; columns: {escape(', '.join(other['columns']))}"
            )
            console.print(
                f"    {other['index']}: {escape(label) or '(no id or class)'}, {holds}",
                soft_wrap=True,
            )
        return

    console.print(f"[bold]Discovering APIs for[/bold] {domain}...")
    started = time.monotonic()
    llm_usage = {"input_tokens": 0, "output_tokens": 0}  # --action steps plus the enhance pass

    if session and not replay:
        # Capture inside the daemon's session, then continue from its trace.
        import shutil
        import tempfile

        # The trace holds captured headers and bodies; never leave it behind.
        trace_dir = Path(tempfile.mkdtemp(prefix="site2cli-"))
        atexit.register(shutil.rmtree, trace_dir, ignore_errors=True)
        replay = str(trace_dir / "trace.json")
        with console.status(f"[bold green]Capturing in session '{session}'..."):
            _daemon_call(
                "discover",
                {
                    "url": url,
                    "more_urls": more_urls,
                    "session": session,
                    "action": action,
                    "trace_path": replay,
                    "browser": _browser_options(headless, profile, proxy),
                    "headers": headers,
                    "wait": wait,
                },
            )

    # Step 1: Capture traffic (or replay from a saved trace)
    capture = TrafficCapture(target_domain=host)

    if replay:
        trace = load_trace(Path(replay))
        exchanges = trace.exchanges
        stats = trace.stats
        console.print(f"  Replaying [bold]{len(exchanges)}[/bold] exchanges from {replay}")
    elif interactive:
        import getpass

        from site2cli.discovery.interactive import InteractiveSession, QuitSession
        from site2cli.tiers.step_cache import StepTrace, known_secrets

        if commands:
            lines = iter(commands.read_text().splitlines())

            def read_line(prompt: str) -> str | None:
                return next(lines, None)
        else:
            def read_line(prompt: str) -> str | None:
                try:
                    return input(prompt)
                except EOFError:
                    return None

        guided = InteractiveSession(
            capture,
            url,
            read_line,
            console,
            scripted=bool(commands),
            read_secret=None if commands else getpass.getpass,
            trace=StepTrace(secrets=known_secrets(SiteEntry(domain=domain, base_url=base_url))),
        )
        try:
            # No status spinner: it would fight the prompts.
            exchanges = _run_async(
                capture.capture_page_traffic(url, interaction_callback=guided.run, webmcp=webmcp)
            )
        except QuitSession:
            console.print("Left without saving anything.")
            raise typer.Exit(0)
        except KeyboardInterrupt:
            console.print("\nInterrupted: left without saving anything.")
            raise typer.Exit(130)
        # Every response has been read by now: nothing typed into a password
        # field may reach the trace, spec, clients, report or console.
        guided.scrub_capture()
        exchanges, stats = capture.exchanges, capture.stats
        # A form POST the page sent answers with a page, not an API response, so
        # it is offered here, on its own, as a write action (#122).
        from site2cli.discovery.interactive import offer_form_actions

        form_actions = _run_async(offer_form_actions(guided, registry, domain, base_url))
    else:
        async def do_capture():
            goal = action or "explore the main features"
            if action:
                from site2cli.tiers.browser_explorer import BrowserExplorer

                explorer = BrowserExplorer()
                result = await explorer.explore(url, goal)
                for key in llm_usage:
                    llm_usage[key] += int((result.get("llm_usage") or {}).get(key) or 0)
                return result.get("exchanges", []), result.get("stats")
            else:
                kept = await capture.capture_page_traffic(
                    url, duration_seconds=15, more_urls=more_urls, fixed_wait=wait, webmcp=webmcp
                )
                return kept, capture.stats

        with console.status("[bold green]Launching browser and capturing traffic..."):
            exchanges, stats = _run_async(do_capture())

    if save_trace_path:
        trace_out = Path(save_trace_path)
        save_trace(exchanges, trace_out, site_url=url, target_domain=host, stats=stats)
        console.print(f"  Saved trace to [bold]{trace_out}[/bold]")

    api_exchanges = [
        ex for ex in exchanges if capture._is_api_like(ex.request.url, ex.response.content_type)
    ] if not action else exchanges

    if stats and stats.auth_page:
        console.print(
            f"[yellow]Landed on a {stats.auth_page} page:[/yellow] {escape(stats.final_url)}"
            " (stored cookies may be missing, expired or rejected)",
            soft_wrap=True,
        )

    if stats and stats.no_body:
        console.print(
            f"[yellow]{stats.no_body} kept response(s) had no readable body;[/yellow]"
            " their endpoints may lack a recorded response shape."
        )

    known_site = registry.get_site(domain)
    if known_site and known_site.domain != domain:
        known_site = None  # a bare host can resolve to another port's site (#44)
    websockets = _merge_websockets(known_site, stats.websockets if stats else [])
    if websockets:
        console.print(
            f"  WebSockets: [bold]{len(websockets)}[/bold] seen"
            " [yellow](listed in the spec under x-websockets; not runnable yet)[/yellow]"
        )
    for ws in websockets:
        shapes = "; ".join(
            f"{s.get('direction')} {s.get('type') or s.get('kind')}"
            + (f" {{{', '.join(s['keys'])}}}" if s.get("keys") else "")
            for s in ws.message_shapes
        )
        console.print(
            f"    {escape(ws.url)}: {ws.frames_received} received, {ws.frames_sent} sent"
            + escape(f" ({shapes})" if shapes else ""),
            soft_wrap=True,
            highlight=False,
        )

    webmcp_tools = _merge_webmcp_tools(known_site, stats)
    if webmcp_tools:
        console.print(
            f"  WebMCP tools: [bold]{len(webmcp_tools)}[/bold] declared by the page"
            " [yellow](needs a live page to call, so not runnable; a saved spec"
            " lists them under x-webmcp-tools)[/yellow]"
        )
    for tool in webmcp_tools:
        hints = [k for k, v in (tool.annotations or {}).items() if v is True]
        console.print(
            f"    {escape(tool.name)}: {escape(tool.description[:200])}"
            + escape(f" [{', '.join(hints)}]" if hints else "")
            + f" ({escape(tool.source)}, {escape(tool.page)})",
            soft_wrap=True,
            highlight=False,
        )
    if stats and stats.webmcp_unread:
        console.print(
            f"[yellow]WebMCP tool list could not be read on {stats.webmcp_unread} page"
            " load(s)[/yellow] (no answer in time, or the listing failed);"
            " tools already known for those pages are kept."
        )
    if webmcp and stats and not stats.webmcp_api:
        console.print(
            "[yellow]--webmcp: this Chromium exposes no WebMCP tool-listing API even with"
            " the feature switched on;[/yellow] only <form toolname> attributes could be read."
        )

    if stats and len(stats.pages) > 1:
        for visit in stats.pages:
            note = "" if visit.kept else " [yellow](kept nothing)[/yellow]"
            if visit.auth_page:
                note += f" [yellow]({visit.auth_page} page: {escape(visit.final_url)})[/yellow]"
            if visit.wait_stopped:
                note += f" [dim](waited {visit.waited_seconds:.1f}s, {visit.wait_stopped})[/dim]"
            console.print(
                f"  {escape(visit.url)}: {visit.kept} API-like of {visit.seen} requests{note}",
                soft_wrap=True,
            )
    elif stats and stats.pages and stats.pages[0].wait_stopped == "max":
        console.print(
            f"  [yellow]Waited the maximum {stats.pages[0].waited_seconds:.0f}s: the page was"
            " still making requests. A longer --wait may capture more.[/yellow]"
        )

    if not api_exchanges and interactive and form_actions:
        console.print("No API traffic captured; the write action(s) above were registered.")
        # Said outright: --output, --js-client and --report name files that are not made.
        console.print(
            "No spec, client or report was written: they describe API endpoints, and none"
            " was captured."
        )
        console.print("Steps not saved as a workflow: no endpoint was discovered.")
        return
    if not api_exchanges:
        if stats and stats.seen:
            console.print("[yellow]No API traffic captured.[/yellow]")
            _print_capture_stats(stats)
        else:
            console.print(
                "[yellow]No API traffic captured.[/yellow]"
                " The site may not use XHR/Fetch APIs."
            )
        console.print("Try with --action to specify what to do on the site.")
        if interactive:
            console.print("Steps not saved as a workflow: no endpoint was discovered.")
        _record_discovery_tokens(registry, domain, llm_usage, "failed", started)
        raise typer.Exit(1)

    console.print(f"  Captured [bold]{len(api_exchanges)}[/bold] API requests")

    # Step 2: Analyze traffic
    analyzer = TrafficAnalyzer(api_exchanges)
    endpoints = analyzer.extract_endpoints()
    auth_type = analyzer.detect_auth()

    console.print(f"  Found [bold]{len(endpoints)}[/bold] unique endpoints")

    # Step 3: LLM enhancement
    if enhance and endpoints:
        with console.status("[bold green]Enhancing with LLM analysis..."):
            endpoints = _run_async(analyzer.analyze_with_llm(endpoints))
        for key in llm_usage:
            llm_usage[key] += analyzer.llm_usage[key]

    # Step 3b: merge with what earlier runs on this site already know (#46).
    # Done here rather than in the registry because the spec and both clients
    # are generated from this endpoint list; merging only at storage would
    # leave them describing the latest page alone.
    previous = registry.get_site(domain)
    if previous and previous.domain != domain:
        previous = None  # a bare host can resolve to another port's site (#44)
    known_actions = [a for a in (previous.actions if previous else []) if a.endpoint]
    seen_endpoints = endpoints
    endpoints = _merge_endpoints([a.endpoint for a in known_actions], endpoints)
    for pattern, names in _superseded_literals(known_actions, seen_endpoints):
        console.print(
            f"  {pattern.method} {escape(pattern.path_pattern)} supersedes literal action(s) "
            f"{escape(', '.join(names))}: kept as they are, with their statistics"
        )
    changes: list[EndpointChange] = []
    if known_actions:
        console.print(
            f"  Merged with {len(known_actions)} known endpoints:"
            f" [bold]{len(endpoints)}[/bold] in total"
        )
        from site2cli.discovery.spec_diff import diff_endpoints

        known_endpoints = [a.endpoint for a in known_actions]
        changes = diff_endpoints(known_endpoints, endpoints, seen_endpoints)
        _print_rediscovery_diff(domain, changes)

    # Step 4: Generate OpenAPI spec
    api = DiscoveredAPI(
        site_url=domain,
        base_url=base_url,
        endpoints=endpoints,
        websockets=websockets,
        webmcp_tools=webmcp_tools,
        auth_type=auth_type,
        description=f"Auto-discovered API for {domain}",
    )
    spec = generate_openapi_spec(api)

    # Save spec
    if output:
        spec_path = Path(output)
    else:
        ext = "yaml" if spec_format.lower() in ("yaml", "yml") else "json"
        spec_path = config.specs_dir / f"{file_stem}.{ext}"
    old_spec_path = previous.openapi_spec_path if previous else None
    _record_spec_version(registry, domain, spec, changes, old_spec_path)
    save_spec(spec, spec_path)
    console.print(f"  Saved OpenAPI spec to [bold]{spec_path}[/bold]")

    # Step 5: Generate Python client
    client_code = generate_client_code(spec)
    client_path = config.clients_dir / f"{file_stem.replace('.', '_')}_client.py"
    save_client(client_code, client_path)
    console.print(f"  Generated Python client at [bold]{client_path}[/bold]")

    # Step 5b: Generate JS client (.mjs)
    js_path = (
        Path(js_client)
        if js_client
        else config.clients_dir / f"{file_stem.replace('.', '_')}_client.mjs"
    )
    save_js_client(generate_js_client(spec), js_path)
    console.print(f"  Generated JS client at [bold]{js_path}[/bold]")

    # Step 5c: HTML coverage report
    report_path = (
        Path(report)
        if report
        else config.specs_dir / f"{file_stem}.report.html"
    )
    save_report(api, report_path, api_exchanges)
    console.print(f"  Wrote coverage report to [bold]{report_path}[/bold]")

    # Step 6: Register site
    action_names = make_unique_operation_ids(endpoints)
    # Known actions come first in ``endpoints``, in registry order, so each one
    # keeps its counters, tier, health and transport evidence. A newly seen
    # endpoint was only captured in a browser: an unverified HTTP candidate.
    actions = [
        known_actions[i].model_copy(update={"name": name, "endpoint": ep})
        if i < len(known_actions)
        else SiteAction(name=name, description=ep.description, tier=Tier.API, endpoint=ep)
        for i, (ep, name) in enumerate(zip(endpoints, action_names))
    ]
    site = SiteEntry(
        domain=domain,
        base_url=api.base_url,
        description=api.description,
        actions=actions,
        auth_type=auth_type,
        openapi_spec_path=str(spec_path.resolve()),
        client_module_path=str(client_path.resolve()),
    )
    if previous:
        site.discovered_at = previous.discovered_at
    registry.add_site(site)
    _record_discovery_tokens(registry, domain, llm_usage, "success", started)

    # Summary
    console.print()
    console.print(
        f"[bold green]Discovered {len(endpoints)}"
        f" capabilities for {domain}:[/bold green]"
    )
    for ep, action_name in zip(endpoints, action_names):
        name = ep.description or f"{ep.method} {ep.path_pattern}"
        params = ", ".join(p.name for p in ep.parameters[:5])
        if ep.stream is not None:
            seen = ", ".join(ep.stream.get("events") or []) or "none seen"
            params += f"; event stream, events: {seen}"
        console.print(f"  - {name} ({escape(params)})  [dim]run: {action_name}[/dim]")

    if interactive:
        from site2cli.discovery.interactive import offer_workflow

        offer_workflow(guided, registry, domain)


@app.command()
def run(
    domain: str = typer.Argument(help="Site domain", autocompletion=_complete_site),
    action: str = typer.Argument(help="Action to execute", autocompletion=_complete_action),
    params: Optional[list[str]] = typer.Argument(None, help="key=value parameters"),
    json_output: bool = typer.Option(False, "--json", help="Output raw JSON"),
    no_headless: bool = typer.Option(False, "--no-headless", help="Show browser window"),
    grep: Optional[str] = typer.Option(
        None, "--grep", "-g", help="Filter output keys matching pattern"
    ),
    limit: Optional[int] = typer.Option(None, "--limit", "-l", help="Limit array results"),
    keys_only: bool = typer.Option(False, "--keys-only", help="Show only top-level keys"),
    compact: bool = typer.Option(False, "--compact", help="Single-line JSON"),
    output_format: Optional[str] = typer.Option(
        None, "--format", "-f", help="Output format: json, markdown, text"
    ),
    profile: Optional[str] = typer.Option(None, "--profile", help="Browser profile to use"),
    session: Optional[str] = typer.Option(None, "--session", help="Session name to reuse"),
    proxy: Optional[str] = typer.Option(None, "--proxy", help="Proxy URL for requests"),
    header: Optional[list[str]] = typer.Option(None, "--header", "-H", help=_HEADER_HELP),
    har: Optional[Path] = typer.Option(
        None,
        "--har",
        help="Write the requests of this run as HAR 1.2 (appends to an existing HAR)",
    ),
    har_keep_secrets: bool = typer.Option(
        False, "--har-keep-secrets", help="Do not redact cookies, auth headers and tokens in --har"
    ),
    all_pages: bool = typer.Option(
        False,
        "--all-pages",
        help="Repeat a paginated GET action until the collection ends (direct API only;"
        " bounded by pagination.max_pages / max_items; see \"pagination\" in the result)",
    ),
    cache_steps: bool = typer.Option(
        False,
        "--cache-steps",
        help="Remember the steps of an LLM-driven browser run even when they may submit or"
        " change something (runs that only read are remembered without this); the next run"
        " replays them with no LLM judging the page",
    ),
    submit: bool = typer.Option(
        False,
        "--submit",
        help="Confirm a form-submit action (registered with discover --form-submit): send the"
        " form, once. Without this such an action refuses before any request is made",
    ),
    read_with_browser: bool = typer.Option(
        False,
        "--read-with-browser",
        help="With --submit on a form action captured in discover --interactive: read the"
        " record's current field values in a headless browser (for a form built by script),"
        " without clicking or submitting; the form is still sent once over HTTP. Needs"
        " site2cli[browser]",
    ),
    max_events: Optional[int] = typer.Option(
        None,
        "--max-events",
        min=1,
        help="Event-stream actions: stop after this many events (default: stream.max_events)",
    ),
    max_seconds: Optional[float] = typer.Option(
        None,
        "--max-seconds",
        min=0.1,
        help="Event-stream actions: stop reading after this long (default: stream.max_seconds)",
    ),
) -> None:
    """Execute a discovered action on a site."""
    from site2cli.router import Router

    if all_pages and session:
        raise typer.BadParameter(
            "not supported with --session (pages are fetched over direct HTTP)",
            param_hint="--all-pages",
        )

    if submit and session:
        # ponytail: the daemon's execute has no confirmation to pass on, so a
        # form-submit action always refuses there. Upgrade: carry it in the request.
        raise typer.BadParameter(
            "not supported with --session (a form is submitted over direct HTTP)",
            param_hint="--submit",
        )

    if read_with_browser and not submit:
        raise typer.BadParameter(
            "only valid together with --submit", param_hint="--read-with-browser"
        )

    if session and (max_events is not None or max_seconds is not None):
        raise typer.BadParameter(
            "not supported with --session (the session's daemon uses the configured bounds)",
            param_hint="--max-events / --max-seconds",
        )

    headers = _parse_headers(header)
    extra_headers.set(headers)
    recorder = None
    if har:
        from site2cli.har import HarRecorder

        try:
            # With --session this only checks the path; the daemon does the recording.
            recorder = HarRecorder(har, redact=not har_keep_secrets)
        except (ValueError, OSError) as exc:
            raise typer.BadParameter(str(exc), param_hint="--har") from exc

    config = get_config()
    if no_headless:
        config.browser.headless = False
    if profile:
        config.browser.profile = profile
    if proxy:
        config.proxy.url = proxy
    if max_events is not None:
        config.stream.max_events = max_events
    if max_seconds is not None:
        config.stream.max_seconds = max_seconds

    registry = _get_registry()
    router = Router(registry, har=recorder)

    # Parse key=value params
    param_dict = {}
    if params:
        for p in params:
            if "=" in p:
                k, v = p.split("=", 1)
                param_dict[k] = v

    with console.status(f"[bold green]Executing {action} on {domain}..."):
        if session:
            request = {
                "session": session,
                "domain": domain,
                "action": action,
                "params": param_dict,
                "browser": _browser_options(not no_headless, profile, proxy),
                "headers": headers,
                "cache_steps": cache_steps,
            }
            if har:
                # The run happens in the daemon, which this process cannot
                # observe: it records, saves and reports the count back.
                request["har_path"] = str(har.resolve())
                request["har_keep_secrets"] = har_keep_secrets
            result = _daemon_call("execute", request)
        else:
            try:
                options = {"all_pages": True} if all_pages else {}
                if cache_steps:
                    options["cache_steps"] = True
                if submit:
                    options["confirm_submit"] = True
                if read_with_browser:
                    options["read_with_browser"] = True
                result = _run_async(router.execute(domain, action, param_dict, **options))
            finally:
                if recorder is not None:
                    recorder.save()  # also when a tier raised: requests were sent

    if recorder is not None:
        if session:
            recorded = result.get("har_entries", 0) if isinstance(result, dict) else 0
        else:
            recorded = recorder.recorded
            if isinstance(result, dict):
                result = {**result, "har_path": str(recorder.path), "har_entries": recorded}
        if not recorded:
            Console(stderr=True).print("[yellow]--har: no request was recorded[/yellow]")

    if isinstance(result, dict) and "error" in result and "available_actions" in result:
        console.print(f"[red]{result['error']}[/red]")
        console.print("Available actions:")
        for name in result["available_actions"]:
            console.print(f"  - {name}")
        raise typer.Exit(1)

    from site2cli.outcome import Outcome, outcome_of

    if outcome_of(result) is not Outcome.SUCCESS:
        # Machine-readable on stdout, non-zero exit: the action did not complete.
        print(json.dumps(result, indent=None if compact else 2, default=str))
        raise typer.Exit(1)

    paging = result.get("pagination") if isinstance(result, dict) else None
    if isinstance(paging, dict) and not paging.get("complete"):
        # On stderr too: an output filter may drop the "pagination" field.
        Console(stderr=True).print(
            f"[yellow]--all-pages: list is incomplete ({paging.get('stopped')})[/yellow]"
        )

    stream = result.get("stream") if isinstance(result, dict) else None
    if isinstance(stream, dict) and "events" in result and not stream.get("complete"):
        # On stderr too, as for --all-pages: these are the first events, not all.
        Console(stderr=True).print(
            f"[yellow]event stream: read stopped ({stream.get('stopped')});"
            " more events may follow[/yellow]"
        )

    # Apply output filters
    if grep or limit is not None or keys_only:
        from site2cli.output_filter import filter_result

        result = filter_result(result, grep=grep, limit=limit, keys_only=keys_only)

    # Format-specific output
    if output_format == "markdown":
        text = json.dumps(result, indent=2, default=str)
        console.print(text)
    elif output_format == "text":
        text = json.dumps(result, indent=2, default=str)
        console.print(text)
    else:
        indent = None if compact else 2
        if json_output or compact:
            # Plain print: Rich would wrap long lines and read "[...]" as markup,
            # corrupting JSON that another program is going to parse.
            print(json.dumps(result, indent=indent, default=str))
        else:
            from rich.json import JSON

            console.print(JSON(json.dumps(result, indent=2, default=str)))


# --- Extract & Scrape Commands ---


@app.command()
def extract(
    url: str = typer.Argument(help="URL to extract structured data from"),
    urls: Optional[list[str]] = typer.Option(
        None, "--url", "-u", help="Additional URLs to extract from"
    ),
    prompt: Optional[str] = typer.Option(
        None, "--prompt", "-p", help="What data to extract (natural language)"
    ),
    schema: Optional[str] = typer.Option(
        None, "--schema", "-s",
        help="JSON Schema: inline JSON, .json file path, or Pydantic model (module.Class)",
    ),
    output: Optional[str] = typer.Option(None, "--output", "-o", help="Save result to file"),
    compact: bool = typer.Option(False, "--compact", help="Single-line JSON output"),
    proxy: Optional[str] = typer.Option(None, "--proxy", help="Proxy URL"),
    main_content: bool = typer.Option(
        True, "--main-content/--full-page", help="Extract main content only"
    ),
) -> None:
    """Extract structured data from a web page using LLM + schema validation.

    Like Firecrawl /extract but local, free, and schema-driven.

    Examples:
        site2cli extract https://example.com -p "Extract the page title and description"
        site2cli extract https://example.com -s schema.json
        site2cli extract https://example.com -s schema.json -p "Get all product prices"
    """
    from site2cli.extract.extractor import extract as do_extract
    from site2cli.extract.extractor import extract_batch

    all_urls = [url] + (urls or [])

    async def _extract():
        if len(all_urls) == 1:
            return await do_extract(
                all_urls[0],
                prompt=prompt,
                schema=schema,
                main_content_only=main_content,
                proxy=proxy,
            )
        else:
            results = await extract_batch(
                all_urls, prompt=prompt, schema=schema,
                main_content_only=main_content, proxy=proxy,
            )
            return results

    with console.status("[bold green]Extracting structured data..."):
        result = _run_async(_extract())

    # Handle single vs batch results
    if isinstance(result, list):
        output_data = [r.model_dump(mode="json") for r in result]
        successes = sum(1 for r in result if r.success)
        console.print(
            f"[bold]Extracted from {successes}/{len(result)} URLs[/bold]"
        )
    else:
        output_data = result.model_dump(mode="json")
        if result.success:
            console.print("[bold green]Extraction successful[/bold green]")
            if result.usage:
                tokens = result.usage.get("input_tokens", 0) + result.usage.get("output_tokens", 0)
                console.print(f"  Tokens used: {tokens}")
        else:
            console.print(f"[bold red]Extraction failed:[/bold red] {result.error}")

    # Output
    if output:
        Path(output).write_text(json.dumps(output_data, indent=2, default=str))
        console.print(f"  Saved to [bold]{output}[/bold]")
    else:
        # Show just the data for clean output
        if isinstance(result, list):
            display = [r.data for r in result if r.success]
        else:
            display = result.data if result.success else output_data
        from rich.json import JSON

        console.print(JSON(json.dumps(display, indent=2, default=str)))


@app.command()
def scrape(
    url: str = typer.Argument(help="URL to scrape"),
    output_format: str = typer.Option(
        "markdown", "--format", "-f", help="Output format: markdown, text, html"
    ),
    main_content: bool = typer.Option(
        True, "--main-content/--full-page", help="Extract main content only"
    ),
    output: Optional[str] = typer.Option(None, "--output", "-o", help="Save to file"),
    proxy: Optional[str] = typer.Option(None, "--proxy", help="Proxy URL"),
    profile: Optional[str] = typer.Option(None, "--profile", help="Browser profile for auth"),
    header: Optional[list[str]] = typer.Option(None, "--header", "-H", help=_HEADER_HELP),
) -> None:
    """Scrape a web page and convert to markdown, text, or HTML.

    Examples:
        site2cli scrape https://example.com
        site2cli scrape https://example.com --format text
        site2cli scrape https://example.com --format html --full-page
    """
    from site2cli.auth.manager import AuthManager
    from site2cli.content.converter import fetch_and_convert
    from site2cli.registry import site_key

    headers = _parse_headers(header)
    explicit = {name.lower() for name in headers}
    stored = {  # set once with `auth header set`; --header of the same name wins
        name: value
        for name, value in AuthManager().get_headers(site_key(url)).items()
        if name.lower() not in explicit
    }
    with console.status("[bold green]Fetching and converting..."):
        result = fetch_and_convert(
            url,
            output_format=output_format,
            main_content_only=main_content,
            proxy=proxy,
            headers=headers,
            cookies=AuthManager().get_httpx_cookies(site_key(url)),
            site_headers=stored,
        )

    content = result["content"]
    console.print(f"[dim]Source: {result['url']} ({result['status_code']})[/dim]\n")

    if output:
        Path(output).write_text(content)
        console.print(f"Saved to [bold]{output}[/bold] ({len(content)} chars)")
    else:
        if output_format == "markdown":
            from rich.markdown import Markdown

            console.print(Markdown(content))
        else:
            console.print(content)

    if result.get("login_page"):
        # After the content, on stderr: what was fetched is still shown, but a
        # 200 with a sign-in form is not the page that was asked for.
        Console(stderr=True).print(
            "[yellow]Got a login page instead of the page (auth_required). Store the site's "
            "session cookie with `site2cli cookies set`, or pass one with --header.[/yellow]"
        )
        raise typer.Exit(1)


# --- Search, Chunk & PDF Commands ---


@app.command()
def search(
    query: str = typer.Argument(help="Search query"),
    max_results: int = typer.Option(5, "--limit", "-n", help="Number of results"),
    scrape: bool = typer.Option(False, "--scrape", help="Scrape content from results"),
    extract_data: bool = typer.Option(
        False, "--extract", help="Extract structured data from results"
    ),
    prompt: Optional[str] = typer.Option(
        None, "--prompt", "-p", help="Extraction prompt (with --extract)"
    ),
    schema: Optional[str] = typer.Option(
        None, "--schema", "-s", help="JSON Schema (with --extract)"
    ),
    output_format: Optional[str] = typer.Option(
        "markdown", "--format", "-f", help="Content format: markdown, text"
    ),
    output: Optional[str] = typer.Option(None, "--output", "-o", help="Save to file"),
    proxy: Optional[str] = typer.Option(None, "--proxy", help="Proxy URL"),
    chunk: Optional[str] = typer.Option(
        None, "--chunk", help="Chunk results: fixed, sentence, heading"
    ),
    chunk_size: int = typer.Option(1000, "--chunk-size", help="Chunk size in chars"),
) -> None:
    """Search the web and optionally scrape/extract results.

    Examples:
        site2cli search "Python web scraping 2026"
        site2cli search "pricing plans" --scrape --format markdown
        site2cli search "restaurant reviews" --extract -p "name, rating, price"
        site2cli search "API docs" --scrape --chunk heading -o chunks.jsonl
    """
    from site2cli.search.engine import (
        search_and_extract,
        search_and_scrape,
        search_duckduckgo,
    )

    if extract_data:
        with console.status("[bold green]Searching and extracting..."):
            results = _run_async(search_and_extract(
                query, prompt=prompt, schema=schema,
                max_results=max_results, proxy=proxy,
            ))
        successes = sum(1 for r in results if r.get("success"))
        console.print(
            f"[bold]Extracted from {successes}/{len(results)} results[/bold]"
        )
        from rich.json import JSON

        console.print(JSON(json.dumps(results, indent=2, default=str)))
    elif scrape:
        with console.status("[bold green]Searching and scraping..."):
            results = _run_async(search_and_scrape(
                query, max_results=max_results,
                output_format=output_format or "markdown",
                proxy=proxy,
            ))

        if chunk:
            from site2cli.content.chunker import chunk_text

            all_chunks = []
            for r in results:
                if r.content:
                    chunks = chunk_text(
                        r.content, strategy=chunk,
                        chunk_size=chunk_size,
                        url=r.url, title=r.title,
                    )
                    all_chunks.extend(chunks)
            console.print(
                f"[bold]{len(all_chunks)} chunks from {len(results)} results[/bold]"
            )
            output_data = [c.to_dict() for c in all_chunks]
        else:
            output_data = [r.to_dict() for r in results]
            console.print(f"[bold]{len(results)} results scraped[/bold]")

        if output:
            Path(output).write_text(
                "\n".join(
                    json.dumps(d, default=str) for d in output_data
                )
            )
            console.print(f"Saved to [bold]{output}[/bold]")
        else:
            from rich.json import JSON

            console.print(JSON(json.dumps(output_data, indent=2, default=str)))
    else:
        # Search only — show results
        with console.status("[bold green]Searching..."):
            results = _run_async(search_duckduckgo(
                query, max_results=max_results,
            ))
        table = Table(title=f"Search: {query}")
        table.add_column("#", style="dim", width=3)
        table.add_column("Title", style="bold")
        table.add_column("URL", style="dim")
        for i, r in enumerate(results, 1):
            table.add_row(str(i), r.title[:60], r.url[:60])
        console.print(table)

        if output:
            data = [r.to_dict() for r in results]
            Path(output).write_text(json.dumps(data, indent=2, default=str))
            console.print(f"Saved to [bold]{output}[/bold]")


@app.command()
def chunk(
    input_file: str = typer.Argument(help="Input file (text, markdown, or PDF)"),
    strategy: str = typer.Option(
        "fixed", "--strategy", "-s", help="Chunking: fixed, sentence, heading"
    ),
    chunk_size: int = typer.Option(1000, "--size", help="Target chunk size in chars"),
    overlap: int = typer.Option(200, "--overlap", help="Overlap for fixed strategy"),
    output: Optional[str] = typer.Option(None, "--output", "-o", help="Save JSONL output"),
    url: Optional[str] = typer.Option(None, "--url", help="Source URL for metadata"),
    title: Optional[str] = typer.Option(None, "--title", help="Source title for metadata"),
) -> None:
    """Chunk a file into pieces for RAG pipelines.

    Outputs JSONL with metadata (index, total, url, title, section).

    Examples:
        site2cli chunk document.md --strategy heading -o chunks.jsonl
        site2cli chunk report.pdf --strategy sentence --size 500
        site2cli chunk page.txt --strategy fixed --size 1000 --overlap 200
    """
    from site2cli.content.chunker import chunk_text

    input_path = Path(input_file)
    if not input_path.exists():
        console.print(f"[red]File not found: {input_file}[/red]")
        raise typer.Exit(1)

    # Read content — handle PDF
    if input_path.suffix.lower() == ".pdf":
        from site2cli.content.pdf import pdf_to_markdown

        content = pdf_to_markdown(input_path)
    else:
        content = input_path.read_text()

    chunks = chunk_text(
        content,
        strategy=strategy,
        chunk_size=chunk_size,
        overlap=overlap,
        url=url or "",
        title=title or input_path.stem,
    )

    console.print(
        f"[bold]{len(chunks)} chunks[/bold]"
        f" ({strategy}, {chunk_size} chars)"
    )

    if output:
        with open(output, "w") as f:
            for c in chunks:
                f.write(json.dumps(c.to_dict(), default=str) + "\n")
        console.print(f"Saved to [bold]{output}[/bold]")
    else:
        for c in chunks:
            console.print(
                f"[dim]--- chunk {c.index + 1}/{c.total}"
                f" ({len(c.text)} chars) ---[/dim]"
            )
            console.print(c.text[:200] + ("..." if len(c.text) > 200 else ""))


# --- Crawl, Monitor & Screenshot Commands ---


@app.command()
def crawl(
    url: str = typer.Argument(help="URL to start crawling from"),
    depth: int = typer.Option(3, "--depth", "-d", help="Maximum crawl depth"),
    max_pages: int = typer.Option(100, "--max-pages", "-n", help="Maximum pages to crawl"),
    output_format: Optional[str] = typer.Option(
        "markdown", "--format", "-f", help="Output format: markdown, text, html, jsonl"
    ),
    main_content: bool = typer.Option(
        True, "--main-content/--full-page", help="Extract main content only"
    ),
    output: Optional[str] = typer.Option(None, "--output", "-o", help="Save to file/directory"),
    stream: bool = typer.Option(False, "--stream", help="Stream JSONL as pages are crawled"),
    sitemap: bool = typer.Option(False, "--sitemap", help="Only list discovered URLs"),
    no_robots: bool = typer.Option(False, "--no-robots", help="Ignore robots.txt"),
    resume: Optional[str] = typer.Option(None, "--resume", help="Resume a previous crawl by ID"),
    proxy: Optional[str] = typer.Option(None, "--proxy", help="Proxy URL"),
    profile: Optional[str] = typer.Option(None, "--profile", help="Browser profile"),
    session: Optional[str] = typer.Option(None, "--session", help="Session name"),
    rag: bool = typer.Option(
        False, "--rag", help="Output chunked JSONL for RAG pipelines"
    ),
    chunk_strategy: Optional[str] = typer.Option(
        None, "--chunk", help="Chunking strategy: fixed, sentence, heading"
    ),
    chunk_size: int = typer.Option(1000, "--chunk-size", help="Chunk size in chars"),
) -> None:
    """Crawl an entire website and convert pages to markdown/text/HTML.

    Examples:
        site2cli crawl https://docs.example.com
        site2cli crawl https://example.com -d 2 -n 50 --format jsonl --stream
        site2cli crawl https://example.com --sitemap
        site2cli crawl https://docs.example.com --rag -o chunks.jsonl
    """
    from site2cli.config import get_config
    from site2cli.crawl.crawler import SiteCrawler

    config = get_config()
    if proxy:
        config.proxy.url = proxy

    # Resume support
    visited: set[str] | None = None
    job_id = resume
    if resume:
        registry = _get_registry()
        visited = registry.get_crawled_urls(resume)
        console.print(f"[dim]Resuming crawl {resume} ({len(visited)} pages already crawled)[/dim]")

    crawler = SiteCrawler(
        start_url=url,
        max_depth=depth,
        max_pages=max_pages,
        output_format=output_format or "markdown",
        main_content_only=main_content,
        respect_robots=not no_robots,
        sitemap_only=sitemap,
        delay_ms=config.crawl.delay_ms,
        concurrent=config.crawl.concurrent_requests,
        proxy=config.proxy.get_httpx_proxy(),
        user_agent=config.crawl.user_agent,
        job_id=job_id,
        visited=visited,
    )

    pages: list = []
    registry = _get_registry()
    job = crawler.get_job()
    registry.save_crawl_job(job)

    async def _crawl():
        async for page in crawler.crawl():
            registry.save_crawl_page(job.id, page)
            pages.append(page)

    if stream or sitemap:
        # Stream mode: print as we go
        async def _stream():
            async for page in crawler.crawl():
                registry.save_crawl_page(job.id, page)
                pages.append(page)
                if sitemap:
                    console.print(page.url)
                else:
                    import json as _json
                    line = _json.dumps(
                        {"url": page.url, "title": page.title, "depth": page.depth,
                         "status_code": page.status_code, "content": page.content},
                        default=str,
                    )
                    console.print(line)

        _run_async(_stream())
    else:
        with console.status("[bold green]Crawling...") as status:
            async def _crawl_with_progress():
                async for page in crawler.crawl():
                    registry.save_crawl_page(job.id, page)
                    pages.append(page)
                    status.update(
                        f"[bold green]Crawling... {len(pages)}/{max_pages} pages"
                        f" (depth {page.depth}) — {page.url[:60]}"
                    )

            _run_async(_crawl_with_progress())

    # Update job status
    from site2cli.models import CrawlStatus
    job.status = CrawlStatus.COMPLETED
    job.pages_crawled = len(pages)
    from datetime import datetime
    job.completed_at = datetime.utcnow()
    registry.save_crawl_job(job)

    errors = sum(1 for p in pages if p.error)
    console.print(
        f"\n[bold]Crawled {len(pages)} pages[/bold]"
        f" ({errors} errors) from {crawler.domain}"
        f"\n[dim]Job ID: {job.id}[/dim]"
    )

    # RAG chunking
    if rag or chunk_strategy:
        from site2cli.content.chunker import chunk_text

        strat = chunk_strategy or "heading"
        all_chunks = []
        for p in pages:
            if p.content:
                chunks = chunk_text(
                    p.content, strategy=strat,
                    chunk_size=chunk_size,
                    url=p.url, title=p.title,
                )
                all_chunks.extend(chunks)
        console.print(
            f"[bold]{len(all_chunks)} chunks[/bold]"
            f" ({strat}, {chunk_size} chars)"
        )
        if output:
            with open(output, "w") as f:
                for c in all_chunks:
                    f.write(json.dumps(c.to_dict(), default=str) + "\n")
            console.print(f"Saved to [bold]{output}[/bold]")
        return

    # Save to output
    if output and not sitemap and not stream:
        out_path = Path(output)
        if output_format == "jsonl":
            with open(out_path, "w") as f:
                for p in pages:
                    f.write(json.dumps(
                        {"url": p.url, "title": p.title, "depth": p.depth,
                         "status_code": p.status_code, "content": p.content},
                        default=str,
                    ) + "\n")
        else:
            out_path.mkdir(parents=True, exist_ok=True)
            for p in pages:
                if p.content:
                    from urllib.parse import urlparse
                    slug = urlparse(p.url).path.strip("/").replace("/", "_") or "index"
                    ext = {"markdown": "md", "text": "txt", "html": "html"}.get(
                        output_format or "markdown", "md"
                    )
                    (out_path / f"{slug}.{ext}").write_text(p.content)
        console.print(f"Saved to [bold]{output}[/bold]")


@app.command()
def monitor(
    url: str = typer.Argument("", help="URL to monitor for changes"),
    interval: Optional[int] = typer.Option(
        None, "--interval", "-i", help="Polling interval in seconds"
    ),
    webhook: Optional[str] = typer.Option(
        None, "--webhook", "-w", help="Webhook URL for notifications"
    ),
    output_format: Optional[str] = typer.Option(
        "diff", "--format", "-f", help="Output format: diff, json, markdown"
    ),
    main_content: bool = typer.Option(
        True, "--main-content/--full-page", help="Monitor main content only"
    ),
    output: Optional[str] = typer.Option(None, "--output", "-o", help="Save diff to file"),
    proxy: Optional[str] = typer.Option(None, "--proxy", help="Proxy URL"),
    list_watches: bool = typer.Option(False, "--list", help="List active watches"),
    stop: Optional[str] = typer.Option(None, "--stop", help="Stop a watch by ID"),
    history: Optional[str] = typer.Option(None, "--history", help="Show history for watch ID"),
) -> None:
    """Monitor a URL for content changes with diffing.

    Examples:
        site2cli monitor https://example.com/pricing
        site2cli monitor https://example.com --interval 300
        site2cli monitor https://example.com --webhook https://hooks.slack.com/xxx
        site2cli monitor --list
    """
    import uuid

    from site2cli.config import get_config
    from site2cli.models import MonitorWatch
    from site2cli.monitor.differ import format_diff
    from site2cli.monitor.watcher import ChangeWatcher

    registry = _get_registry()
    config = get_config()
    proxy_url = proxy or config.proxy.get_httpx_proxy()

    if list_watches:
        watches = registry.list_monitor_watches(active_only=False)
        if not watches:
            console.print("[yellow]No watches configured.[/yellow]")
            return
        table = Table(title="Monitor Watches")
        table.add_column("ID", style="dim", max_width=8)
        table.add_column("URL", style="bold")
        table.add_column("Checks")
        table.add_column("Changes")
        table.add_column("Active")
        table.add_column("Last Checked")
        for w in watches:
            table.add_row(
                w.id[:8],
                w.url[:60],
                str(w.check_count),
                str(w.change_count),
                "Yes" if w.active else "No",
                w.last_checked.strftime("%Y-%m-%d %H:%M") if w.last_checked else "-",
            )
        console.print(table)
        return

    if stop:
        # Find watch by prefix
        watches = registry.list_monitor_watches(active_only=False)
        match = [w for w in watches if w.id.startswith(stop)]
        if not match:
            console.print(f"[red]Watch {stop} not found.[/red]")
            raise typer.Exit(1)
        w = match[0]
        w.active = False
        registry.save_monitor_watch(w)
        console.print(f"[green]Stopped watch {w.id[:8]} for {w.url}[/green]")
        return

    if history:
        snapshots = registry.get_snapshot_history(history, limit=20)
        if not snapshots:
            # Try prefix match
            watches = registry.list_monitor_watches(active_only=False)
            match = [w for w in watches if w.id.startswith(history)]
            if match:
                snapshots = registry.get_snapshot_history(match[0].id, limit=20)
        if not snapshots:
            console.print(f"[red]No history found for {history}.[/red]")
            return
        table = Table(title="Snapshot History")
        table.add_column("Time")
        table.add_column("Status")
        table.add_column("Hash", style="dim", max_width=12)
        for s in snapshots:
            table.add_row(
                s.captured_at.strftime("%Y-%m-%d %H:%M:%S"),
                str(s.status_code),
                s.content_hash[:12],
            )
        console.print(table)
        return

    if not url:
        console.print("[red]URL is required (or use --list, --stop, --history).[/red]")
        raise typer.Exit(1)

    # Create or find existing watch
    watches = registry.list_monitor_watches(active_only=False)
    existing = [w for w in watches if w.url == url]
    if existing:
        watch = existing[0]
        watch.active = True
        if webhook:
            watch.webhook_url = webhook
    else:
        watch = MonitorWatch(
            id=str(uuid.uuid4()),
            url=url,
            interval_seconds=interval or 0,
            webhook_url=webhook,
            output_format=output_format or "diff",
            main_content_only=main_content,
        )
    registry.save_monitor_watch(watch)

    watcher = ChangeWatcher(registry)

    if interval:
        # Polling mode
        import asyncio

        console.print(
            f"[bold]Monitoring {url} every {interval}s[/bold]"
            f" (Ctrl+C to stop)"
        )

        async def _poll():
            while True:
                try:
                    diff = await watcher.check(watch, proxy=proxy_url)
                    if diff.changed:
                        console.print(
                            f"\n[bold yellow]Change detected![/bold yellow]"
                            f" +{diff.added_lines} -{diff.removed_lines}"
                        )
                        console.print(format_diff(diff, output_format or "diff"))
                    else:
                        console.print(f"[dim]{watch.check_count} checks, no change[/dim]")
                except Exception as e:
                    console.print(f"[red]Error: {e}[/red]")
                await asyncio.sleep(interval)

        try:
            _run_async(_poll())
        except KeyboardInterrupt:
            console.print("\n[dim]Stopped monitoring.[/dim]")
    else:
        # One-shot mode
        with console.status("[bold green]Checking for changes..."):
            diff = _run_async(watcher.check(watch, proxy=proxy_url))

        if diff.changed:
            console.print(
                f"[bold yellow]Change detected![/bold yellow]"
                f" +{diff.added_lines} -{diff.removed_lines}"
            )
            diff_text = format_diff(diff, output_format or "diff")
            console.print(diff_text)
            if output:
                Path(output).write_text(diff_text)
                console.print(f"Saved to [bold]{output}[/bold]")
        else:
            is_baseline = watch.check_count <= 1
            if is_baseline:
                console.print(
                    f"[green]Baseline snapshot saved for {url}[/green]"
                    f"\n[dim]Watch ID: {watch.id[:8]}[/dim]"
                    f"\nRun again to check for changes."
                )
            else:
                console.print(f"[green]No changes detected for {url}[/green]")


@app.command()
def screenshot(
    url: str = typer.Argument(help="URL to capture"),
    output: Optional[str] = typer.Option(None, "--output", "-o", help="Output file path"),
    selector: Optional[str] = typer.Option(
        None, "--selector", "-s", help="CSS selector for element"
    ),
    full_page: bool = typer.Option(True, "--full-page/--viewport", help="Full page or viewport"),
    fmt: str = typer.Option("png", "--format", "-f", help="Image format: png, jpeg"),
    quality: Optional[int] = typer.Option(None, "--quality", "-q", help="JPEG quality (1-100)"),
    width: int = typer.Option(1920, "--width", help="Viewport width"),
    height: int = typer.Option(1080, "--height", help="Viewport height"),
    wait: Optional[str] = typer.Option(None, "--wait", help="Wait condition before capture"),
    proxy: Optional[str] = typer.Option(None, "--proxy", help="Proxy URL"),
    profile: Optional[str] = typer.Option(None, "--profile", help="Browser profile"),
    session: Optional[str] = typer.Option(None, "--session", help="Session name"),
) -> None:
    """Capture a screenshot of a web page.

    Examples:
        site2cli screenshot https://example.com
        site2cli screenshot https://example.com -o page.png
        site2cli screenshot https://example.com --selector ".main-content"
        site2cli screenshot https://example.com --viewport --format jpeg --quality 80
    """
    from site2cli.config import get_config
    from site2cli.screenshot.capture import take_screenshot

    config = get_config()
    proxy_dict = None
    if proxy:
        config.proxy.url = proxy
        proxy_dict = config.proxy.get_playwright_proxy()
    elif config.proxy.get_proxy_url():
        proxy_dict = config.proxy.get_playwright_proxy()

    with console.status("[bold green]Capturing screenshot..."):
        result = _run_async(take_screenshot(
            url=url,
            output=output,
            selector=selector,
            full_page=full_page,
            fmt=fmt,
            quality=quality,
            width=width,
            height=height,
            wait=wait,
            proxy=proxy_dict,
            profile=profile,
            session=session,
        ))

    console.print(f"[green]Screenshot saved to[/green] [bold]{result.path}[/bold]")
    console.print(f"[dim]{result.width}x{result.height}, {result.format}[/dim]")


@app.command()
def serve(
    site: str = typer.Argument(help="Site to serve", autocompletion=_complete_site),
    port: int = typer.Option(8765, "--port", "-p", help="Port on 127.0.0.1 (0 picks a free one)"),
    allow_writes: bool = typer.Option(
        False, "--allow-writes", help="Also serve actions that may change data"
    ),
) -> None:
    """Serve a site's discovered actions as a local HTTP API (127.0.0.1 only)."""
    from site2cli.serve import ActionServer, is_write

    registry = _get_registry()
    entry = registry.get_site(site)
    if entry is None:
        console.print(f"[red]'{site}' is not a discovered site.[/red] See `site2cli sites list`.")
        raise typer.Exit(1)
    try:
        server = ActionServer(registry, entry.domain, port=port, allow_writes=allow_writes)
    except OSError as exc:
        console.print(f"[red]Cannot listen on 127.0.0.1:{port}:[/red] {exc}")
        raise typer.Exit(1)
    base = f"http://127.0.0.1:{server.server_address[1]}"
    writes = sum(is_write(a) for a in entry.actions)
    served = len(entry.actions) if allow_writes else len(entry.actions) - writes
    console.print(f"[green]Serving {served} action(s) of {entry.domain} at[/green] {base}")
    if writes and not allow_writes:
        console.print(f"[dim]{writes} write action(s) refused; pass --allow-writes to serve[/dim]")
    # The token is shown once, here, and kept only in memory.
    console.print(f"Token: {server.token}", markup=False, highlight=False, soft_wrap=True)
    console.print(
        f'[dim]curl -H "Authorization: Bearer $TOKEN" {base}/        # list actions\n'
        f'curl -H "Authorization: Bearer $TOKEN" "{base}/actions/<name>?arg=value"[/dim]'
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


@app.command()
def stats(
    site: Optional[str] = typer.Argument(
        None,
        help="Site key (host or host:port); all sites when omitted",
        autocompletion=_complete_site,
    ),
    json_output: bool = typer.Option(False, "--json", help="Output as JSON"),
) -> None:
    """Show usage metrics recorded by `run`: attempts, tiers, outcomes, latency, LLM tokens.

    LLM tokens spent by `discover` (the enhance pass and --action exploration)
    are listed apart and are not attempts.

    One attempt is one tier trying one action, so a run that falls back from the
    API tier to the browser counts as two. Calls rejected for invalid arguments
    are not attempts. "Successes without an LLM" counts successful attempts that
    used zero LLM tokens; it is a count, not a cost estimate. Only site keys,
    action names, tiers, outcomes, timings and token counts are stored.
    """
    registry = _get_registry()
    key = site
    if site is not None:
        candidates = registry.matching_sites(site)
        if len(candidates) > 1:
            console.print(
                f"[red]'{escape(site)}' matches several sites: {', '.join(candidates)}[/red]"
            )
            raise typer.Exit(1)
        # No match: keep the name as typed, so a removed or never-registered
        # site that still has recorded attempts can be read.
        key = candidates[0] if candidates else site
    summary = registry.metrics_summary(key)
    recorded = summary["attempts"] + summary["discovery_llm_runs"]
    if site is not None and not candidates and not recorded:
        console.print(f"[red]Site {escape(site)} not found.[/red]")
        raise typer.Exit(1)

    if json_output:
        print(json.dumps(summary, indent=2))  # plain print: Rich wraps and eats brackets
        return
    if not recorded:
        console.print(
            "[yellow]No runs recorded yet.[/yellow] Metrics are written by `site2cli run`"
            " and by a `site2cli discover` that used an LLM."
        )
        return

    console.print(f"[bold]{escape(key) if key else 'All sites'}[/bold]")
    console.print(f"  Attempts: {summary['attempts']}")
    console.print(
        f"  Successes without an LLM: {summary['successes_without_llm']}"
        f" of {summary['successes']} successful attempts"
    )
    console.print(
        f"  LLM tokens in runs: {summary['llm_input_tokens']} in,"
        f" {summary['llm_output_tokens']} out"
    )
    console.print(
        f"  LLM tokens in discovery: {summary['discovery_llm_input_tokens']} in,"
        f" {summary['discovery_llm_output_tokens']} out"
        f" (discover runs that used an LLM: {summary['discovery_llm_runs']})"
    )
    if not summary["attempts"]:
        return
    tiers = Table(title="By tier")
    tiers.add_column("Tier", style="bold")
    tiers.add_column("Attempts")
    tiers.add_column("Median latency (ms)")
    for tier, count in sorted(summary["by_tier"].items()):
        tiers.add_row(tier, str(count), f"{summary['median_latency_ms'][tier]:g}")
    console.print(tiers)
    outcomes = Table(title="By outcome")
    outcomes.add_column("Outcome", style="bold")
    outcomes.add_column("Attempts")
    for outcome, count in sorted(summary["by_outcome"].items()):
        outcomes.add_row(outcome, str(count))
    console.print(outcomes)


# --- Site Management Commands ---

sites_app = typer.Typer(help="Manage discovered sites")
app.add_typer(sites_app, name="sites")


@sites_app.command("list")
def sites_list() -> None:
    """List all discovered sites."""
    registry = _get_registry()
    sites = registry.list_sites()

    if not sites:
        console.print(
            "[yellow]No sites discovered yet.[/yellow]"
            " Run `site2cli discover <url>` to get started."
        )
        return

    table = Table(title="Discovered Sites")
    table.add_column("Domain", style="bold")
    table.add_column("Actions")
    table.add_column("Health")
    table.add_column("Auth")
    table.add_column("Last Updated")

    for site in sites:
        table.add_row(
            site.domain,
            str(len(site.actions)),
            site.health.value,
            site.auth_type.value,
            site.updated_at.strftime("%Y-%m-%d %H:%M"),
        )

    console.print(table)


@sites_app.command("show")
def sites_show(
    domain: str = typer.Argument(help="Site domain to show", autocompletion=_complete_site),
) -> None:
    """Show details for a discovered site."""
    registry = _get_registry()
    site = registry.get_site(domain)

    if not site:
        console.print(f"[red]Site {domain} not found.[/red]")
        raise typer.Exit(1)

    console.print(f"[bold]{site.domain}[/bold]")
    console.print(f"  Base URL: {site.base_url}")
    console.print(f"  Auth: {site.auth_type.value}")
    console.print(f"  Health: {site.health.value}")
    console.print(f"  Discovered: {site.discovered_at.strftime('%Y-%m-%d %H:%M')}")
    console.print()

    if site.actions:
        table = Table(title="Actions")
        table.add_column("Name", style="bold")
        table.add_column("Tier")
        table.add_column("Transport")
        table.add_column("Health")
        table.add_column("Success/Fail")
        table.add_column("Description")

        for action in site.actions:
            table.add_row(
                action.name,
                action.tier.value,
                action.transport.value,
                action.health.value,
                f"{action.success_count}/{action.failure_count}",
                action.description[:50] if action.description else "",
            )
        console.print(table)


@sites_app.command("transport")
def sites_transport(
    domain: str = typer.Argument(help="Site domain", autocompletion=_complete_site),
    action: str = typer.Argument(help="Action name", autocompletion=_complete_action),
    status: str = typer.Argument(
        help="browser_required (never use direct HTTP) or http_candidate (allow it again)"
    ),
) -> None:
    """Set how an action may be executed.

    http_verified is not accepted: only a real successful direct call sets it.
    """
    from site2cli.models import Transport

    allowed = {Transport.BROWSER_REQUIRED.value, Transport.HTTP_CANDIDATE.value}
    if status not in allowed:
        console.print(f"[red]Status must be one of: {', '.join(sorted(allowed))}[/red]")
        raise typer.Exit(1)
    if not _get_registry().update_action_transport(domain, action, Transport(status)):
        console.print(f"[red]No action '{action}' on {domain}.[/red]")
        raise typer.Exit(1)
    console.print(f"[green]{domain}/{action} is now {status}[/green]")


@sites_app.command("history")
def sites_history(
    domain: str = typer.Argument(help="Site domain", autocompletion=_complete_site),
    show: Optional[int] = typer.Option(None, "--show", help="Print this version's spec as JSON"),
    json_output: bool = typer.Option(False, "--json", help="List versions as JSON"),
) -> None:
    """List the spec versions kept across discoveries of a site."""
    registry = _get_registry()
    site = registry.get_site(domain)
    if not site:
        console.print(f"[red]Site {domain} not found.[/red]")
        raise typer.Exit(1)
    versions = registry.list_spec_versions(site.domain)
    if show is not None:
        match = [v for v in versions if v["version"] == show]
        if not match:
            console.print(f"[red]{site.domain} has no spec version {show}.[/red]")
            raise typer.Exit(1)
        print(json.dumps(json.loads(match[0]["spec_json"]), indent=2))
        return
    if json_output:
        listing = [
            {
                **{k: v for k, v in entry.items() if k not in ("spec_json", "breaking")},
                "breaking": bool(entry["breaking"]),
                "breaking_changes": entry["breaking"],
            }
            for entry in versions
        ]
        print(json.dumps(listing, indent=2))
        return
    if not versions:
        console.print(
            f"[yellow]No spec history for {site.domain}.[/yellow]"
            " It is recorded from the next `site2cli discover`."
        )
        return
    table = Table(title=f"Spec history for {site.domain}")
    for column in ("Version", "Date (UTC)", "Added", "Changed", "Not seen", "Breaking"):
        table.add_column(column)
    for entry in versions:
        table.add_row(
            str(entry["version"]),
            entry["created_at"][:16].replace("T", " "),
            str(entry["added"]),
            str(entry["changed"]),
            str(entry["not_seen"]),
            "[red]yes[/red]" if entry["breaking"] else "no",
        )
    console.print(table)
    # Numbers start at 1 and are never reused, so any shortfall is pruned history.
    pruned = versions[-1]["version"] - len(versions)
    if pruned > 0:
        from site2cli.config import get_config

        console.print(
            f"  {pruned} older version{'s' if pruned != 1 else ''} pruned. Retention limit:"
            f" {max(1, get_config().spec_history.max_versions)} (plus the most recent"
            " breaking one), applied on the next write.",
            soft_wrap=True,
            highlight=False,
        )
    for entry in versions:
        for line in entry["breaking"]:
            console.print(
                f"  v{entry['version']} [red]![/red] {escape(line)}",
                soft_wrap=True,
                highlight=False,
            )


@sites_app.command("remove")
def sites_remove(
    domain: str = typer.Argument(help="Site domain to remove", autocompletion=_complete_site),
) -> None:
    """Remove a site from the registry."""
    registry = _get_registry()
    if registry.remove_site(domain):
        console.print(f"[green]Removed {domain}[/green]")
    else:
        console.print(f"[red]Site {domain} not found[/red]")


# --- Auth Commands ---

auth_app = typer.Typer(help="Manage authentication")
app.add_typer(auth_app, name="auth")


@auth_app.command("login")
def auth_login(
    domain: str = typer.Argument(help="Site domain", autocompletion=_complete_site),
    method: str = typer.Option("cookie", help="Auth method: cookie, api-key, token"),
) -> None:
    """Set up authentication for a site."""
    from site2cli.auth.manager import AuthManager

    auth = AuthManager()

    if method == "cookie":
        console.print(f"Extracting cookies from browser for {domain}...")
        cookies = auth.extract_browser_cookies(domain)
        if cookies:
            console.print(f"[green]Extracted {len(cookies)} cookies[/green]")
        else:
            console.print(
                "[yellow]Could not extract cookies.[/yellow]"
                " Make sure you're logged in via your browser."
            )
    elif method == "api-key":
        key = typer.prompt("API Key", hide_input=True)
        auth.store_api_key(domain, key)
        console.print("[green]API key stored[/green]")
    elif method == "token":
        token = typer.prompt("Bearer Token", hide_input=True)
        auth.store_token(domain, token)
        console.print("[green]Token stored[/green]")


@auth_app.command("logout")
def auth_logout(
    domain: str = typer.Argument(help="Site domain", autocompletion=_complete_site),
) -> None:
    """Clear stored authentication for a site."""
    from site2cli.auth.manager import AuthManager

    auth = AuthManager()
    auth.clear_auth(domain)
    auth.clear_headers(_header_site(domain))
    console.print(f"[green]Cleared auth for {domain}[/green]")


auth_header_app = typer.Typer(help="Request headers sent to one site on every command")
auth_app.add_typer(auth_header_app, name="header")


def _header_site(site: str) -> str:
    """Key that stored headers use: where the site's requests go (host or host:port)."""
    from site2cli.registry import site_key

    if "://" in site:
        return site_key(site)
    entry = _get_registry().get_site(site)
    return site_key(entry.base_url) if entry else site.lower()


@auth_header_app.command("set")
def auth_header_set(
    site: str = typer.Argument(
        help="Site key (host or host:port) or URL", autocompletion=_complete_site
    ),
    header: Optional[str] = typer.Argument(
        None, help='Header as "Name: value"; prompted for (hidden) when omitted'
    ),
) -> None:
    """Store a request header for a site, in the system keyring.

    It is then sent with every discover, run, scrape and MCP request to that
    site, and only to that host and port. --header of the same name wins.
    """
    from site2cli.auth.manager import AuthManager

    if header is None:
        header = typer.prompt("Header (Name: value)", hide_input=True)
    try:
        ((name, value),) = _parse_headers([header]).items()
    except typer.BadParameter as exc:
        raise typer.BadParameter(exc.message, param_hint="HEADER") from None
    key = _header_site(site)
    AuthManager().store_header(key, name, value)
    console.print(f"[green]Stored header {escape(name)} for {escape(key)}[/green]")


@auth_header_app.command("list")
def auth_header_list(
    site: str = typer.Argument(
        help="Site key (host or host:port) or URL", autocompletion=_complete_site
    ),
) -> None:
    """List the names of the headers stored for a site. Values are never shown."""
    from site2cli.auth.manager import AuthManager

    key = _header_site(site)
    names = AuthManager().header_names(key)
    if not names:
        console.print(f"No headers stored for {escape(key)}")
        return
    for name in names:
        print(name)


@auth_header_app.command("remove")
def auth_header_remove(
    site: str = typer.Argument(
        help="Site key (host or host:port) or URL", autocompletion=_complete_site
    ),
    name: str = typer.Argument(help="Header name"),
) -> None:
    """Remove a stored header from a site."""
    from site2cli.auth.manager import AuthManager

    key = _header_site(site)
    if not AuthManager().remove_header(key, name):
        console.print(f"[red]No header {escape(name)} stored for {escape(key)}[/red]")
        raise typer.Exit(1)
    console.print(f"[green]Removed header {escape(name)} from {escape(key)}[/green]")


# --- Profile Commands ---


@auth_app.command("profile-import")
def auth_profile_import(
    browser_type: str = typer.Option(
        "chrome", "--browser", "-b", help="Browser: chrome or firefox"
    ),
    name: Optional[str] = typer.Option(None, "--name", "-n", help="Profile name"),
) -> None:
    """Import a browser profile for authenticated sessions."""
    from site2cli.auth.profiles import ProfileManager

    pm = ProfileManager()
    if browser_type == "chrome":
        profiles = pm.detect_chrome_profiles()
    elif browser_type == "firefox":
        profiles = pm.detect_firefox_profiles()
    else:
        console.print(f"[red]Unknown browser: {browser_type}[/red]")
        raise typer.Exit(1)

    if not profiles:
        console.print(f"[yellow]No {browser_type} profiles found.[/yellow]")
        raise typer.Exit(1)

    # Show available profiles and let user pick
    if len(profiles) == 1:
        source = profiles[0]
    else:
        console.print(f"[bold]Available {browser_type} profiles:[/bold]")
        for i, p in enumerate(profiles):
            console.print(f"  [{i}] {p.name}")
        idx = typer.prompt("Select profile number", type=int, default=0)
        source = profiles[idx]

    profile_name = name or f"{browser_type}-{source.name.lower().replace(' ', '-')}"
    with console.status(f"[bold green]Importing profile {source.name}..."):
        dest = pm.copy_profile(source, profile_name)
    console.print(f"[green]Profile imported as '{profile_name}'[/green] → {dest}")
    console.print(f"\nUse with: site2cli discover <url> --profile {profile_name}")


@auth_app.command("profile-list")
def auth_profile_list() -> None:
    """List imported browser profiles."""
    from site2cli.auth.profiles import ProfileManager

    pm = ProfileManager()
    profiles = pm.list_profiles()
    if not profiles:
        console.print("[yellow]No profiles imported yet.[/yellow]")
        return
    for name in profiles:
        console.print(f"  {name}")


@auth_app.command("profile-remove")
def auth_profile_remove(
    name: str = typer.Argument(help="Profile name to remove"),
) -> None:
    """Remove an imported browser profile."""
    from site2cli.auth.profiles import ProfileManager

    pm = ProfileManager()
    if pm.remove_profile(name):
        console.print(f"[green]Removed profile '{name}'[/green]")
    else:
        console.print(f"[red]Profile '{name}' not found[/red]")


# --- Cookie Commands ---

cookies_app = typer.Typer(help="Cookie management")
app.add_typer(cookies_app, name="cookies")


@cookies_app.command("list")
def cookies_list(
    domain: Optional[str] = typer.Argument(None, help="Domain (all domains if omitted)"),
) -> None:
    """List stored cookies."""
    from site2cli.auth.cookies import CookieManager

    cm = CookieManager()
    if domain:
        cookies = cm.list(domain)
        if not cookies:
            console.print(f"[yellow]No cookies stored for {domain}[/yellow]")
            return
        table = Table(title=f"Cookies for {domain}")
        table.add_column("Name", style="bold")
        table.add_column("Value")
        table.add_column("Path")
        table.add_column("Secure")
        table.add_column("HttpOnly")
        for c in cookies:
            table.add_row(
                c["name"],
                c["value"][:40] + ("..." if len(c["value"]) > 40 else ""),
                c["path"],
                str(c["secure"]),
                str(c["httpOnly"]),
            )
        console.print(table)
    else:
        domains = cm.list_domains()
        if not domains:
            console.print("[yellow]No cookies stored.[/yellow]")
            return
        for d in domains:
            count = len(cm.list(d))
            console.print(f"  {d} ({count} cookies)")


@cookies_app.command("set")
def cookies_set(
    domain: str = typer.Argument(help="Cookie domain"),
    name: str = typer.Argument(help="Cookie name"),
    value: str = typer.Argument(help="Cookie value"),
    path: str = typer.Option("/", help="Cookie path"),
    secure: bool = typer.Option(False, help="Secure flag"),
    http_only: bool = typer.Option(False, "--http-only", help="HttpOnly flag"),
) -> None:
    """Set a cookie for a domain."""
    from site2cli.auth.cookies import CookieManager

    cm = CookieManager()
    cm.set(domain, name, value, path=path, secure=secure, http_only=http_only)
    console.print(f"[green]Set cookie {name} for {domain}[/green]")


@cookies_app.command("clear")
def cookies_clear(
    domain: str = typer.Argument(help="Domain to clear cookies for"),
) -> None:
    """Clear all cookies for a domain."""
    from site2cli.auth.cookies import CookieManager

    cm = CookieManager()
    cm.clear(domain)
    console.print(f"[green]Cleared cookies for {domain}[/green]")


@cookies_app.command("export")
def cookies_export(
    domain: str = typer.Argument(help="Domain to export cookies for"),
) -> None:
    """Export cookies to a JSON file."""
    from site2cli.auth.cookies import CookieManager

    cm = CookieManager()
    path = cm.export(domain)
    console.print(f"[green]Exported to {path}[/green]")


@cookies_app.command("import")
def cookies_import(
    path: str = typer.Argument(help="Path to cookies JSON file"),
) -> None:
    """Import cookies from a JSON file."""
    from site2cli.auth.cookies import CookieManager

    cm = CookieManager()
    domain, count = cm.import_file(Path(path))
    console.print(f"[green]Imported {count} cookies for {domain}[/green]")


# --- Session Commands ---

session_app = typer.Typer(help="Browser session management")
app.add_typer(session_app, name="session")


@session_app.command("list")
def session_list() -> None:
    """List browser sessions held by the daemon."""
    sessions = _daemon_call("list_sessions", {}).get("sessions", [])
    if not sessions:
        console.print("[yellow]No active sessions.[/yellow]")
        return
    for name in sessions:
        console.print(f"  {name}")


@session_app.command("close")
def session_close(
    name: str = typer.Argument(help="Session name to close"),
) -> None:
    """Close a browser session held by the daemon."""
    _daemon_call("close_session", {"name": name})
    console.print(f"[green]Closed session '{name}'[/green]")


@session_app.command("close-all")
def session_close_all() -> None:
    """Close all browser sessions held by the daemon."""
    _daemon_call("close_all_sessions", {})
    console.print("[green]Closed all sessions[/green]")


# --- Workflow Commands ---

workflows_app = typer.Typer(help="Manage recorded workflows")
app.add_typer(workflows_app, name="workflows")


@workflows_app.command("list")
def workflows_list() -> None:
    """List recorded workflows."""
    registry = _get_registry()
    workflows = registry.list_workflows()
    if not workflows:
        console.print("[yellow]No workflows recorded yet.[/yellow]")
        return
    table = Table(title="Recorded Workflows")
    table.add_column("ID", style="bold")
    table.add_column("Domain")
    table.add_column("Action")
    table.add_column("Steps")
    table.add_column("Replays")
    table.add_column("Recorded")
    for wf in workflows:
        table.add_row(
            wf.id[:8],
            wf.site_domain,
            wf.action_name,
            str(len(wf.steps)),
            str(wf.replay_count),
            wf.recorded_at.strftime("%Y-%m-%d %H:%M"),
        )
    console.print(table)


@workflows_app.command("show")
def workflows_show(
    workflow_id: str = typer.Argument(help="Workflow ID (prefix match)"),
) -> None:
    """Show details of a recorded workflow."""
    registry = _get_registry()
    workflows = registry.list_workflows()
    match = None
    for wf in workflows:
        if wf.id.startswith(workflow_id):
            match = wf
            break
    if not match:
        console.print(f"[red]Workflow '{workflow_id}' not found[/red]")
        raise typer.Exit(1)
    console.print(f"[bold]Workflow {match.id}[/bold]")
    console.print(f"  Domain: {match.site_domain}")
    console.print(f"  Action: {match.action_name}")
    console.print(f"  Recorded: {match.recorded_at}")
    console.print(f"  Replays: {match.replay_count}")
    console.print(f"\n[bold]Steps ({len(match.steps)}):[/bold]")
    for i, step in enumerate(match.steps):
        desc = step.description or f"{step.action} {step.selector or step.value or ''}"
        console.print(f"  {i + 1}. {desc}")


@workflows_app.command("delete")
def workflows_delete(
    workflow_id: str = typer.Argument(help="Workflow ID (prefix match)"),
) -> None:
    """Delete a recorded workflow."""
    registry = _get_registry()
    workflows = registry.list_workflows()
    for wf in workflows:
        if wf.id.startswith(workflow_id):
            registry.delete_workflow(wf.id)
            console.print(f"[green]Deleted workflow {wf.id[:8]}[/green]")
            return
    console.print(f"[red]Workflow '{workflow_id}' not found[/red]")


# --- MCP Commands ---

mcp_app = typer.Typer(help="MCP server management")
app.add_typer(mcp_app, name="mcp")


@mcp_app.command("generate")
def mcp_generate(
    domain: str = typer.Argument(
        help="Site domain to generate MCP server for", autocompletion=_complete_site
    ),
    output: Optional[str] = typer.Option(None, "--output", "-o", help="Output file path"),
) -> None:
    """Generate an MCP server for a discovered site."""
    from site2cli.config import get_config
    from site2cli.discovery.spec_generator import load_spec
    from site2cli.generators.mcp_gen import generate_mcp_server_code, save_mcp_server

    config = get_config()
    registry = _get_registry()
    site = registry.get_site(domain)

    if not site:
        console.print(
            f"[red]Site {domain} not found.[/red]"
            f" Run `site2cli discover {domain}` first."
        )
        raise typer.Exit(1)

    if not site.openapi_spec_path:
        console.print("[red]No OpenAPI spec found for this site.[/red]")
        raise typer.Exit(1)

    spec_path = Path(site.openapi_spec_path)
    if not spec_path.exists():
        # Legacy registries stored relative paths; fall back to the specs dir
        for ext in ("json", "yaml"):
            candidate = config.specs_dir / f"{domain}.{ext}"
            if candidate.exists():
                spec_path = candidate
                break
        else:
            console.print(
                f"[red]Spec file not found: {site.openapi_spec_path}[/red]"
                f" Re-run `site2cli discover {domain}` to regenerate it."
            )
            raise typer.Exit(1)

    spec = load_spec(spec_path)
    code = generate_mcp_server_code(site, spec)

    output_path = (
        Path(output)
        if output
        else config.data_dir / "mcp" / f"{domain.replace('.', '_')}_mcp.py"
    )
    save_mcp_server(code, output_path)
    console.print(f"[green]MCP server generated at {output_path}[/green]")
    console.print(f"\nRun it with: python {output_path}")


generate_app = typer.Typer(help="Generate code for a discovered site")
app.add_typer(generate_app, name="generate")


@generate_app.command("tests")
def generate_tests(
    domain: str = typer.Argument(
        help="Site to generate client tests for", autocompletion=_complete_site
    ),
    output: Optional[str] = typer.Option(
        None, "--output", "-o", help="Output file path (default: next to the client)"
    ),
) -> None:
    """Generate a pytest file for a discovered site's Python client.

    The file sends nothing unless SITE2CLI_LIVE=1 is set, and never calls a
    non-read (POST, PUT, DELETE...) endpoint.
    """
    from site2cli.generators.test_gen import LIVE_ENV, generate_test_code, save_tests

    registry = _get_registry()
    site = registry.get_site(domain)
    if not site:
        console.print(
            f"[red]Site {domain} not found.[/red]"
            f" Run `site2cli discover {domain}` first."
        )
        raise typer.Exit(1)

    client_path = Path(site.client_module_path) if site.client_module_path else None
    if not client_path or not client_path.exists():
        console.print(
            "[red]No generated client found for this site.[/red]"
            f" Re-run `site2cli discover {domain}` to regenerate it."
        )
        raise typer.Exit(1)
    if not any(a.endpoint for a in site.actions):
        console.print("[red]This site has no API actions to test.[/red]")
        raise typer.Exit(1)

    output_path = Path(output) if output else client_path.with_name(f"test_{client_path.name}")
    save_tests(generate_test_code(site, client_path, output_path), output_path)
    console.print(f"[green]Tests generated at {output_path}[/green]")
    console.print(
        f"\nRun offline checks: pytest {output_path}"
        f"\nAlso call read-only endpoints: {LIVE_ENV}=1 pytest {output_path}"
    )


@mcp_app.command("serve")
def mcp_serve(
    domain: str = typer.Argument(
        help="Site domain to serve MCP for", autocompletion=_complete_site
    ),
) -> None:
    """Start an MCP server for a discovered site."""
    from site2cli.config import get_config

    config = get_config()
    server_path = config.data_dir / "mcp" / f"{domain.replace('.', '_')}_mcp.py"

    if not server_path.exists():
        console.print("[yellow]MCP server not found. Generating...[/yellow]")
        mcp_generate(domain)

    import subprocess
    import sys

    console.print(f"[green]Starting MCP server for {domain}...[/green]")
    subprocess.run([sys.executable, str(server_path)])


@mcp_app.command("serve-all")
def mcp_serve_all() -> None:
    """Start a unified MCP server for ALL discovered sites."""
    try:
        from site2cli.mcp.server import run_unified_mcp_server
    except ImportError:
        console.print(
            "[red]MCP SDK not installed.[/red]"
            " Install with: pip install site2cli[mcp]"
        )
        raise typer.Exit(1)

    registry = _get_registry()
    sites = registry.list_sites()
    if not sites:
        console.print(
            "[yellow]No sites discovered yet.[/yellow]"
            " Run `site2cli discover <url>` first."
        )
        raise typer.Exit(1)

    err_console = Console(stderr=True)
    err_console.print(
        f"[green]Starting unified MCP server"
        f" with {len(sites)} sites...[/green]",
    )
    _run_async(run_unified_mcp_server(registry))


# --- Health Commands ---

health_app = typer.Typer(help="API health monitoring")
app.add_typer(health_app, name="health")


@health_app.command("check")
def health_check(
    domain: Optional[str] = typer.Argument(
        None, help="Site domain (all if omitted)", autocompletion=_complete_site
    ),
) -> None:
    """Check health of discovered APIs."""
    from site2cli.health.monitor import HealthMonitor

    registry = _get_registry()
    monitor = HealthMonitor(registry)

    if domain:
        with console.status(f"[bold green]Checking {domain}..."):
            results = _run_async(monitor.check_site(domain))

        for action, status in results.items():
            icon = {"healthy": "[green]OK", "degraded": "[yellow]WARN", "broken": "[red]FAIL"}.get(
                status.value, "[dim]?"
            )
            console.print(f"  {icon}[/] {action}")
    else:
        with console.status("[bold green]Checking all sites..."):
            results = _run_async(monitor.check_all_sites())

        for site_domain, actions in results.items():
            console.print(f"\n[bold]{site_domain}[/bold]")
            for action, status in actions.items():
                status_icons = {
                    "healthy": "[green]OK",
                    "degraded": "[yellow]WARN",
                    "broken": "[red]FAIL",
                }
                icon = status_icons.get(status.value, "[dim]?")
                console.print(f"  {icon}[/] {action}")


@health_app.command("repair")
def health_repair(
    domain: str = typer.Argument(help="Site domain", autocompletion=_complete_site),
    action: str = typer.Argument(help="Action to repair", autocompletion=_complete_action),
) -> None:
    """Attempt to auto-repair a broken action."""
    from site2cli.health.self_heal import SelfHealer

    registry = _get_registry()
    healer = SelfHealer(registry)

    with console.status(f"[bold green]Diagnosing {domain}/{action}..."):
        result = _run_async(healer.diagnose_and_repair(domain, action))

    status = result.get("status", "unknown")
    if status == "repaired":
        console.print(f"[green]Repaired![/green] {result.get('message', '')}")
    else:
        console.print(f"[red]{status}[/red]: {result.get('message', '')}")


# --- Community Commands ---

community_app = typer.Typer(help="Community spec sharing")
app.add_typer(community_app, name="community")


@community_app.command("export")
def community_export(
    domain: str = typer.Argument(help="Site domain to export", autocompletion=_complete_site),
    output: Optional[str] = typer.Option(None, "--output", "-o"),
) -> None:
    """Export a site spec for community sharing."""
    from site2cli.community.registry import CommunityRegistry

    registry = _get_registry()
    community = CommunityRegistry(registry)
    path = community.export_site(domain, Path(output) if output else None)
    console.print(f"[green]Exported to {path}[/green]")


@community_app.command("import")
def community_import(
    path: str = typer.Argument(help="Path to .site2cli.json bundle"),
) -> None:
    """Import a community-shared site spec."""
    from site2cli.community.registry import CommunityRegistry

    registry = _get_registry()
    community = CommunityRegistry(registry)
    site = community.import_site(Path(path))
    console.print(f"[green]Imported {site.domain} with {len(site.actions)} actions[/green]")


@community_app.command("list")
def community_list() -> None:
    """List available community specs."""
    from site2cli.community.registry import CommunityRegistry

    registry = _get_registry()
    community = CommunityRegistry(registry)
    specs = community.list_available()

    if not specs:
        console.print("[yellow]No community specs found.[/yellow]")
        return

    table = Table(title="Community Specs")
    table.add_column("Domain", style="bold")
    table.add_column("Actions")
    table.add_column("Description")

    for spec in specs:
        table.add_row(spec["domain"], str(spec["actions"]), spec["description"][:60])
    console.print(table)


# --- Config Commands ---

config_app = typer.Typer(help="Configuration management")
app.add_typer(config_app, name="config")


@config_app.command("show")
def config_show() -> None:
    """Show current configuration."""
    from site2cli.config import get_config

    config = get_config()
    console.print(json.dumps(config.model_dump(mode="json"), indent=2, default=str))


@config_app.command("set")
def config_set(
    key: str = typer.Argument(help="Config key (dot notation, e.g. llm.model)"),
    value: str = typer.Argument(help="Config value"),
) -> None:
    """Set a configuration value."""
    from site2cli.config import get_config, reset_config

    config = get_config()
    parts = key.split(".")

    # Navigate to the right attribute
    obj = config
    for part in parts[:-1]:
        obj = getattr(obj, part)
    setattr(obj, parts[-1], value)
    config.save()
    reset_config()
    console.print(f"[green]Set {key} = {value}[/green]")


@app.command()
def setup() -> None:
    """Set up site2cli: install browsers, validate dependencies, create directories."""
    import sys

    from site2cli.config import get_config

    config = get_config()
    config.ensure_dirs()
    console.print(f"[green]OK[/green] Data directory: {config.data_dir}")

    # Check Python version
    v = sys.version_info
    if v >= (3, 10):
        console.print(f"[green]OK[/green] Python {v.major}.{v.minor}.{v.micro}")
    else:
        console.print(f"[red]FAIL[/red] Python >= 3.10 required, got {v.major}.{v.minor}")

    # Check Playwright
    try:
        import importlib.util
        if importlib.util.find_spec("playwright") is None:
            raise ImportError
        console.print("[green]OK[/green] Playwright installed")

        # Try to install browsers
        import subprocess

        console.print("    Installing Chromium browser...")
        result = subprocess.run(
            [sys.executable, "-m", "playwright", "install", "chromium"],
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            console.print("[green]OK[/green] Chromium browser installed")
        else:
            console.print(f"[yellow]WARN[/yellow] Browser install failed: {result.stderr[:100]}")
    except ImportError:
        console.print(
            "[yellow]SKIP[/yellow] Playwright not installed"
            " (install with: pip install site2cli[browser])"
        )

    # Check Anthropic SDK
    try:
        import importlib.util
        if importlib.util.find_spec("anthropic") is None:
            raise ImportError
        console.print("[green]OK[/green] Anthropic SDK installed")
        try:
            config.llm.get_api_key()
            console.print("[green]OK[/green] ANTHROPIC_API_KEY configured")
        except ValueError:
            console.print(
                "[yellow]SKIP[/yellow] ANTHROPIC_API_KEY not set"
                " (needed for LLM-enhanced discovery)"
            )
    except ImportError:
        console.print(
            "[yellow]SKIP[/yellow] Anthropic SDK not installed"
            " (install with: pip install site2cli[llm])"
        )

    # Check MCP SDK
    try:
        import importlib.util
        if importlib.util.find_spec("mcp") is None:
            raise ImportError
        console.print("[green]OK[/green] MCP SDK installed")
    except ImportError:
        console.print(
            "[yellow]SKIP[/yellow] MCP SDK not installed"
            " (install with: pip install site2cli[mcp])"
        )

    # Check keyring
    try:
        import keyring
        backend = keyring.get_keyring().__class__.__name__
        console.print(f"[green]OK[/green] Keyring backend: {backend}")
    except Exception as e:
        console.print(f"[yellow]WARN[/yellow] Keyring issue: {e}")

    console.print()
    console.print("[bold]Setup complete.[/bold] Run `site2cli discover <url>` to get started.")


@app.command()
def init(
    agent: str = typer.Option("claude", help="Agent type: claude, generic, all"),
    output: Optional[Path] = typer.Option(None, "--output", "-o", help="Output file path"),
) -> None:
    """Generate agent configuration for discovered sites."""
    from site2cli.generators.agent_config import (
        generate_claude_mcp_config,
        generate_generic_agent_prompt,
    )

    registry = _get_registry()
    sites = registry.list_sites()

    if agent in ("claude", "all"):
        config = generate_claude_mcp_config(sites)
        config_json = json.dumps(config, indent=2)
        if output and agent == "claude":
            output.write_text(config_json)
            console.print(f"[green]Claude MCP config written to {output}[/green]")
        else:
            console.print("[bold]Claude Code MCP Configuration:[/bold]")
            console.print(config_json)

    if agent in ("generic", "all"):
        prompt = generate_generic_agent_prompt(sites)
        if output and agent == "generic":
            output.write_text(prompt)
            console.print(f"[green]Agent prompt written to {output}[/green]")
        else:
            if agent == "all":
                console.print()
            console.print("[bold]Generic Agent Prompt:[/bold]")
            console.print(prompt)

    if not sites:
        console.print(
            "\n[yellow]No sites discovered yet.[/yellow]"
            " Run `site2cli discover <url>` first."
        )


# --- Daemon Commands ---

daemon_app = typer.Typer(help="Persistent browser daemon")
app.add_typer(daemon_app, name="daemon")


@daemon_app.command("start")
def daemon_start(
    foreground: bool = typer.Option(
        False, "--foreground", "-f", help="Run in the foreground instead of detaching"
    ),
) -> None:
    """Start the background browser daemon."""
    config = get_config()

    if foreground:
        from site2cli.daemon.server import DaemonServer

        server = DaemonServer(config.daemon_socket_path)
        console.print(
            f"[green]Starting daemon on {config.daemon_socket_path}...[/green]"
        )
        _run_async(server.run())
        return

    if config.daemon_socket_path.exists():
        from site2cli.daemon.client import DaemonClient

        client = DaemonClient(config.daemon_socket_path)
        try:
            _run_async(client.send("list_sessions", {}))
            console.print("[yellow]Daemon is already running.[/yellow]")
            return
        except Exception:
            # Stale socket from a previous run
            config.daemon_socket_path.unlink()

    import subprocess
    import sys
    import time

    log_path = config.data_dir / "daemon.log"
    with open(log_path, "ab") as log:
        subprocess.Popen(
            [sys.executable, "-m", "site2cli", "daemon", "start", "--foreground"],
            stdout=log,
            stderr=log,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )

    for _ in range(40):
        if config.daemon_socket_path.exists():
            console.print(
                f"[green]Daemon started on {config.daemon_socket_path}[/green]"
                f" (log: {log_path})"
            )
            return
        time.sleep(0.25)

    console.print(f"[red]Daemon did not start within 10s; see {log_path}[/red]")
    raise typer.Exit(1)


@daemon_app.command("stop")
def daemon_stop() -> None:
    """Stop the background browser daemon."""
    from site2cli.daemon.client import DaemonClient

    config = get_config()
    client = DaemonClient(config.daemon_socket_path)
    try:
        result = _run_async(client.send("shutdown", {}))
        console.print(f"[green]Daemon stopped: {result}[/green]")
    except Exception as e:
        console.print(f"[yellow]Daemon not running or error: {e}[/yellow]")
    # Clean up socket file
    if config.daemon_socket_path.exists():
        config.daemon_socket_path.unlink()


@daemon_app.command("status")
def daemon_status() -> None:
    """Check if the daemon is running."""
    config = get_config()
    if not config.daemon_socket_path.exists():
        console.print("[yellow]Daemon is not running.[/yellow]")
        return
    from site2cli.daemon.client import DaemonClient

    client = DaemonClient(config.daemon_socket_path)
    try:
        result = _run_async(client.send("list_sessions", {}))
        sessions = result.get("sessions", [])
        console.print(f"[green]Daemon is running.[/green] {len(sessions)} active sessions.")
    except Exception:
        console.print("[yellow]Daemon socket exists but is not responding.[/yellow]")


@app.command()
def version() -> None:
    """Show site2cli version."""
    console.print(f"site2cli v{__version__}")


if __name__ == "__main__":
    app()
