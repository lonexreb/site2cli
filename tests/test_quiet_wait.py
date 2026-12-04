"""`discover` stops waiting once the page's network has gone quiet (issue #100)."""

from __future__ import annotations

import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Iterator

import pytest
from typer.testing import CliRunner

from site2cli.config import get_config, reset_config

PAGES = {
    "/quick": "['/api/a','/api/b','/api/c'].forEach(u => fetch(u))",
    "/late": "setTimeout(() => fetch('/api/late'), 3000)",
    "/stream": "window.es = new EventSource('/events'); fetch('/api/a')",
    "/slow": "fetch('/api/slow')",
    "/poll": "fetch('/api/hang'); fetch('/api/a')",
    "/busy": "setInterval(() => fetch('/api/a'), 300)",
}


class _Site(BaseHTTPRequestHandler):
    def _send(self, body: bytes, content_type: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.path in PAGES:
            self._send(f"<html><script>{PAGES[self.path]}</script></html>".encode(), "text/html")
        elif self.path == "/events":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            try:
                for _ in range(200):  # stays open for the whole test
                    self.wfile.write(b"data: {}\n\n")
                    self.wfile.flush()
                    time.sleep(0.25)
            except OSError:
                pass
        else:
            if self.path == "/api/slow":
                time.sleep(4)
            if self.path == "/api/hang":  # a long-poll: answers long after the test
                time.sleep(40)
            try:
                self._send(b'{"ok": true, "items": [1]}', "application/json")
            except OSError:
                pass

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def base_url() -> Iterator[str]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Site)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


@pytest.fixture(autouse=True)
def _config(tmp_path, monkeypatch) -> Iterator[None]:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    reset_config()
    yield
    reset_config()


async def _capture(url: str, **kwargs):
    try:
        from playwright.async_api import async_playwright

        async with async_playwright() as pw:
            await (await pw.chromium.launch()).close()
    except Exception as exc:  # package or browser binary missing
        pytest.skip(f"Chromium not available: {type(exc).__name__}")
    from site2cli.discovery.capture import TrafficCapture

    capture = TrafficCapture("127.0.0.1")
    exchanges = await capture.capture_page_traffic(url, duration_seconds=15, **kwargs)
    return {e.request.url.rsplit("/", 1)[-1] for e in exchanges}, capture.stats.pages[0]


@pytest.mark.asyncio
async def test_page_whose_calls_finish_at_once_is_not_waited_on_for_15s(base_url: str) -> None:
    started = time.monotonic()
    names, visit = await _capture(base_url + "/quick")
    assert time.monotonic() - started < 8  # browser start included; was 16 s
    assert {"a", "b", "c"} <= names
    assert visit.wait_stopped == "quiet"
    assert 2.5 < visit.waited_seconds < 6  # the default minimum is 3 s


@pytest.mark.asyncio
async def test_call_fired_3s_after_load_is_captured_with_the_defaults(base_url: str) -> None:
    names, visit = await _capture(base_url + "/late")
    assert "late" in names
    assert visit.wait_stopped == "quiet" and visit.waited_seconds < 10


@pytest.mark.asyncio
async def test_call_later_than_the_minimum_wait_is_missed(base_url: str) -> None:
    """The documented limit: nothing waits for a timer the capture cannot see."""
    get_config().capture_wait.min_seconds = 0.5
    get_config().capture_wait.quiet_seconds = 0.5
    names, visit = await _capture(base_url + "/late")
    assert "late" not in names and visit.wait_stopped == "quiet"


@pytest.mark.asyncio
async def test_open_event_stream_does_not_hold_the_wait_to_the_maximum(base_url: str) -> None:
    # The navigation itself still waits out this timeout on such a page (it asks
    # for network idle); only the wait after it is under test here.
    get_config().browser.timeout_ms = 8000
    names, visit = await _capture(base_url + "/stream")
    assert "events" in names
    assert visit.wait_stopped == "quiet" and visit.waited_seconds < 6


@pytest.mark.asyncio
async def test_slow_response_in_flight_is_waited_for(base_url: str) -> None:
    get_config().capture_wait.min_seconds = 1.0
    get_config().capture_wait.quiet_seconds = 0.5
    names, visit = await _capture(base_url + "/slow")
    assert "slow" in names
    assert visit.wait_stopped == "quiet"


@pytest.mark.asyncio
async def test_long_poll_stops_holding_the_wait_after_the_threshold(base_url: str) -> None:
    get_config().browser.timeout_ms = 8000  # see the event-stream test
    get_config().capture_wait.long_request_seconds = 4.0
    _, visit = await _capture(base_url + "/poll")
    assert visit.wait_stopped == "quiet" and visit.waited_seconds < 6


@pytest.mark.asyncio
async def test_page_that_never_goes_quiet_stops_at_the_maximum(base_url: str) -> None:
    get_config().browser.timeout_ms = 4000  # caps the maximum
    _, visit = await _capture(base_url + "/busy")
    assert visit.wait_stopped == "max" and 3.5 < visit.waited_seconds < 7


@pytest.mark.asyncio
async def test_fixed_wait_sets_minimum_and_maximum(base_url: str) -> None:
    names, visit = await _capture(base_url + "/late", fixed_wait=1)
    assert visit.wait_stopped == "fixed" and 0.9 < visit.waited_seconds < 2.5
    assert "late" not in names
    names, visit = await _capture(base_url + "/quick", fixed_wait=5)
    assert visit.wait_stopped == "fixed" and 4.9 < visit.waited_seconds < 7


@pytest.mark.asyncio
async def test_discover_wait_option_and_output(base_url: str, monkeypatch) -> None:
    import asyncio

    await _capture(base_url + "/quick", fixed_wait=0)  # skips when Chromium is absent
    from site2cli.cli import app

    monkeypatch.setenv("COLUMNS", "200")
    runner = CliRunner()

    def discover(*args: str):
        return runner.invoke(app, ["discover", *args, "--no-enhance"])

    started = time.monotonic()
    one = await asyncio.to_thread(discover, base_url + "/quick", "--wait", "1")
    assert one.exit_code == 0, one.output
    assert time.monotonic() - started < 6
    assert "Waited the maximum" not in one.output

    two = await asyncio.to_thread(
        discover, base_url + "/quick", base_url + "/late", "--wait", "1"
    )
    assert two.exit_code == 0, two.output
    assert two.output.count("(waited 1.0s, fixed)") == 2

    get_config().browser.timeout_ms = 4000
    busy = await asyncio.to_thread(discover, base_url + "/busy")
    assert busy.exit_code == 0, busy.output
    assert "Waited the maximum 4s" in busy.output
