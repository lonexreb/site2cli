"""Submitting a form as an opt-in action (`discover --form-submit`, `run --submit`).

Everything runs against a local HTTP server that records each request it gets,
so "nothing was sent" and "sent exactly once" are read off the server, not
inferred. The form key changes on every page load, as a real CSRF token may.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterator
from urllib.parse import parse_qsl, urlparse

import pytest
from typer.testing import CliRunner

from site2cli.cli import _get_registry, app
from site2cli.config import reset_config
from site2cli.models import EndpointInfo, SiteAction, Tier, Transport
from site2cli.outcome import is_replay_safe
from site2cli.registry import site_key

PASSWORD = "hunter2-current"
API_KEY = "sk-live-0001"
PAGE = "/admin/review/edit/id/353/"
ACTION = "submit_admin_review_edit"
LOGIN_HEADER = ["-H", "X-Login: yes"]

LOGIN = (
    '<html><body><form action="/admin/" method="post" id="login-form">'
    '<input name="form_key" type="hidden" value="k-login"/><input name="login[username]"/>'
    '<input name="login[password]" type="password"/></form></body></html>'
)
SAVED = '<html><body><div class="message message-success">You saved it.</div></body></html>'


def _edit(key: str, error: str = "") -> str:
    return f"""<html><body>
    <form action="#" id="form-search"><input type="text" name="query"/></form>
    {error}
    <div class="message-error" style="display: none">template</div>
    <form id="edit_form" method="post" action="/admin/review/save/id/353/">
      <input name="form_key" type="hidden" value="{key}" />
      <input name="product_id" type="hidden" value="1210"/>
      <label for="nickname">Nickname</label>
      <input id="nickname" name="nickname" value="Hannah Lim" type="text"/>
      <select name="status_id"><option value="1">Approved</option>
        <option value="2" selected>Pending</option></select>
      <label>Notify <input type="checkbox" name="notify" value="1" checked></label>
      <input name="legacy_ref" value="L-9" disabled>
      <textarea name="detail">Too thin &amp; small.</textarea>
      <button type="submit" name="save">Save</button>
    </form></body></html>"""


def _account(key: str) -> str:
    return f"""<html><body><form id="account" action="/admin/account/save/" method="post">
      <input type="hidden" name="form_key" value="{key}"/>
      <label for="email">Email</label><input id="email" name="email" value="a@example.com"/>
      <input name="current" type="password" value="{PASSWORD}"/>
      <input name="api_key" value="{API_KEY}"/>
    </form></body></html>"""


class _Admin(BaseHTTPRequestHandler):
    """Pages need the login header; otherwise a 200 login form."""

    requests: list[tuple[str, str]] = []  # (method, path) of everything received
    posts: list[dict] = []
    keys: list[str] = []  # every form key handed out, newest last

    def _send(self, status: int, body: str = "", **headers: str) -> None:
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=UTF-8")
        self.send_header("Content-Length", str(len(data)))
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        self.wfile.write(data)

    def _key(self) -> str:
        type(self).keys.append(f"fk-{len(self.keys) + 1}-Zq9")
        return self.keys[-1]

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        type(self).requests.append(("GET", path))
        if not self.headers.get("X-Login") or path == "/admin/login/":
            self._send(200, LOGIN)
        elif path == "/admin/account/":
            self._send(200, _account(self._key()))
        elif path == "/admin/review/":
            self._send(200, SAVED)
        elif path == "/admin/review/rejected/":
            self._send(200, _edit(self._key(), '<ul class="errorlist"><li>Bad status.</li></ul>'))
        else:
            self._send(200, _edit(self._key()))

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        type(self).requests.append(("POST", path))
        body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
        type(self).posts.append(
            {
                "path": path,
                "fields": parse_qsl(body, keep_blank_values=True),
                "type": self.headers.get("Content-Type"),
                "referer": self.headers.get("Referer"),
            }
        )
        mode = self.server.mode  # type: ignore[attr-defined]
        if mode == "rate_limited":
            self._send(429, "slow down", Retry_After="0")
        elif mode == "error":
            self._send(
                200, _edit(self._key(), '<div class="message message-error">Bad nickname.</div>')
            )
        elif mode == "error_after_redirect":
            self._send(302, Location="/admin/review/rejected/")
        elif mode == "login":
            self._send(302, Location="/admin/login/")
        else:
            self._send(302, Location="/admin/review/")

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture(autouse=True)
def _isolate_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    reset_config()
    for log in (_Admin.requests, _Admin.posts, _Admin.keys):
        log.clear()
    yield
    reset_config()


@pytest.fixture
def server() -> Iterator[ThreadingHTTPServer]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Admin)
    srv.mode = "ok"  # type: ignore[attr-defined]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def base_url(server: ThreadingHTTPServer) -> str:
    return f"http://127.0.0.1:{server.server_address[1]}"


def _discover(base_url: str, flag: str = "--form-submit", page: str = PAGE, form: str = "auto"):
    return CliRunner().invoke(app, ["discover", base_url + page, flag, form, *LOGIN_HEADER])


def _registered(base_url: str, **kwargs: str) -> SiteAction:
    found = _discover(base_url, **kwargs)
    assert found.exit_code == 0, found.output
    _Admin.requests.clear()
    site = _get_registry().get_site(site_key(base_url))
    assert site is not None
    return site.actions[-1]


def _run(base_url: str, *args: str, action: str = ACTION, login: bool = True) -> tuple[int, dict]:
    argv = ["run", site_key(base_url), action, "--json", "id=353", *args]
    result = CliRunner().invoke(app, argv + (LOGIN_HEADER if login else []))
    return result.exit_code, json.loads(result.output)


def _stored(tmp_path: Path) -> str:
    return "".join(
        p.read_bytes().decode("utf-8", "replace") for p in tmp_path.rglob("*") if p.is_file()
    )


def test_registration_is_explicit_and_only_reads(base_url: str, tmp_path: Path) -> None:
    # --form alone registers the read action and nothing that can submit.
    assert _discover(base_url, flag="--form").exit_code == 0
    site = _get_registry().get_site(site_key(base_url))
    assert [a.endpoint.html_form_submit for a in site.actions] == [None]
    assert [a.endpoint.method for a in site.actions] == ["GET"]

    found = _discover(base_url)
    assert found.exit_code == 0, found.output
    assert "--submit" in found.output and "Nothing was submitted" in found.output
    assert {method for method, _ in _Admin.requests} == {"GET"}  # discovery never posts

    action = _get_registry().get_site(site_key(base_url)).actions[-1]
    endpoint = action.endpoint
    assert (action.name, action.tier, endpoint.method) == (ACTION, Tier.API, "POST")
    assert endpoint.html_form is None and endpoint.html_form_submit["fields"] == [
        "product_id",
        "nickname",
        "status_id",
        "notify",
        "legacy_ref",
        "detail",
    ]
    # Arguments: the page's own, then the fields a caller may set. No secret
    # field, no disabled one, and never a value.
    assert [(p.name, p.location, p.example) for p in endpoint.parameters] == [
        ("id", "path", "353"),
        ("product_id", "body", None),
        ("nickname", "body", None),
        ("status_id", "body", None),
        ("notify", "body", None),
        ("detail", "body", None),
    ]
    assert not is_replay_safe(endpoint)
    for key in _Admin.keys:
        assert key not in found.output + _stored(tmp_path)


def test_a_form_submission_is_a_write_whatever_its_method() -> None:
    search = EndpointInfo(method="GET", path_pattern="/search", html_form_submit={"fields": ["q"]})
    assert not is_replay_safe(search)
    assert is_replay_safe(EndpointInfo(method="GET", path_pattern="/search"))


def test_without_submit_flag_nothing_is_sent(base_url: str) -> None:
    _registered(base_url)
    code, out = _run(base_url, "nickname=Changed")
    assert code == 1 and out["outcome"] == "failed"
    assert out["confirmation_required"] is True and out["dispatched"] is False
    assert "--submit" in out["error"]
    assert _Admin.requests == []  # not even the page was read


def test_submit_sends_fresh_hidden_fields_and_the_arguments(base_url: str) -> None:
    _registered(base_url)
    code, out = _run(base_url, "--submit", "nickname=Hannah L.", "status_id=1", "notify=")
    assert code == 0, out
    assert _Admin.requests == [
        ("GET", PAGE),
        ("POST", "/admin/review/save/id/353/"),
        ("GET", "/admin/review/"),
    ]
    (post,) = _Admin.posts
    assert post["type"] == "application/x-www-form-urlencoded"
    assert post["referer"] == base_url + PAGE
    # The key of this run's page load, not the one discovery saw.
    assert len(_Admin.keys) == 2
    assert sorted(post["fields"]) == sorted(
        [
            ("form_key", _Admin.keys[-1]),
            ("product_id", "1210"),
            ("detail", "Too thin & small."),
            ("nickname", "Hannah L."),
            ("status_id", "1"),
        ]
    )
    assert out["submitted"] is True
    assert out["data"] == {
        "submitted": {
            "method": "POST",
            "action": "/admin/review/save/id/353/",
            "fields": ["product_id", "detail", "nickname", "status_id"],
        },
        "landed": {
            "status_code": 200,
            "path": "/admin/review/",
            "form_returned": False,
            "success_message": "You saved it.",
        },
    }
    assert _Admin.keys[-1] not in json.dumps(out)


def test_unknown_or_unoffered_arguments_are_rejected_before_the_submission(
    base_url: str,
) -> None:
    _registered(base_url)
    for bad in ("nickname2=x", "form_key=mine", "legacy_ref=L-10"):
        code, out = _run(base_url, "--submit", bad)
        assert code == 1 and out["invalid_arguments"] is True, bad
        assert "Unknown argument" in out["error"] and "nickname" in out["error"]
        assert _Admin.requests == [], bad  # nothing at all was sent
    # A value the select does not offer is known only once the page is read.
    code, out = _run(base_url, "--submit", "status_id=9")
    assert code == 1 and out["invalid_arguments"] is True and out["submitted"] is False
    assert "The form offers: 1, 2" in out["error"]
    assert _Admin.requests == [("GET", PAGE)] and _Admin.posts == []


def test_submission_is_sent_once_and_never_retried_promoted_or_handed_on(
    base_url: str, server: ThreadingHTTPServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    browser_calls: list[str] = []

    async def browser(self: object, url: str, goal: str, params: dict) -> dict:
        browser_calls.append(goal)
        return {"outcome": "success", "data": {}}

    monkeypatch.setattr("site2cli.router.BrowserExplorer.execute_action", browser)
    _registered(base_url)

    server.mode = "rate_limited"  # type: ignore[attr-defined]
    code, out = _run(base_url, "--submit")
    assert code == 1 and out["outcome"] == "rate_limited"
    assert [m for m, _ in _Admin.requests] == ["GET", "POST"]  # Retry-After: 0 was not taken up

    # Logged out: the page read is refused. No browser takes over the write.
    _Admin.requests.clear()
    code, out = _run(base_url, "--submit", login=False)
    assert code == 1 and out["outcome"] == "auth_required" and out["submitted"] is False
    assert _Admin.requests == [("GET", PAGE)]
    assert browser_calls == []

    server.mode = "ok"  # type: ignore[attr-defined]
    for _ in range(6):  # more consecutive successes than any promotion asks for
        assert _run(base_url, "--submit")[0] == 0
    action = _get_registry().get_site(site_key(base_url)).actions[-1]
    assert action.success_count == 6
    assert (action.tier, action.transport, action.workflow_id) == (
        Tier.API,
        Transport.HTTP_CANDIDATE,
        None,
    )
    assert len(_Admin.posts) == 7  # one per confirmed run, none extra


def test_secret_fields_are_sent_but_never_stored_printed_or_in_the_har(
    base_url: str, tmp_path: Path
) -> None:
    found = _discover(base_url, page="/admin/account/", form="account")
    assert found.exit_code == 0, found.output
    action = _get_registry().get_site(site_key(base_url)).actions[-1]
    assert [p.name for p in action.endpoint.parameters] == ["email"]

    # A password field cannot be given on the command line.
    code, out = _run(base_url, "--submit", "current=other", action=action.name)
    assert code == 1 and out["invalid_arguments"] is True and _Admin.posts == []

    har = tmp_path / "out" / "run.har"
    har.parent.mkdir()
    run = CliRunner().invoke(
        app,
        ["run", site_key(base_url), action.name, "--json", "--submit", "email=b@example.com"]
        + ["--har", str(har)]
        + LOGIN_HEADER,
    )
    assert run.exit_code == 0, run.output
    # The server got the form as a browser would send it...
    assert dict(_Admin.posts[-1]["fields"]) == {
        "form_key": _Admin.keys[-1],
        "email": "b@example.com",
        "current": PASSWORD,
        "api_key": API_KEY,
    }
    assert json.loads(run.output)["data"]["submitted"]["fields"] == ["email"]
    # ...and none of it was kept. The HAR does hold the POST, redacted.
    entries = json.loads(har.read_text())["log"]["entries"]
    posted = next(e for e in entries if e["request"]["method"] == "POST")
    assert "email=b%40example.com" in posted["request"]["postData"]["text"]
    assert "current=%5Bredacted%5D" in posted["request"]["postData"]["text"]
    everything = found.output + run.output + _stored(tmp_path)
    for secret in (PASSWORD, API_KEY, *_Admin.keys):
        assert secret not in everything, secret


@pytest.mark.parametrize(
    ("mode", "outcome", "says"),
    [
        ("error", "failed", "The form came back with an error: Bad nickname."),
        ("error_after_redirect", "failed", "The form came back with an error: Bad status."),
        ("login", "auth_required", "login page"),
    ],
)
def test_login_page_or_returned_form_with_error_is_not_success(
    base_url: str, server: ThreadingHTTPServer, mode: str, outcome: str, says: str
) -> None:
    _registered(base_url)
    server.mode = mode  # type: ignore[attr-defined]
    code, out = _run(base_url, "--submit", "nickname=x")
    assert code == 1 and out["outcome"] == outcome, out
    assert says in out["error"]
    assert out["submitted"] is True and out["requires_review"] is True
    assert out["data"] is None  # the page is not echoed
    assert len(_Admin.posts) == 1
    action = _get_registry().get_site(site_key(base_url)).actions[-1]
    assert (action.success_count, action.failure_count) == (0, 1)


def test_the_form_shown_again_without_an_error_is_a_success() -> None:
    from site2cli.content.forms import error_markers, submit_result

    page = {"outcome": "success", "data": {"text": _edit("k")}, "headers": {}}
    done = submit_result(page, {"fields": ["nickname"]})
    assert done["outcome"] == "success"
    assert done["data"] == {"form_returned": True, "success_message": ""}
    # A hidden error template and script text are not errors; an invalid field is.
    assert error_markers(_edit("k")) == []
    assert error_markers('<script>"<p class=error>x</p>"</script><input aria-invalid="true">') == [
        "a field is marked invalid"
    ]


def test_submit_is_refused_with_a_session(base_url: str) -> None:
    _registered(base_url)
    result = CliRunner().invoke(
        app, ["run", site_key(base_url), ACTION, "--submit", "--session", "s1"]
    )
    assert result.exit_code == 2 and _Admin.requests == []
