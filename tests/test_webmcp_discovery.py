"""Discovery of WebMCP tools a page declares (issue #22).

A tool is only recorded (name, description, schema, page); it gets no action,
because its callback lives in the page's document.
"""

from __future__ import annotations

import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterator

import pytest
from typer.testing import CliRunner

from site2cli import cli
from site2cli.config import get_config, reset_config
from site2cli.discovery.capture import WEBMCP_CHROMIUM_ARGS, TrafficCapture
from site2cli.discovery.spec_generator import load_spec
from site2cli.discovery.trace import save_trace
from site2cli.models import (
    CapturedExchange,
    CapturedRequest,
    CapturedResponse,
    CaptureStats,
    PageVisit,
    WebMCPTool,
)
from site2cli.registry import SiteRegistry

# Registers the way Chrome's docs tell sites to stay compatible across releases,
# and tells the server whether it found the API, so a test can see what the page saw.
PAGE = b"""<html><body>
<form toolname="searchForm" tooldescription="Search the catalogue" action="/s">
  <label>Q <input name="q" required></label><button>go</button></form>
<form toolname="noDescription" action="/x"></form>
<script>
const mc = document.modelContext || navigator.modelContext;
fetch('/saw?api=' + (mc ? 1 : 0));
if (mc) mc.registerTool({
  name: 'add_todo', description: 'Add a todo item',
  inputSchema: {type: 'object', properties: {text: {type: 'string'}}, required: ['text']},
  annotations: {readOnlyHint: false},
  execute: async ({text}) => { fetch('/called'); return 'added ' + text; },
});
</script></body></html>"""


def _form(name: str) -> bytes:
    return f'<html><form toolname="{name}" tooldescription="d"></form></html>'.encode()


PAGES = {
    "/": PAGE,
    # A page can supply the listing function itself, WebMCP browser or not.
    # The pending promise stays reachable: Chromium ends an evaluation whose
    # promise was garbage-collected, which would hide the hang.
    "/hang": b"<html><script>window.pending = new Promise(() => {});"
    b"navigator.modelContextTesting = {listTools: () => window.pending};</script></html>",
    "/throws": b"<html><script>navigator.modelContextTesting ="
    b" {listTools: () => { throw new Error('no'); }};</script></html>",
    "/spa": b"<html><body>start</body></html>",
    "/flip": _form("old_tool"),  # declares its tool on the first load only
    "/other": _form("other_tool"),
}


class _Site(BaseHTTPRequestHandler):
    requests: list[str] = []

    def do_GET(self) -> None:  # noqa: N802
        first = self.path not in type(self).requests
        type(self).requests.append(self.path)
        path = self.path.split("?")[0]
        body = PAGES.get(path, b"")
        if path == "/flip" and not first:
            body = b"<html><body>no tools any more</body></html>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html" if body else "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture(autouse=True)
def _isolate_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    reset_config()
    yield
    reset_config()


@pytest.fixture
def base_url() -> Iterator[str]:
    _Site.requests = []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Site)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    # "localhost" is a secure context; the WebMCP API is [SecureContext].
    yield f"http://localhost:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


async def _need_chromium() -> None:
    try:
        from playwright.async_api import async_playwright

        async with async_playwright() as pw:
            await (await pw.chromium.launch()).close()
    except Exception as exc:  # package or browser binary missing
        pytest.skip(f"Chromium not available: {type(exc).__name__}")


# --- real Chromium ---


@pytest.mark.asyncio
async def test_capture_reads_form_tools_and_never_makes_the_page_see_an_api(
    base_url: str,
) -> None:
    await _need_chromium()
    capture = TrafficCapture("localhost")

    await capture.capture_page_traffic(base_url + "/?token=s3cret", duration_seconds=1)

    stats = capture.stats
    page_saw_api = "/saw?api=1" in _Site.requests
    assert "/saw?api=0" in _Site.requests or page_saw_api
    # Nothing is injected: we list tools through an API only if the page had one too.
    assert (stats.webmcp_api is not None) == page_saw_api
    form = next(t for t in stats.webmcp_tools if t.name == "searchForm")
    assert form.description == "Search the catalogue"
    assert form.page == base_url + "/"  # no query string: it can carry a token
    if not page_saw_api:
        assert (form.source, form.input_schema) == ("form-attribute", None)
        assert [t.name for t in stats.webmcp_tools] == ["searchForm"]
    assert "noDescription" not in [t.name for t in stats.webmcp_tools]
    assert "/called" not in _Site.requests  # reading a tool list never calls a tool


