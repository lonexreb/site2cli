"""Issue #49: discover says what it saw and why it dropped it."""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterator

import pytest
from typer.testing import CliRunner

from site2cli.cli import app
from site2cli.config import reset_config
from site2cli.discovery.capture import TrafficCapture
from site2cli.discovery.trace import load_trace, save_trace


@pytest.fixture(autouse=True)
def _isolate_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    reset_config()
    yield
    reset_config()


def _feed(capture: TrafficCapture, requests: list[tuple[str, str | None]]) -> None:
    """Drive the same two decisions the CDP handlers make, without a browser."""
    for url, content_type in requests:
        if capture._note_request(url) and content_type is not None:
            capture._note_response(url, content_type)


def test_capture_counts_requests_by_drop_reason() -> None:
    capture = TrafficCapture("shop.test")
    _feed(
        capture,
        [
            ("http://shop.test/admin/", "text/html"),
            ("http://shop.test/static/app.js", "text/javascript"),
            ("http://shop.test/static/app.css", "text/css"),
            ("http://cdn.other.test/track", "application/json"),
            ("http://shop.test/grid", "Text/HTML; charset=UTF-8"),
            ("http://shop.test/mui/index/render", "application/json"),
            ("http://shop.test/slow", None),  # request with no response yet
        ],
    )
    stats = capture.stats
    assert (stats.seen, stats.static, stats.other_domain, stats.non_api, stats.kept) == (
        7, 2, 1, 2, 1,
    )
    dropped = {(d.url, d.reason, d.content_type) for d in stats.dropped}
    assert ("http://shop.test/grid", "non_api", "Text/HTML; charset=UTF-8") in dropped
    assert ("http://cdn.other.test/track", "other_domain", None) in dropped


def test_dropped_examples_are_capped_per_reason() -> None:
    capture = TrafficCapture("shop.test")
    _feed(capture, [(f"http://shop.test/a{i}.png", None) for i in range(50)])
    _feed(capture, [("http://shop.test/page", "text/html")])
    assert capture.stats.static == 50
    assert len(capture.stats.dropped) == 4  # 3 static examples + the HTML page


def test_discover_reports_counts_and_landing_page_when_nothing_kept(tmp_path: Path) -> None:
    capture = TrafficCapture("shop.test")
    _feed(
        capture,
        [
            ("http://shop.test/admin/", "text/html"),
            ("http://shop.test/static/app.js", "text/javascript"),
            ("http://shop.test/grid", "text/html"),
        ],
    )
    capture.stats.final_url = "http://shop.test/admin/"
    capture.stats.auth_page = "login"
    trace_path = tmp_path / "trace.json"
    save_trace([], trace_path, site_url="http://shop.test", stats=capture.stats)
    assert load_trace(trace_path).stats == capture.stats  # counts survive the trace

    result = CliRunner().invoke(
        app, ["discover", "http://shop.test", "--replay", str(trace_path), "--no-enhance"]
    )
    out = " ".join(result.output.split())
    assert result.exit_code == 1
    assert "Saw 3 requests: 1 static assets, 0 on other domains, 2 non-API" in out
    assert "Landed on a login page: http://shop.test/admin/" in out
    assert "dropped (non-API, text/html): http://shop.test/grid" in out
    assert "may not use XHR" not in out  # the old guess is wrong when requests were seen


def test_discover_keeps_old_message_for_traces_without_stats(tmp_path: Path) -> None:
    trace_path = tmp_path / "trace.json"
    trace_path.write_text("[]", encoding="utf-8")
    result = CliRunner().invoke(app, ["discover", "http://shop.test", "--replay", str(trace_path)])
    assert result.exit_code == 1
    assert "No API traffic captured" in result.output


class _LoginSite(BaseHTTPRequestHandler):
    """A site with no API: everything redirects to a login form."""

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/admin/":
            self.send_response(302)
            self.send_header("Location", "/account")
            self.end_headers()
            return
        if self.path.endswith(".css"):
            body, ctype = "body{}", "text/css"
        else:
            body = (
                "<html><link rel=stylesheet href=/s.css><h1>Welcome back</h1>"
                "<form><input type=password name=p></form></html>"
            )
            ctype = "text/html"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *args: object) -> None:
        pass


@pytest.mark.asyncio
async def test_real_capture_records_login_landing_and_counts() -> None:
    try:
        from playwright.async_api import async_playwright

        async with async_playwright() as pw:
            await (await pw.chromium.launch()).close()
    except Exception as exc:  # package or browser binary missing
        pytest.skip(f"Chromium not available: {type(exc).__name__}")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _LoginSite)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        capture = TrafficCapture("127.0.0.1")
        exchanges = await capture.capture_page_traffic(base + "/admin/", duration_seconds=1)
    finally:
        srv.shutdown()
        srv.server_close()
    stats = capture.stats
    assert exchanges == [] and stats.kept == 0
    assert stats.final_url == base + "/account"
    assert stats.auth_page == "login"
    assert stats.static >= 1 and stats.non_api >= 1
    assert any(d.reason == "non_api" and "text/html" in (d.content_type or "")
               for d in stats.dropped)
