"""What a form submission needs before it is called a success (issue #123).

A local server imitates what a Magento admin did: the session cookie comes
with ``Domain=localhost``, which Python's cookie jar refuses; a POST without
that session is answered 302 to the dashboard and saves nothing; and every
page carries a static error tooltip that only a stylesheet hides.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterator
from urllib.parse import parse_qsl, urlparse

import httpx
import pytest
from typer.testing import CliRunner

from site2cli.cli import app
from site2cli.config import reset_config
from site2cli.content.forms import error_markers, submit_result
from site2cli.registry import site_key

PAGE = "/admin/customer/edit/id/7/"
ACTION = "submit_admin_customer_edit"
SESSION = "sess-4f1b"
# Shown by a stylesheet rule only when the tab really has an error.
TOOLTIP = (
    '<span class="admin__page-nav-item-message _error"><span class="icon"></span>'
    '<span class="tooltip">This tab contains invalid data.</span></span>'
)
ORDER_TOOLTIP = TOOLTIP.replace("This tab", "This order tab")  # not on the form's page
HIDDEN = (
    '<div style="display: none"><p>x<span class="field-error">Template error</span></div>'
    '<div hidden><div><div class="error">Nested template</div></div></div>'
    '<template><div class="message-error">In a template</div></template>'
    '<div class="message-error"> <span></span> </div>'
)


def _edit(flash: str = "") -> str:
    return f"""<html><body>{TOOLTIP}{HIDDEN}{flash}
    <form id="edit_form" method="post" action="/admin/customer/save/">
      <input name="form_key" type="hidden" value="fk-{SESSION}"/>
      <input name="street" value="1 Old Road"/>
    </form></body></html>"""


class _Shop(BaseHTTPRequestHandler):
    cookies: list[tuple[str, str, str | None]] = []  # (method, path, Cookie header)
    saved: list[str] = []

    def _send(self, status: int, body: str = "", **headers: str) -> None:
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=UTF-8")
        self.send_header("Content-Length", str(len(data)))
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        self.wfile.write(data)

    def _seen(self, method: str) -> str:
        path = urlparse(self.path).path
        type(self).cookies.append((method, path, self.headers.get("Cookie")))
        return path

    def do_GET(self) -> None:  # noqa: N802
        path = self._seen("GET")
        mode = self.server.mode  # type: ignore[attr-defined]
        if path == "/admin/order/view/":
            # Not the form's page: the tooltip is new to the run. A flash message
            # is shown once, to the request right after the save.
            first = not any(c[1] == path for c in self.cookies[:-1])
            if mode == "order_then_500" and not first:
                # The check's own GET fails, on an error page that repeats the text.
                error = '<div class="message message-error">Street is required.</div>'
                return self._send(500, f"<html><body>{error}</body></html>")
            flash = '<div class="message message-success">You updated the address.</div>'
            if mode in ("order_invalid", "order_then_500"):
                flash += '<div class="message message-error">Street is required.</div>'
            self._send(200, f"<html><body>{ORDER_TOOLTIP}{flash * first}</body></html>")
        elif path == "/admin/dashboard/":
            self._send(200, "<html><body><h1>Dashboard</h1></body></html>")
        elif path == "/admin/customer/":
            flash = '<div class="message message-success">You saved the customer.</div>'
            self._send(200, f"<html><body>{TOOLTIP}{HIDDEN}{flash}</body></html>")
        else:
            attrs = self.server.cookie_attrs  # type: ignore[attr-defined]
            self._send(200, _edit(), Set_Cookie=f"admin={SESSION}{attrs}; Path=/admin; HttpOnly")

    def do_POST(self) -> None:  # noqa: N802
        self._seen("POST")
        body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
        fields = dict(parse_qsl(body))
        mode = self.server.mode  # type: ignore[attr-defined]
        if mode.startswith("order"):
            self._send(302, Location="/admin/order/view/")
        elif mode == "elsewhere":
            self._send(302, Location=self.server.elsewhere)  # type: ignore[attr-defined]
        elif f"admin={SESSION}" not in (self.headers.get("Cookie") or ""):
            self._send(302, Location="/admin/dashboard/")  # nothing saved, nothing said
        elif mode == "quiet":
            type(self).saved.append(fields["street"])
            self._send(302, Location="/admin/dashboard/")
        else:
            type(self).saved.append(fields["street"])
            self._send(302, Location="/admin/customer/")

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture(autouse=True)
def _isolate_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    reset_config()
    _Shop.cookies.clear()
    _Shop.saved.clear()
    yield
    reset_config()


def _serve() -> Iterator[ThreadingHTTPServer]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Shop)
    srv.mode = "ok"  # type: ignore[attr-defined]
    srv.cookie_attrs = "; Domain=localhost"  # type: ignore[attr-defined]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


server = pytest.fixture(_serve)
other = pytest.fixture(_serve)  # another app on the same host, another port


def _url(srv: ThreadingHTTPServer) -> str:
    # By name, as the real site was reached: Domain=localhost must match the host.
    return f"http://localhost:{srv.server_address[1]}"


def _submit(srv: ThreadingHTTPServer) -> tuple[int, dict]:
    found = CliRunner().invoke(app, ["discover", _url(srv) + PAGE, "--form-submit", "auto"])
    assert found.exit_code == 0, found.output
    _Shop.cookies.clear()
    argv = ["run", site_key(_url(srv)), ACTION, "--json", "id=7", "--submit", "street=2 New Road"]
    result = CliRunner().invoke(app, argv)
    return result.exit_code, json.loads(result.output)


@pytest.mark.parametrize("attrs", ["", "; Domain=localhost"], ids=["host-only", "domain"])
def test_cookie_set_by_the_page_read_is_sent_with_the_post(
    server: ThreadingHTTPServer, attrs: str
) -> None:
    # host-only passes without the fix: the read and the POST share one client.
    # Domain=localhost is what the jar refuses.
    server.cookie_attrs = attrs  # type: ignore[attr-defined]
    code, out = _submit(server)
    post = next(c for c in _Shop.cookies if c[0] == "POST")
    assert post[2] == f"admin={SESSION}"
    assert _Shop.saved == ["2 New Road"]
    assert code == 0 and out["outcome"] == "success", out
    assert out["data"]["landed"]["success_message"] == "You saved the customer."
    assert SESSION not in json.dumps(out)


def test_redirect_away_without_a_success_message_is_not_success(
    server: ThreadingHTTPServer,
) -> None:
    server.cookie_attrs = "; Domain=other.example"  # type: ignore[attr-defined]  # never ours
    code, out = _submit(server)
    assert _Shop.saved == []
    assert code == 1 and out["outcome"] == "unexpected_response", out
    assert out["requires_review"] is True and out["submitted"] is True
    assert "/admin/dashboard/" in out["error"] and out["data"] is None
    assert [m for m, _, _ in _Shop.cookies] == ["GET", "POST", "GET"]  # the write went once


def test_a_save_redirected_away_without_a_message_is_not_confirmed_either(
    server: ThreadingHTTPServer,
) -> None:
    server.mode = "quiet"  # type: ignore[attr-defined]
    code, out = _submit(server)
    assert _Shop.saved == ["2 New Road"]  # it did save: the caller is told to check
    assert code == 1 and out["outcome"] == "unexpected_response" and out["requires_review"]
    assert len([c for c in _Shop.cookies if c[0] == "POST"]) == 1


def test_static_or_hidden_error_markup_does_not_fail_a_save(server: ThreadingHTTPServer) -> None:
    code, out = _submit(server)
    assert _Shop.saved == ["2 New Road"]
    assert code == 0 and out["outcome"] == "success", out


def test_error_text_the_landed_page_shows_on_any_visit_does_not_fail_a_save(
    server: ThreadingHTTPServer,
) -> None:
    # Issue #126: the save lands on another page than the form's, whose static
    # tooltip a stylesheet hides. A plain GET of that page shows it too.
    server.mode = "order"  # type: ignore[attr-defined]
    code, out = _submit(server)
    assert code == 0 and out["outcome"] == "success", out
    assert out["data"]["landed"]["success_message"] == "You updated the address."
    assert [m for m, _, _ in _Shop.cookies].count("POST") == 1  # the check sent no write


def test_error_the_landed_page_shows_only_after_the_submit_still_fails(
    server: ThreadingHTTPServer,
) -> None:
    server.mode = "order_invalid"  # type: ignore[attr-defined]
    code, out = _submit(server)
    assert code == 1 and out["outcome"] == "failed", out
    assert out["error"] == "The page shows an error: Street is required."
    assert [m for m, _, _ in _Shop.cookies].count("POST") == 1


def test_failed_check_of_the_landed_page_does_not_hide_a_real_error(
    server: ThreadingHTTPServer,
) -> None:
    server.mode = "order_then_500"  # type: ignore[attr-defined]
    code, out = _submit(server)
    assert code == 1 and out["outcome"] == "failed", out
    assert "Street is required." in out["error"]


def test_hidden_text_that_only_contains_the_error_text_does_not_hide_it() -> None:
    ok = '<div class="message-success">Saved.</div>'
    landed = {"outcome": "success", "headers": {}, "data": {"text": ""}}
    landed["data"]["text"] = '<i class="error">Required</i><p hidden>Required field help</p>' + ok
    assert submit_result(landed, {})["outcome"] == "failed"
    landed["data"]["text"] = (
        '<i class="error">Required</i><script type="text/x-t">Required field help</script>' + ok
    )
    assert submit_result(landed, {})["outcome"] == "failed"
    landed["data"]["text"] = '<i class="error">Required</i><p hidden> Required </p>' + ok
    assert submit_result(landed, {})["outcome"] == "success"


def test_error_text_repeated_in_a_template_is_static_beside_a_success_message() -> None:
    ok = '<div class="message-success">Saved.</div>'
    template = '<script type="text/x-template"><b class="error">Fix  this tab.</b></script>'
    landed = {"outcome": "success", "headers": {}, "data": {"text": ""}}
    landed["data"]["text"] = '<i class="_error">Fix this tab.</i>' + template + ok
    assert submit_result(landed, {})["outcome"] == "success"
    landed["data"]["text"] = '<i class="_error">Fix this tab.</i>' + template
    assert submit_result(landed, {})["outcome"] == "failed"  # no success element
    landed["data"]["text"] = '<i class="_error">Other.</i>' + template + ok
    assert submit_result(landed, {})["outcome"] == "failed"


def test_error_detection_ignores_hidden_and_empty_elements() -> None:
    assert error_markers(HIDDEN) == []
    # Text after a hidden block is still read.
    assert error_markers(HIDDEN + '<p class="error">Real</p>') == ["Real"]
    # A stylesheet-hidden tooltip cannot be told from a real error by itself...
    assert error_markers(TOOLTIP) == ["This tab contains invalid data."]
    landed = {"outcome": "success", "headers": {}, "data": {"text": TOOLTIP}}
    assert submit_result(landed, {}, before=TOOLTIP)["outcome"] == "failed"
    # ...only an error the form page already had, beside a success message, is passed over.
    ok = '<div class="message-success">Saved.</div>'
    landed["data"] = {"text": TOOLTIP + ok}
    assert submit_result(landed, {}, before=TOOLTIP)["outcome"] == "success"
    assert submit_result(landed, {}, before="")["outcome"] == "failed"
    landed["data"] = {"text": TOOLTIP + ok + '<div class="message-error">New.</div>'}
    assert "New." in submit_result(landed, {}, before=TOOLTIP)["error"]


def test_page_cookie_goes_to_the_exact_site_only(
    server: ThreadingHTTPServer, other: ThreadingHTTPServer
) -> None:
    from site2cli.tiers.direct_api import _own_cookie_hooks

    # A redirect to another port is not followed, and takes no cookie with it.
    server.mode = "elsewhere"  # type: ignore[attr-defined]
    server.elsewhere = _url(other) + "/admin/dashboard/"  # type: ignore[attr-defined]
    code, out = _submit(server)
    assert code == 1 and out["outcome"] != "success"
    assert [(m, c) for m, _, c in _Shop.cookies] == [("GET", None), ("POST", f"admin={SESSION}")]

    # The same client asked for another port, or plain http after https: no cookie.
    _Shop.cookies.clear()
    keep, send = _own_cookie_hooks(_url(server))
    with httpx.Client(event_hooks={"response": [keep], "request": [send]}) as client:
        client.get(_url(server) + PAGE)
        client.get(_url(server) + "/admin/dashboard/")
        client.get(_url(server) + "/other/")  # outside the cookie's Path
        client.get(_url(other) + "/admin/dashboard/")
    assert [c for _, _, c in _Shop.cookies] == [None, f"admin={SESSION}", None, None]

    keep, send = _own_cookie_hooks("https://localhost")
    seen = httpx.Request("GET", "https://localhost/admin/")
    reply = httpx.Response(
        200, headers={"Set-Cookie": "admin=s; Domain=localhost; Path=/admin"}, request=seen
    )
    keep(reply)
    for url, sent in [("https://localhost/admin/x", True), ("http://localhost/admin/x", False)]:
        request = httpx.Request("GET", url)
        send(request)
        assert ("cookie" in request.headers) is sent, url
