"""Authenticated content fetching through the real HTTP and CLI paths."""

from __future__ import annotations

import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest
from typer.testing import CliRunner

from site2cli.auth.cookies import CookieManager
from site2cli.cli import app
from site2cli.config import reset_config


@pytest.fixture(autouse=True)
def isolated_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1")
    reset_config()
    yield
    reset_config()


@pytest.fixture
def site():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if "admin=fixture" in self.headers.get("Cookie", ""):
                body = b'<main>PRIVATE CONTENT <a href="/admin/child">Child</a></main>'
            else:
                body = b'<main>Welcome, please sign in <input type="password"></main>'
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://localhost:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def store_cookie() -> None:
    CookieManager().set("localhost", "admin", "fixture", path="/admin")


def test_scrape_uses_stored_cookie_and_warns_for_login(site):
    store_cookie()
    runner = CliRunner()
    authenticated = runner.invoke(app, ["scrape", f"{site}/admin/start", "--format", "text"])
    assert authenticated.exit_code == 0, authenticated.output
    assert "PRIVATE CONTENT" in authenticated.output
    assert "sign in" not in authenticated.output.lower()

    unauthenticated = runner.invoke(app, ["scrape", f"{site}/other", "--format", "text"])
    assert unauthenticated.exit_code == 0, unauthenticated.output
    assert "sign in" in unauthenticated.output.lower()
    assert "warning" in unauthenticated.output.lower()


def test_explicit_cookies_and_headers_take_precedence(site):
    from site2cli.content.converter import fetch_and_convert

    store_cookie()
    url = f"{site}/admin/start"
    for kwargs in (
        {"cookies": {}},
        {"cookies": {"admin": "other"}},
        {"headers": {"Cookie": "admin=other"}},
    ):
        result = fetch_and_convert(url, output_format="text", use_stored_cookies=True, **kwargs)
        assert "sign in" in result["content"].lower()


def test_html_auth_detection_ignores_script_and_comments():
    from site2cli.browser.detectors import detect_auth_html

    url = "https://example.test/page"
    assert not detect_auth_html(url, '<script>"<input type=password>"</script>').detected
    assert not detect_auth_html(url, '<!-- <input type="password"> -->').detected
    assert detect_auth_html(url, "<input TYPE='PASSWORD'>").detected
    assert detect_auth_html("https://example.test/login", "<p>Sign in</p>").detected


def test_stored_cookie_scope_and_redirects():
    from site2cli.auth.content_cookies import configure_stored_cookies

    now = time.time()
    CookieManager().set_all(
        "example.test",
        [
            {"name": "host", "value": "1", "domain": "example.test", "path": "/admin"},
            {"name": "domain", "value": "1", "domain": ".example.test", "path": "/admin"},
            {"name": "secure", "value": "1", "domain": "example.test", "secure": True},
            {"name": "expired", "value": "1", "domain": "example.test", "expires": now - 1},
            {"name": "foreign", "value": "1", "domain": "other.test"},
        ],
    )
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append((str(request.url), request.headers.get("cookie", "")))
        if request.url.path == "/admin/start":
            return httpx.Response(
                302,
                headers={
                    "location": "https://sub.example.test/admin/next",
                    "set-cookie": "dynamic=1; Path=/admin",
                },
            )
        if request.url.path == "/admin/next":
            return httpx.Response(302, headers={"location": "https://elsewhere.test/admin/end"})
        return httpx.Response(200)

    with httpx.Client(transport=httpx.MockTransport(respond), follow_redirects=True) as client:
        configure_stored_cookies(client, "example.test")
        client.get("https://example.test/admin/start")
        client.get("http://example.test/admin/plain")
        client.get("https://example.test/public")

    initial, subdomain, foreign, plain, public = [cookie for _, cookie in requests]
    assert {"host=1", "domain=1", "secure=1"} <= set(initial.split("; "))
    assert "expired=" not in initial and "foreign=" not in initial
    assert subdomain == "domain=1"
    assert foreign == ""
    assert "host=1" in plain and "dynamic=1" in plain and "secure=" not in plain
    assert "host=" not in public and "domain=" not in public and "dynamic=" not in public
    assert "secure=1" in public


@pytest.mark.asyncio
async def test_dotless_host_redirect_does_not_leak_host_only_cookies():
    from site2cli.auth.content_cookies import configure_stored_cookies

    store_cookie()
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request.headers.get("cookie", ""))
        if request.url.host == "localhost":
            return httpx.Response(
                302,
                headers={
                    "location": "http://localhost.local/admin/next",
                    "set-cookie": "dynamic=1; Path=/admin",
                },
            )
        return httpx.Response(200)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), follow_redirects=True
    ) as client:
        configure_stored_cookies(client, "localhost")
        await client.get("http://localhost/admin/start")

    assert requests == ["admin=fixture", ""]


@pytest.mark.asyncio
async def test_extract_uses_stored_cookie(site, monkeypatch):
    from site2cli.extract.extractor import extract

    store_cookie()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fixture")
    response = MagicMock()
    response.content[0].text = '{"ok": true}'
    response.usage.input_tokens = 1
    response.usage.output_tokens = 1
    with patch("anthropic.Anthropic") as client:
        client.return_value.messages.create.return_value = response
        result = await extract(f"{site}/admin/start", prompt="extract")

    assert result.success
    messages = client.return_value.messages.create.call_args.kwargs["messages"]
    assert "PRIVATE CONTENT" in messages[0]["content"]


@pytest.mark.asyncio
async def test_crawl_uses_cookie_for_pages_and_link_discovery(site):
    from site2cli.crawl.crawler import SiteCrawler

    store_cookie()
    crawler = SiteCrawler(
        f"{site}/admin/start", max_depth=1, max_pages=2, respect_robots=False, delay_ms=0
    )
    pages = [page async for page in crawler.crawl()]
    assert len(pages) == 2
    assert all("PRIVATE CONTENT" in page.content for page in pages)


@pytest.mark.asyncio
async def test_monitor_uses_stored_cookie(site, tmp_path: Path):
    from site2cli.models import MonitorWatch
    from site2cli.monitor.watcher import ChangeWatcher
    from site2cli.registry import SiteRegistry

    store_cookie()
    registry = SiteRegistry(tmp_path / "monitor.db")
    watch = MonitorWatch(id="watch", url=f"{site}/admin/start")
    registry.save_monitor_watch(watch)
    await ChangeWatcher(registry).check(watch)

    snapshot = registry.get_latest_snapshot(watch.id)
    assert snapshot is not None
    assert "PRIVATE CONTENT" in snapshot.content_text
