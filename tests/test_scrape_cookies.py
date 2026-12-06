"""`scrape` sends the site's stored cookies and does not pass a login page off as the page (#45).

Two local servers stand in for a logged-in admin site and for another app on
the same host. No real site is contacted.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from typer.testing import CliRunner

from site2cli.auth.cookies import CookieManager
from site2cli.cli import app
from site2cli.config import reset_config

LOGIN = (
    "<html><body><h1>Welcome, please sign in</h1><form method='post'>"
    "<input name='username'><input type='password' name='password'></form></body></html>"
)
REVIEWS = "<html><body><main><h1>Reviews</h1><p>Pending review 4711</p></main></body></html>"


class _Site(ThreadingHTTPServer):
    other_port = 0

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.cookies_seen: list[str] = []


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        self.server.cookies_seen.append(self.headers.get("Cookie", ""))
        if self.path == "/admin/elsewhere":
            self.send_response(302)
            self.send_header("Location", f"http://localhost:{self.server.other_port}/admin/")
            self.end_headers()
            return
        logged_in = "admin=s3cret" in self.headers.get("Cookie", "")
        body = (REVIEWS if logged_in else LOGIN).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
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
def sites() -> Iterator[tuple[_Site, _Site]]:
    pair = (_Site(), _Site())
    pair[0].other_port = pair[1].server_address[1]
    for server in pair:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    yield pair
    for server in pair:
        server.shutdown()
        server.server_close()


def _url(site: _Site, path: str) -> str:
    return f"http://localhost:{site.server_address[1]}{path}"


def _scrape(url: str):
    return CliRunner().invoke(app, ["scrape", url, "--format", "text"])


def test_scrape_sends_the_stored_cookie_and_returns_the_logged_in_page(sites):
    site, _ = sites
    CookieManager().set("localhost", "admin", "s3cret", path="/admin")

    result = _scrape(_url(site, "/admin/review/product/"))

    assert result.exit_code == 0, result.output
    assert "Pending review 4711" in result.output
    assert "sign in" not in result.output
    assert site.cookies_seen == ["admin=s3cret"]


def test_login_page_is_not_a_successful_scrape(sites):
    site, _ = sites

    result = _scrape(_url(site, "/admin/review/product/"))

    assert result.exit_code == 1
    assert "login page" in result.output
    assert "cookies set" in result.output  # says what to do about it


def test_cookie_respects_its_path(sites):
    site, _ = sites
    CookieManager().set("localhost", "admin", "s3cret", path="/admin")

    result = _scrape(_url(site, "/shop/"))

    assert site.cookies_seen == [""]
    assert result.exit_code == 1


def test_cookie_of_another_host_is_not_sent(sites):
    site, _ = sites
    CookieManager().set("example.test", "admin", "s3cret", path="/")

    _scrape(_url(site, "/admin/"))

    assert site.cookies_seen == [""]


def test_redirect_to_another_port_does_not_carry_the_cookie(sites):
    site, other = sites
    CookieManager().set("localhost", "admin", "s3cret", path="/admin")

    result = _scrape(_url(site, "/admin/elsewhere"))

    assert site.cookies_seen == ["admin=s3cret"]
    assert other.cookies_seen == [""]
    assert result.exit_code == 1  # the other app answered with its login page


def test_https_to_http_hop_loses_the_site_scope():
    from site2cli.content.converter import _same_site_hop
    from site2cli.registry import site_key

    assert _same_site_hop("https://example.test/a", "https://example.test/b", site_key)
    assert _same_site_hop("http://example.test/a", "https://example.test/a", site_key)
    assert not _same_site_hop("https://example.test/a", "http://example.test/a", site_key)
    assert not _same_site_hop("https://example.test/a", "https://example.test:8443/a", site_key)


def test_password_text_in_a_comment_or_script_is_not_a_login_page():
    from site2cli.content.converter import _has_password_input

    assert _has_password_input('<form><input TYPE="Password" name="p"></form>')
    assert not _has_password_input('<!-- <input type="password"> --><p>docs</p>')
    assert not _has_password_input("<script>var t = '<input type=password>';</script>")
    assert not _has_password_input('<input type="text" name="password">')

