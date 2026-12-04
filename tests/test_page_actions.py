"""A plain HTML page as a runnable action: `discover <url> --page` (issue #110).

The pages are served by a real local HTTP server and driven through the CLI.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterator
from urllib.parse import urlparse

import pytest
from typer.testing import CliRunner

from site2cli.auth.manager import AuthManager
from site2cli.cli import _get_registry, app
from site2cli.config import reset_config
from site2cli.content.pages import MAX_TEXT_CHARS
from site2cli.discovery.trace import save_trace
from site2cli.generators.test_gen import generate_test_code
from site2cli.models import (
    CapturedExchange,
    CapturedRequest,
    CapturedResponse,
    SiteAction,
    Tier,
    Transport,
)
from site2cli.registry import site_key

LOGIN = (
    "<html><head><title>Sign in</title></head><body><form>"
    '<input name="user"><input type="password" name="pw"></form></body></html>'
)
PAGE = "/admin/customer/"
ACTION = "get_admin_customer"
LOGIN_HEADER = ["-H", "X-Login: yes"]


def _page(title: str, body: str) -> str:
    return (
        f"<html><head><title>{title}</title><script>var grid = 1;</script></head><body>"
        '<nav><a href="/admin/sales/">Sales</a></nav>'
        f"<main><h1>Customers</h1><p>{body}</p>"
        '<a href="new/">Add  New\n Customer</a> <a href="#top">Top</a>'
        '<a href="https://elsewhere.example/help">Help</a></main>'
        "</body></html>"
    )


class _Admin(BaseHTTPRequestHandler):
    """Pages need the session cookie or the login header; otherwise a 200 login form."""

    accepts: list[str] = []

    def do_GET(self) -> None:  # noqa: N802
        type(self).accepts.append(self.headers.get("Accept", ""))
        url = urlparse(self.path)
        logged_in = "sid=ok" in self.headers.get("Cookie", "") or self.headers.get("X-Login")
        ctype = "text/html; charset=UTF-8"
        mode = self.server.mode  # type: ignore[attr-defined]
        if url.path == "/api/orders":
            body, ctype = json.dumps({"items": [{"id": 1}]}), "application/json"
        elif not logged_in:
            body = LOGIN
        elif mode == "empty":
            body = ""
        elif url.path == "/long/":
            body = _page("Long", "word " * MAX_TEXT_CHARS)
        elif url.path.startswith("/edit/id/"):
            body = _page("Edit", f"Editing customer {url.path.split('/')[3]}")
        else:
            title = "Customers (71)" if mode == "retitled" else "Customers / Admin"
            body = _page(title, f"70 records found. query=[{url.query}]")
        data = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture(autouse=True)
def _isolate_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    reset_config()
    yield
    reset_config()


@pytest.fixture
def server() -> Iterator[ThreadingHTTPServer]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Admin)
    srv.mode = "page"  # type: ignore[attr-defined]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def base_url(server: ThreadingHTTPServer) -> str:
    return f"http://127.0.0.1:{server.server_address[1]}"


def _discover(base_url: str, *extra: str, path: str = PAGE) -> object:
    return CliRunner().invoke(app, ["discover", base_url + path, "--page", *extra])


def _run(base_url: str, *args: str, action: str = ACTION) -> tuple[int, dict]:
    result = CliRunner().invoke(app, ["run", site_key(base_url), action, "--json", *args])
    return result.exit_code, json.loads(result.output)


def _only_action(base_url: str) -> SiteAction:
    site = _get_registry().get_site(site_key(base_url))
    assert site is not None
    (action,) = site.actions
    return action


def test_page_without_a_table_registers_and_run_returns_title_text_links(base_url: str) -> None:
    # The same page cannot be a table action: it has no table (and the message reads right).
    refused = CliRunner().invoke(
        app, ["discover", base_url + PAGE, "--table", "auto", *LOGIN_HEADER]
    )
    assert refused.exit_code == 1 and "Page has no table (0 table(s) found)" in refused.output

    result = _discover(base_url, *LOGIN_HEADER)
    assert result.exit_code == 0, result.output
    action = _only_action(base_url)
    assert (action.name, action.tier, action.transport) == (
        ACTION,
        Tier.API,
        Transport.HTTP_CANDIDATE,
    )
    assert action.endpoint is not None and action.endpoint.html_table is None
    assert action.endpoint.html_page == {"title": "Customers / Admin"}

    code, out = _run(base_url, *LOGIN_HEADER)
    assert code == 0
    assert out["outcome"] == "success" and out["transport"] == "http"
    assert out["data"] == {
        "title": "Customers / Admin",
        "url": base_url + PAGE,
        # Main content only: no nav, no script; spaces collapsed, blank lines dropped.
        "text": "Customers\n70 records found. query=[]\nAdd New\nCustomer TopHelp",
        # Same-site only, absolute, without the page's own #fragment link.
        "links": [
            {"text": "Sales", "href": base_url + "/admin/sales/"},
            {"text": "Add New Customer", "href": base_url + PAGE + "new/"},
        ],
    }
    assert _only_action(base_url).transport is Transport.HTTP_VERIFIED


def test_page_run_is_an_html_navigation_in_the_har(base_url: str, tmp_path: Path) -> None:
    assert _discover(base_url, *LOGIN_HEADER).exit_code == 0
    _Admin.accepts.clear()
    har = tmp_path / "network.har"
    code, out = _run(base_url, *LOGIN_HEADER, "--har", str(har))
    assert code == 0 and out["har_entries"] == 1
    assert _Admin.accepts and all(a.startswith("text/html") for a in _Admin.accepts)

    (entry,) = json.loads(har.read_text())["log"]["entries"]
    sent = {h["name"].lower(): h["value"] for h in entry["request"]["headers"]}
    assert entry["request"]["method"] == "GET" and entry["request"]["url"] == base_url + PAGE
    assert sent["accept"].startswith("text/html")
    assert "text/html" in entry["response"]["content"]["mimeType"]


def test_stored_cookie_and_unknown_query_argument_reach_the_page(base_url: str) -> None:
    AuthManager().store_cookies(
        site_key(base_url),
        [{"name": "sid", "value": "ok", "domain": "127.0.0.1", "path": "/"}],
    )
    assert _discover(base_url).exit_code == 0  # no --header: the stored cookie logs in

    code, out = _run(base_url, "status=canceled")  # not seen at discovery: forwarded
    assert code == 0
    assert "query=[status=canceled]" in out["data"]["text"]
    assert out["data"]["url"] == base_url + PAGE + "?status=canceled"


def test_logged_out_page_is_auth_required_and_registers_nothing(base_url: str) -> None:
    result = _discover(base_url)  # logged out at discovery
    assert result.exit_code == 1 and "auth_required" in result.output
    assert _get_registry().get_site(site_key(base_url)) is None

    assert _discover(base_url, *LOGIN_HEADER).exit_code == 0
    code, out = _run(base_url)  # logged out at run time: a 200 login page
    assert code == 1
    assert out["outcome"] == "auth_required"
    assert out["data"] is None and "url" not in out


def test_empty_body_is_unexpected_response(server: ThreadingHTTPServer, base_url: str) -> None:
    assert _discover(base_url, *LOGIN_HEADER).exit_code == 0
    server.mode = "empty"  # type: ignore[attr-defined]
    code, out = _run(base_url, *LOGIN_HEADER)
    assert code == 1
    assert out["outcome"] == "unexpected_response" and "empty" in out["error"]


def test_changed_title_is_reported_not_failed(server: ThreadingHTTPServer, base_url: str) -> None:
    assert _discover(base_url, *LOGIN_HEADER).exit_code == 0
    code, out = _run(base_url, *LOGIN_HEADER)
    assert code == 0 and "title_changed" not in out["data"]

    server.mode = "retitled"  # type: ignore[attr-defined]
    code, out = _run(base_url, *LOGIN_HEADER)
    assert code == 0 and out["outcome"] == "success"
    assert out["data"]["title"] == "Customers (71)" and out["data"]["title_changed"] is True


def test_id_in_the_path_becomes_a_path_parameter(base_url: str) -> None:
    assert _discover(base_url, *LOGIN_HEADER, path="/edit/id/7/").exit_code == 0
    action = _only_action(base_url)
    assert action.endpoint is not None and action.endpoint.path_pattern == "/edit/id/{id}/"

    code, out = _run(base_url, "id=9", *LOGIN_HEADER, action=action.name)
    assert code == 0
    assert "Editing customer 9" in out["data"]["text"]
    assert out["data"]["url"] == base_url + "/edit/id/9/"


def test_text_is_bounded_and_says_so(base_url: str) -> None:
    assert _discover(base_url, *LOGIN_HEADER, path="/long/").exit_code == 0
    code, out = _run(base_url, *LOGIN_HEADER, action=_only_action(base_url).name)
    assert code == 0
    assert len(out["data"]["text"]) == MAX_TEXT_CHARS and out["data"]["truncated"] is True

    assert _discover(base_url, *LOGIN_HEADER).exit_code == 0  # a short page is not marked
    assert "truncated" not in _run(base_url, *LOGIN_HEADER)[1]["data"]


@pytest.mark.parametrize(
    ("flags", "message"),
    [
        (["--table", "auto"], "--page and --table cannot be combined"),
        (["--webmcp"], "--webmcp needs a fresh capture browser"),
        (["--interactive"], "--page fetches the page over HTTP"),
    ],
)
def test_page_is_refused_with_the_flags_table_is_refused_with(
    base_url: str, flags: list[str], message: str
) -> None:
    result = _discover(base_url, *LOGIN_HEADER, *flags)
    assert result.exit_code == 2 and message in result.output
    assert _get_registry().get_site(site_key(base_url)) is None


def test_page_action_survives_rediscovery_and_skips_generated_client_and_tests(
    base_url: str, tmp_path: Path
) -> None:
    assert _discover(base_url, *LOGIN_HEADER).exit_code == 0
    assert _run(base_url, *LOGIN_HEADER)[0] == 0  # one success on record

    trace = save_trace(
        [
            CapturedExchange(
                request=CapturedRequest(method="GET", url=base_url + "/api/orders"),
                response=CapturedResponse(
                    status=200, body='{"items": [{"id": 1}]}', content_type="application/json"
                ),
            )
        ],
        tmp_path / "orders.json",
    )
    result = CliRunner().invoke(
        app, ["discover", base_url + "/admin/", "--replay", str(trace), "--no-enhance"]
    )
    assert result.exit_code == 0, result.output
    assert "not seen" not in result.output  # a page action is never in captured traffic

    site = _get_registry().get_site(site_key(base_url))
    assert site is not None and site.client_module_path
    actions = {a.name: a for a in site.actions}
    assert set(actions) == {ACTION, "get_api_orders"}
    page = actions[ACTION]
    assert page.endpoint is not None and page.endpoint.html_page == {"title": "Customers / Admin"}
    assert (page.success_count, page.transport) == (1, Transport.HTTP_VERIFIED)
    # The generated client has a method for the page and would json()-decode it.
    assert f"def {ACTION}(" in Path(site.client_module_path).read_text()

    code, out = _run(base_url, *LOGIN_HEADER)
    assert code == 0
    assert out["transport"] == "http" and out["data"]["title"] == "Customers / Admin"

    # Generated tests call the JSON action live, the page action never.
    tests = generate_test_code(site, Path(site.client_module_path), tmp_path / "test_gen.py")
    assert "def test_get_api_orders(client)" in tests
    assert f"def test_{ACTION}(client)" not in tests

    # Re-registering the page keeps its counters.
    assert _discover(base_url, *LOGIN_HEADER).exit_code == 0
    assert {a.name: a.success_count for a in _get_registry().get_site(site_key(base_url)).actions}[
        ACTION
    ] == 2
