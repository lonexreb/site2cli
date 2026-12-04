"""`run --har` also records workflow-tier, browser-tier and `--session` runs (issue #51).

The Chromium tests skip when no browser is installed. Everything is local: a
fixture HTTP server, recorded workflows and an in-process daemon. No LLM.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlsplit

import httpx
import pytest
from typer.testing import CliRunner

from site2cli import cli
from site2cli.auth.cookies import CookieManager
from site2cli.auth.manager import AuthManager
from site2cli.config import extra_headers, get_config, reset_config
from site2cli.daemon.client import DaemonClient
from site2cli.daemon.server import DaemonServer
from site2cli.har import REDACTED, HarRecorder
from site2cli.models import (
    EndpointInfo,
    RecordedWorkflow,
    SiteAction,
    SiteEntry,
    Tier,
    WorkflowStep,
)
from site2cli.registry import SiteRegistry
from site2cli.router import Router
from site2cli.tiers.browser_explorer import BrowserExplorer
from site2cli.tiers.cached_workflow import save_workflow

SECRETS = ("COOKIE-SECRET", "SETCOOKIE-SECRET", "QUERY-SECRET", "KNOCK-SECRET")
PAGE = (
    "<html><body>RESPONSE-BODY-MARKER<p id='o'></p><script>"
    "fetch('/api/data?token=QUERY-SECRET&q=1').then(r => r.text())"
    ".then(t => { document.getElementById('o').textContent = t })"
    "</script></body></html>"
)


class _Site(BaseHTTPRequestHandler):
    doors: list[str | None] = []

    def do_GET(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        if path == "/api/data":
            type(self).doors.append(self.headers.get("X-Door"))
        status = 500 if path == "/api/item" else 200
        mime = "application/json" if path.startswith("/api/") else "text/html"
        body = {"/page": PAGE, "/api/data": '{"ok": 1}', "/api/item": '{"error": "down"}'}.get(
            path, "<html></html>"
        )
        self.send_response(status)
        self.send_header("Content-Type", mime)
        if path == "/page":
            self.send_header("Set-Cookie", "sid=SETCOOKIE-SECRET; Path=/")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def base_url() -> Iterator[str]:
    _Site.doors = []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Site)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch, base_url: str) -> Iterator[Path]:
    # Unix socket paths are limited to ~104 bytes; pytest's tmp_path is too long.
    path = Path(tempfile.mkdtemp(prefix="s2c"))
    monkeypatch.setenv("XDG_DATA_HOME", str(path))
    reset_config()
    # A stored login cookie, as the browser tiers inject it.
    monkeypatch.setattr(
        CookieManager,
        "get_playwright_cookies",
        lambda self, domain: [{"name": "s", "value": "COOKIE-SECRET", "url": base_url}],
    )
    monkeypatch.setattr(AuthManager, "get_auth_headers", lambda self, domain, auth_type: {})
    monkeypatch.setattr(AuthManager, "get_httpx_cookies", lambda self, domain: httpx.Cookies())
    yield path
    extra_headers.set({})
    reset_config()
    shutil.rmtree(path, ignore_errors=True)


def _require_chromium() -> None:
    async def launch() -> None:
        from playwright.async_api import async_playwright

        async with async_playwright() as pw:
            await (await pw.chromium.launch()).close()

    try:
        asyncio.run(launch())
    except Exception as exc:  # package or browser binary missing
        pytest.skip(f"Chromium not available: {type(exc).__name__}")


def _register(base_url: str, *, with_endpoint: bool = False) -> None:
    """One action replayed as a workflow; optionally with an API endpoint that fails."""
    config = get_config()
    steps = [
        WorkflowStep(action="navigate", url=base_url + "/page"),
        WorkflowStep(action="extract", selector="body"),
    ]
    workflow = RecordedWorkflow(
        id="wf-page", site_domain="local.test", action_name="page", steps=steps
    )
    save_workflow(workflow, config.workflows_dir)
    action = SiteAction(name="page", tier=Tier.WORKFLOW, workflow_id=workflow.id)
    if with_endpoint:
        action = SiteAction(
            name="page",
            tier=Tier.API,
            workflow_id=workflow.id,
            endpoint=EndpointInfo(method="GET", path_pattern="/api/item", description="item"),
        )
    registry = SiteRegistry(config.db_path)
    registry.add_site(SiteEntry(domain="local.test", base_url=base_url, actions=[action]))
    registry.close()


def _entries(path: Path) -> list[dict[str, Any]]:
    log = json.loads(path.read_text())["log"]
    assert log["version"] == "1.2"
    # Chromium may or may not ask for a favicon; it is not part of the run.
    return [e for e in log["entries"] if "favicon" not in e["request"]["url"]]


def _paths(entries: list[dict[str, Any]]) -> list[str]:
    return [urlsplit(e["request"]["url"]).path for e in entries]


def _headers(message: dict[str, Any]) -> dict[str, str]:
    return {h["name"].lower(): h["value"] for h in message["headers"]}


@pytest.mark.parametrize("redact", [True, False])
def test_workflow_run_is_recorded_and_secrets_are_redacted_unless_kept(
    base_url: str, tmp_path: Path, redact: bool
) -> None:
    _require_chromium()
    _register(base_url)
    out = tmp_path / "network.har"

    async def run() -> dict:
        extra_headers.set({"X-Door": "KNOCK-SECRET"})
        recorder = HarRecorder(out, redact=redact)
        registry = SiteRegistry(get_config().db_path)
        try:
            return await Router(registry, har=recorder).execute("local.test", "page", {})
        finally:
            recorder.save()
            registry.close()

    result = asyncio.run(run())

    assert result["transport"] == "workflow", result
    assert _Site.doors == ["KNOCK-SECRET"]  # the header really was sent
    text = out.read_text()
    entries = _entries(out)
    assert _paths(entries) == ["/", "/page", "/api/data"]  # in the order they were made
    assert [e["response"]["status"] for e in entries] == [200, 200, 200]
    page, data = entries[1], entries[2]
    assert page["response"]["content"]["mimeType"] == "text/html"
    assert page["response"]["content"]["size"] == len(PAGE)
    assert "text" not in page["response"]["content"]
    assert "RESPONSE-BODY-MARKER" not in text  # bodies of responses are never written
    assert data["request"]["method"] == "GET" and data["time"] > 0

    sent, got = _headers(data["request"]), _headers(page["response"])
    if redact:
        assert sent["cookie"] == sent["x-door"] == got["set-cookie"] == REDACTED
        assert {"name": "token", "value": REDACTED} in data["request"]["queryString"]
        assert {"name": "q", "value": "1"} in data["request"]["queryString"]
        for secret in SECRETS:
            assert secret not in text
    else:
        assert "COOKIE-SECRET" in sent["cookie"] and "SETCOOKIE-SECRET" in sent["cookie"]
        assert sent["x-door"] == "KNOCK-SECRET"
        assert data["request"]["url"] == f"{base_url}/api/data?token=QUERY-SECRET&q=1"


def test_cli_run_that_falls_back_from_api_to_workflow_records_both(
    base_url: str, tmp_path: Path
) -> None:
    _require_chromium()
    _register(base_url, with_endpoint=True)
    out = tmp_path / "network.har"

    result = CliRunner().invoke(cli.app, ["run", "local.test", "page", "--json", "--har", str(out)])

    assert result.exit_code == 0, result.output
    assert "no request was recorded" not in result.output
    entries = _entries(out)
    assert _paths(entries) == ["/api/item", "/", "/page", "/api/data"]
    assert [e["response"]["status"] for e in entries] == [500, 200, 200, 200]
    assert "COOKIE-SECRET" not in out.read_text()
    reported = json.loads(result.stdout)
    assert reported["har_path"] == str(out)
    assert reported["har_entries"] >= 4


def test_browser_tier_run_is_recorded(
    base_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _require_chromium()

    async def no_llm(self: BrowserExplorer, page: Any, goal: str, params: Any = None) -> dict:
        await page.goto(base_url + "/api/data?token=QUERY-SECRET")  # an action the LLM chose
        return {"result": "done"}

    monkeypatch.setattr(BrowserExplorer, "_llm_driven_interaction", no_llm)
    out = tmp_path / "network.har"
    recorder = HarRecorder(out)

    asyncio.run(BrowserExplorer(har=recorder).execute_action(base_url + "/page", "goal"))
    recorder.save()

    entries = _entries(out)
    assert _paths(entries) == ["/page", "/api/data", "/api/data"]
    assert all(e["response"]["status"] == 200 for e in entries)
    assert _headers(entries[-1]["request"])["cookie"] == REDACTED
    for secret in SECRETS:
        assert secret not in out.read_text()


@pytest.mark.asyncio
async def test_session_run_is_recorded_by_the_daemon(base_url: str, tmp_path: Path) -> None:
    try:
        from playwright.async_api import async_playwright

        async with async_playwright() as pw:
            await (await pw.chromium.launch()).close()
    except Exception as exc:  # package or browser binary missing
        pytest.skip(f"Chromium not available: {type(exc).__name__}")

    _register(base_url)
    out = tmp_path / "network.har"
    server = DaemonServer(get_config().daemon_socket_path)
    task = asyncio.create_task(server.run())
    while not server.socket_path.exists():
        await asyncio.sleep(0.05)
    client = DaemonClient(server.socket_path)
    request = {"session": "a", "domain": "local.test", "action": "page", "har_path": str(out)}

    try:
        first = await client.send("execute", request)
        # The session's browser was started by the first request; the header of
        # the second one must still be redacted by provenance.
        second = await client.send("execute", {**request, "headers": {"X-Door": "KNOCK-SECRET"}})
        plain = await client.send("execute", {k: v for k, v in request.items() if k != "har_path"})
    finally:
        await client.send("close_all_sessions", {})
        await client.shutdown()
        await task

    assert first["transport"] == second["transport"] == "workflow", (first, second)
    assert first["har_path"] == second["har_path"] == str(out)
    assert first["har_entries"] >= 3 and second["har_entries"] >= 3
    assert "har_path" not in plain
    assert _Site.doors == [None, "KNOCK-SECRET", None]
    entries = _entries(out)
    assert _paths(entries) == ["/", "/page", "/api/data"] * 2  # the second run appended
    assert _headers(entries[-1]["request"])["x-door"] == REDACTED
    # The first run's cookie lives on in the session and is sent, redacted, by the second.
    assert _headers(entries[3]["request"])["cookie"] == REDACTED
    for secret in SECRETS:
        assert secret not in out.read_text()


def test_cli_passes_har_to_the_daemon_for_a_session_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict] = []
    replies = [{"transport": "workflow", "har_path": "x", "har_entries": 3}, {"results": []}]

    def daemon(method: str, params: dict) -> dict:
        calls.append(params)
        return replies[len(calls) - 1]

    monkeypatch.setattr(cli, "_daemon_call", daemon)
    monkeypatch.chdir(tmp_path)
    args = ["run", "local.test", "page", "--json", "--session", "a", "--har", "network.har"]

    recorded = CliRunner().invoke(cli.app, [*args, "--har-keep-secrets"])
    nothing = CliRunner().invoke(cli.app, args)

    assert recorded.exit_code == 0, recorded.output
    # Absolute, because the daemon has its own working directory.
    assert calls[0]["har_path"] == str((tmp_path / "network.har").resolve())
    assert calls[0]["har_keep_secrets"] is True and calls[1]["har_keep_secrets"] is False
    assert json.loads(recorded.stdout)["har_entries"] == 3
    assert "no request was recorded" not in recorded.output
    assert "no request was recorded" in nothing.output  # e.g. a daemon that did not record
    assert not (tmp_path / "network.har").exists()  # the daemon writes it, not the client


class _FakePage:
    def __init__(self) -> None:
        self.handlers: dict[str, Any] = {}

    def on(self, event: str, handler: Any) -> None:
        self.handlers[event] = handler


class _FakeRequest:
    method = "POST"
    url = "http://local.test/login?next=%2Fhome"
    headers = {"content-type": "application/x-www-form-urlencoded", "x-csrf-token": "CSRF-SECRET"}
    post_data_buffer = b"user=alice&password=PW-SECRET"


def test_page_request_without_a_response_keeps_its_form_body_redacted(tmp_path: Path) -> None:
    recorder = HarRecorder(tmp_path / "n.har")
    page = _FakePage()
    recorder.attach_page(page)

    page.handlers["request"](_FakeRequest())
    page.handlers["request"](type("Data", (_FakeRequest,), {"url": "data:text/plain,hi"})())

    text = recorder.save().read_text()
    (entry,) = json.loads(text)["log"]["entries"]  # the data: URL never reached the network
    assert entry["request"]["url"] == _FakeRequest.url  # untouched: nothing in it was redacted
    assert entry["request"]["postData"]["text"] == "user=alice&password=%5Bredacted%5D"
    assert entry["response"]["status"] == 0
    assert "PW-SECRET" not in text and "CSRF-SECRET" not in text


def test_stored_site_header_is_sent_by_a_workflow_run_but_kept_out_of_the_har(
    base_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stored headers (#48) meet page recording (#51): sent, never written."""
    from site2cli.registry import site_key

    _require_chromium()
    _register(base_url)
    store: dict[tuple[str, str], str] = {}
    keyring = "site2cli.auth.manager.keyring."
    monkeypatch.setattr(keyring + "set_password", lambda s, k, v: store.__setitem__((s, k), v))
    monkeypatch.setattr(keyring + "get_password", lambda s, k: store.get((s, k)))
    AuthManager().store_header(site_key(base_url), "X-Door", "STORED-SECRET")
    out = tmp_path / "network.har"

    async def run() -> dict:
        recorder = HarRecorder(out)
        registry = SiteRegistry(get_config().db_path)
        try:
            return await Router(registry, har=recorder).execute("local.test", "page", {})
        finally:
            recorder.save()
            registry.close()

    result = asyncio.run(run())

    assert result["transport"] == "workflow", result
    assert _Site.doors == ["STORED-SECRET"]  # the header really was sent
    assert "STORED-SECRET" not in out.read_text()
    assert _headers(_entries(out)[2]["request"])["x-door"] == REDACTED


def test_standard_header_given_with_dash_h_is_recorded_on_the_page_path(
    base_url: str, tmp_path: Path
) -> None:
    """#115 on the page-recorded path: same rules as the direct-API tier."""
    _require_chromium()
    _register(base_url)
    out = tmp_path / "network.har"

    async def run() -> dict:
        extra_headers.set(
            {
                "X-Door": "KNOCK-SECRET",
                "Accept-Language": "nl",
                "Referer": f"{base_url}/from?token=QUERY-SECRET&p=1",
            }
        )
        recorder = HarRecorder(out)
        registry = SiteRegistry(get_config().db_path)
        try:
            return await Router(registry, har=recorder).execute("local.test", "page", {})
        finally:
            recorder.save()
            registry.close()

    result = asyncio.run(run())

    assert result["transport"] == "workflow", result
    sent = _headers(_entries(out)[2]["request"])
    assert sent["accept-language"] == "nl" and sent["x-door"] == REDACTED
    assert sent["referer"].endswith("p=1") and "redacted" in sent["referer"]
    for secret in SECRETS:
        assert secret not in out.read_text()
