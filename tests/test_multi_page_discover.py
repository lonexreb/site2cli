"""One discover run covers several pages of a site, without an LLM (#47)."""

from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterator

import pytest
from typer.testing import CliRunner

from site2cli.cli import _get_registry, app
from site2cli.config import get_config, reset_config
from site2cli.discovery.capture import TrafficCapture
from site2cli.discovery.trace import load_trace
from site2cli.registry import site_key

# Each admin page requests its own grid; "empty" requests nothing.
PAGES = {"orders": "/rest/orders", "customers": "/rest/customers", "empty": None}


@pytest.fixture(autouse=True)
def _isolate_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    reset_config()
    yield
    reset_config()


class _Admin(BaseHTTPRequestHandler):
    requests: list[tuple[str, str]] = []

    def _serve(self) -> None:
        type(self).requests.append((self.command, self.path))
        page = self.path.strip("/").removeprefix("admin/")
        if self.path.startswith("/rest/"):
            status, ctype = 200, "application/json"
            body = json.dumps({"items": [{"id": 1}], "path": self.path})
        elif page in PAGES:
            status, ctype = 200, "text/html"
            grid = PAGES[page]
            script = f"<script>fetch('{grid}')</script>" if grid else ""
            body = f"<html><body><h1>{page}</h1>{script}</body></html>"
        else:
            status, ctype, body = 404, "text/plain", "not found"
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body.encode())

    do_GET = do_POST = do_PUT = do_DELETE = _serve  # noqa: N815

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def base_url() -> Iterator[str]:
    _Admin.requests = []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Admin)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def _require_chromium() -> None:
    async def launch() -> None:
        from playwright.async_api import async_playwright

        async with async_playwright() as pw:
            await (await pw.chromium.launch()).close()

    try:
        asyncio.run(launch())
    except Exception as exc:  # package or browser binary missing
        pytest.skip(f"Chromium not available: {type(exc).__name__}")


def test_one_run_registers_endpoints_of_every_page(base_url: str, tmp_path: Path) -> None:
    _require_chromium()
    get_config().browser.timeout_ms = 2000  # caps the per-page wait; the default is 15 s
    trace = tmp_path / "trace.json"
    pages = [f"{base_url}/admin/{page}/" for page in PAGES]

    result = CliRunner().invoke(
        app, ["discover", *pages, "--no-enhance", "--save-trace", str(trace)]
    )

    assert result.exit_code == 0, result.output
    site = _get_registry().get_site(site_key(base_url))
    paths = {a.endpoint.path_pattern for a in site.actions}
    assert {"/rest/orders", "/rest/customers"} <= paths

    # The run only ever navigated: no request of its own was anything but a GET.
    assert _Admin.requests
    assert {method for method, _ in _Admin.requests} == {"GET"}

    # Per-page statistics say which page contributed nothing.
    visits = {v.url: v for v in load_trace(trace).stats.pages}
    assert [visits[p].kept for p in pages] == [1, 1, 0]
    quiet = [line for line in result.output.splitlines() if "kept nothing" in line]
    assert len(quiet) == 1 and "/admin/empty/" in quiet[0]


def _no_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail(*args: object, **kwargs: object) -> None:
        raise AssertionError("a browser was launched")

    monkeypatch.setattr(TrafficCapture, "capture_page_traffic", fail)


def test_pages_of_different_sites_are_rejected_before_capture(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _no_browser(monkeypatch)
    result = CliRunner().invoke(
        app,
        ["discover", "http://localhost:7780/admin/", "http://localhost:7770/shop/", "--no-enhance"],
    )
    assert result.exit_code == 1
    assert not isinstance(result.exception, AssertionError), result.output
    assert "one site (localhost:7780)" in result.output
    assert "http://localhost:7770/shop/" in result.output
    assert _get_registry().list_sites() == []


def test_action_with_several_pages_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    _no_browser(monkeypatch)
    result = CliRunner().invoke(
        app,
        ["discover", "http://localhost:7780/a", "http://localhost:7780/b", "--action", "search"],
    )
    assert result.exit_code == 1
    assert "single start URL" in result.output