@pytest.mark.asyncio
async def test_webmcp_flag_lists_the_tool_the_page_registered(base_url: str) -> None:
    await _need_chromium()
    from playwright.async_api import async_playwright

    # Asked of the browser directly, so a broken capture fails instead of skipping.
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(args=list(WEBMCP_CHROMIUM_ARGS))
        page = await browser.new_page()
        await page.goto(base_url + "/empty")
        listable = await page.evaluate(
            "typeof document.modelContext?.getTools === 'function'"
            " || typeof navigator.modelContextTesting?.listTools === 'function'"
        )
        version = browser.version
        await browser.close()
    if not listable:
        pytest.skip(
            f"Chromium {version} exposes neither document.modelContext.getTools() nor "
            f"navigator.modelContextTesting.listTools() with {WEBMCP_CHROMIUM_ARGS[0]}"
        )
    _Site.requests.clear()
    capture = TrafficCapture("localhost")

    await capture.capture_page_traffic(base_url + "/", duration_seconds=1, webmcp=True)

    stats = capture.stats
    assert stats.webmcp_api is not None
    assert "/saw?api=1" in _Site.requests
    tool = next(t for t in stats.webmcp_tools if t.name == "add_todo")
    assert tool.description == "Add a todo item"
    assert tool.input_schema["properties"] == {"text": {"type": "string"}}
    assert tool.input_schema["required"] == ["text"]
    assert tool.source == stats.webmcp_api and tool.page == base_url + "/"
    # The form is listed once, whether the browser or the attributes reported it.
    assert [t.name for t in stats.webmcp_tools].count("searchForm") == 1
    assert "/called" not in _Site.requests


@pytest.mark.asyncio
async def test_a_listing_that_never_answers_or_throws_does_not_hold_up_the_capture(
    base_url: str,
) -> None:
    await _need_chromium()
    capture = TrafficCapture("localhost")
    started = time.monotonic()

    await capture.capture_page_traffic(
        base_url + "/hang",
        duration_seconds=1,
        more_urls=[base_url + "/throws", base_url + "/other"],
    )

    # Three one-second pages plus one listing timeout; an unbounded read never returns.
    assert time.monotonic() - started < 20
    stats = capture.stats
    assert stats.webmcp_unread == 2  # unknown, not "declares none"
    assert stats.webmcp_pages == [base_url + "/other"]
    assert [t.name for t in stats.webmcp_tools] == ["other_tool"]  # the capture went on
    assert len(stats.pages) == 3


@pytest.mark.asyncio
async def test_tools_are_recorded_under_the_url_of_the_document_that_declared_them(
    base_url: str,
) -> None:
    await _need_chromium()
    capture = TrafficCapture("localhost")

    async def route_change(page: object) -> None:
        # What a single-page app does some time after load: new URL, then its tool.
        await page.evaluate(
            "history.pushState({}, '', '/tools?tab=1'); document.body.innerHTML ="
            " '<form toolname=\"routeTool\" tooldescription=\"d\"></form>'"
        )

    await capture.capture_page_traffic(base_url + "/spa", interaction_callback=route_change)

    (tool,) = capture.stats.webmcp_tools
    assert (tool.name, tool.page) == ("routeTool", base_url + "/tools")
    assert capture.stats.webmcp_pages == [base_url + "/tools"]  # the replacement key too
    assert capture.stats.pages[0].final_url == base_url + "/spa"  # where navigation landed


@pytest.mark.asyncio
async def test_a_page_loaded_again_in_one_run_replaces_its_earlier_tools(base_url: str) -> None:
    await _need_chromium()
    capture = TrafficCapture("localhost")
    flip, other = base_url + "/flip", base_url + "/other"

    await capture.capture_page_traffic(flip, duration_seconds=1, more_urls=[other, flip, other])

    # /flip dropped its tool on the second load; /other declared the same one twice.
    assert [(t.name, t.page) for t in capture.stats.webmcp_tools] == [("other_tool", other)]
    assert sorted(capture.stats.webmcp_pages) == [flip, other]


@pytest.mark.asyncio
async def test_the_tool_cap_counts_what_is_left_after_a_page_is_replaced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Page:  # one document that answers with its current list
        tools: list[str] = []

        async def evaluate(self, script: str) -> dict:
            listed = [
                {"name": n, "description": "", "inputSchema": None, "annotations": None,
                 "source": "form-attribute"}
                for n in self.tools
            ]
            return {"url": "http://local.test/p?x=1", "api": None, "tools": listed}

    monkeypatch.setattr("site2cli.discovery.capture.MAX_WEBMCP_TOOLS", 2)
    capture, page = TrafficCapture("local.test"), _Page()
    page.tools = ["a", "b"]
    await capture._note_webmcp_tools(page)
    page.tools = ["c", "d", "e"]

    await capture._note_webmcp_tools(page)

    # The earlier two no longer count against the cap, so the new ones fit up to it.
    assert [t.name for t in capture.stats.webmcp_tools] == ["c", "d"]


# --- discover, from saved traces ---


def _trace(path: Path, page: str, tools: list[WebMCPTool], read: bool = True) -> Path:
    exchange = CapturedExchange(
        request=CapturedRequest(method="GET", url="http://local.test/api/items"),
        response=CapturedResponse(
            status=200, content_type="application/json", body='{"items": []}'
        ),
    )
    stats = CaptureStats(
        seen=1,
        kept=1,
        webmcp_tools=tools,
        webmcp_pages=[page] if read else [],
        webmcp_unread=0 if read else 1,
        pages=[PageVisit(url=page, final_url=page)],
    )
    save_trace([exchange], path, stats=stats)
    return path


def test_discover_lists_tools_in_the_spec_and_registers_no_action_for_them(
    tmp_path: Path,
) -> None:
    schema = {"type": "object", "properties": {"text": {"type": "string"}}}
    todo = WebMCPTool(
        name="add_todo",
        description="Add a todo [item]",
        input_schema=schema,
        annotations={"readOnlyHint": False, "consequentialHint": True},
        page="http://local.test/todos",
        source="document.modelContext",
    )
    search = WebMCPTool(
        name="searchForm", page="http://local.test/search", source="form-attribute"
    )
    args = ["discover", "http://local.test/", "--no-enhance", "--replay"]

    def run(
        name: str, page: str, tools: list[WebMCPTool], read: bool = True
    ) -> tuple[object, list[dict]]:
        trace = _trace(tmp_path / name, page, tools, read)
        result = CliRunner().invoke(cli.app, [*args, str(trace)])
        site = SiteRegistry(get_config().db_path).get_site("local.test")
        assert [a.endpoint.path_pattern for a in site.actions] == ["/api/items"]  # no tool action
        return result, load_spec(Path(site.openapi_spec_path)).get("x-webmcp-tools") or []

    first, listed = run("a.json", "http://local.test/todos", [todo])
    assert first.exit_code == 0, first.output
    assert "needs a live page to call" in first.output
    assert "add_todo: Add a todo [item] [consequentialHint]" in first.output
    assert listed == [
        {
            "name": "add_todo",
            "description": "Add a todo [item]",
            "inputSchema": schema,
            "annotations": {"readOnlyHint": False, "consequentialHint": True},
            "page": "http://local.test/todos",
            "source": "document.modelContext",
            "runnable": False,
        }
    ]

    # Another page adds its tools and keeps the first page's.
    _, listed = run("b.json", "http://local.test/search", [search])
    assert sorted(t["name"] for t in listed) == ["add_todo", "searchForm"]

    # The first page again, but its list could not be read: unknown, so it is kept.
    unread, listed = run("u.json", "http://local.test/todos", [], read=False)
    assert "could not be read on 1 page" in unread.output
    assert sorted(t["name"] for t in listed) == ["add_todo", "searchForm"]

    # The first page again, now declaring nothing: its stale tool is dropped.
    _, listed = run("c.json", "http://local.test/todos", [])
    assert [t["name"] for t in listed] == ["searchForm"]


@pytest.mark.parametrize("other", [["--session", "s"], ["--replay", "t.json"], ["--table", "auto"]])
def test_webmcp_flag_is_refused_where_no_capture_browser_is_launched(other: list[str]) -> None:
    result = CliRunner().invoke(cli.app, ["discover", "http://local.test/", "--webmcp", *other])

    assert result.exit_code == 2
    assert "--webmcp needs a fresh capture browser" in result.output
