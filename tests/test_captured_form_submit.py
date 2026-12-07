"""A form POST captured in `discover --interactive` as a write action (issue #122).

The fixture's form does not exist in the page's HTML: a script creates the
form, its fields, the select's options and the button that submits it. The
form key is tied to the session cookie, so a stored key would be refused: the
server, not the test, says whether a run re-read it.
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest
from typer.testing import CliRunner

from site2cli.cli import _get_registry, app
from site2cli.config import extra_headers, reset_config
from site2cli.models import SiteAction, Tier
from site2cli.outcome import is_replay_safe
from site2cli.registry import site_key

SECRET = "hunter2-Zq9"
BROWSER_KEY = "fk-browser-Zq9"
SCRIPT = """<div id="app"></div><script>
const f = document.createElement('form'); f.method = 'post'; f.action = '%(action)s';
%(enctype)s
function add(tag, name, label, value, type) {
  const e = document.createElement(tag); e.name = name;
  if (type) e.type = type;
  if (label) e.setAttribute('aria-label', label);
  if (value !== undefined) e.value = value;
  f.appendChild(e); return e;
}
%(fields)s
document.getElementById('app').appendChild(f);
const b = document.createElement('button'); b.type = 'button'; b.textContent = '%(button)s';
b.onclick = () => f.submit(); document.body.appendChild(b);
</script>"""
LOGIN = '<html><body><form method="post"><input name="pw" type="password"></form></body></html>'


def _item(order: int) -> int:
    return 2 * order + 1105  # 230 -> 1565, 231 -> 1567: never the order's own id


def _ship(order: int, key: str) -> str:
    fields = f"""add('input', 'form_key', '', document.querySelector('[name=form_key]').value,
  'hidden');
add('input', 'order_id', '', '{order}', 'hidden');
add('input', 'shipment[items][{_item(order)}]', 'Qty', '1');
const c = add('select', 'carrier', 'Carrier');
for (const v of ['ups', 'fedex']) c.add(new Option(v.toUpperCase(), v));
add('input', 'tracking', 'Tracking', '');"""
    script = SCRIPT % {
        "action": f"/orders/{order}/ship/save", "enctype": "", "fields": fields, "button": "Ship",
    }
    return (
        f"<html><head><title>Ship order {order}</title></head><body>"
        f'<input type="hidden" name="form_key" value="{key}">{script}</body></html>'
    )


UPLOAD = "<html><body>" + SCRIPT % {
    "action": "/upload/save", "enctype": "f.enctype = 'multipart/form-data';",
    "fields": "add('input', 'title', 'Title', 'x');", "button": "Upload",
} + "</body></html>"
ACCOUNT = "<html><body>" + SCRIPT % {
    "action": "/account/save", "enctype": "",
    "fields": "add('input', 'email', 'Email', 'a@example.com');"
    " add('input', 'current', 'Current', '', 'password');",
    "button": "Save",
} + "</body></html>"


class _Shop(BaseHTTPRequestHandler):
    requests: list[tuple[str, str]] = []
    posts: list[dict] = []
    keys: list[str] = []  # every form key handed out
    mode = "ok"

    def _send(self, status: int, body: str = "", kind: str = "text/html", **headers: str) -> None:
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        self.wfile.write(data)

    def _sid(self) -> str:
        cookie = self.headers.get("Cookie") or ""
        return dict(p.strip().split("=", 1) for p in cookie.split(";") if "=" in p).get("sid", "")

    def do_GET(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        type(self).requests.append(("GET", path))
        parts = path.strip("/").split("/")
        if path == "/api/items":
            self._send(200, json.dumps({"items": [{"id": 1}]}), "application/json")
        elif path == "/api-page":
            self._send(200, "<html><body><script>fetch('/api/items')</script></body></html>")
        elif path == "/upload":
            self._send(200, UPLOAD)
        elif path == "/account":
            self._send(200, ACCOUNT)
        elif path == "/login" or (self.mode == "logged_out" and parts[-1] == "ship"):
            self._send(200, LOGIN)
        elif parts[-1] == "ship":
            sid = self._sid() or f"s{len(self.keys) + 1}"
            type(self).keys.append(f"fk-{sid}-Zq9")
            self._send(200, _ship(int(parts[1]), self.keys[-1]), Set_Cookie=f"sid={sid}; Path=/")
        else:
            self._send(200, '<html><body><div class="message-success">Done.</div></body></html>')

    def do_POST(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        type(self).requests.append(("POST", path))
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        kind = self.headers.get("Content-Type") or ""
        fields = dict(parse_qsl(body, keep_blank_values=True)) if "urlencoded" in kind else {}
        type(self).posts.append({"path": path, "fields": fields})
        parts = path.strip("/").split("/")
        if self.mode == "rate_limited":
            self._send(429, "slow down", Retry_After="0")
        elif parts[0] != "orders":
            self._send(302, Location="/saved")
        elif fields.get("form_key") != f"fk-{self._sid()}-Zq9":
            self._send(302, Location="/login")  # a key from another session
        elif (
            f"shipment[items][{_item(int(parts[1]))}]" not in fields
            or fields.get("order_id") != parts[1]
        ):
            self._send(200, '<html><body><div class="message-error">Bad items.</div></body></html>')
        else:
            self._send(302, Location=f"/orders/{parts[1]}")

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture(autouse=True)
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    reset_config()
    _Shop.requests, _Shop.posts, _Shop.keys, _Shop.mode = [], [], [], "ok"
    yield tmp_path
    extra_headers.set({})
    reset_config()


@pytest.fixture
def base_url() -> Iterator[str]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Shop)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def chromium() -> None:
    async def launch() -> None:
        from playwright.async_api import async_playwright

        async with async_playwright() as pw:
            await (await pw.chromium.launch()).close()

    try:
        asyncio.run(launch())
    except Exception as exc:  # package or browser binary missing
        pytest.skip(f"Chromium not available: {type(exc).__name__}")


def _post(base_url: str, order: int, tracking: str = "TRK-1", **more: str):
    """What the browser reports for the fixture's form, without a browser."""
    from site2cli.content.captured_forms import FormPost

    pairs = {
        "form_key": BROWSER_KEY,
        "order_id": str(order),
        f"shipment[items][{_item(order)}]": "1",
        "carrier": "fedex",
        "tracking": tracking,
        **more,
    }
    return FormPost(
        page=f"{base_url}/orders/{order}/ship",
        url=f"{base_url}/orders/{order}/ship/save",
        pairs=list(pairs.items()),
    )


def _register(base_url: str, *posts: object, secrets: frozenset[str] = frozenset()):
    from site2cli.discovery.interactive import register_form_post

    domain = site_key(base_url)
    found = asyncio.run(
        register_form_post(_get_registry(), domain, base_url, list(posts), set(secrets))
    )
    _Shop.requests.clear()
    return found


def _action(base_url: str) -> SiteAction:
    return _get_registry().get_site(site_key(base_url)).actions[-1]


def _run(base_url: str, name: str, *args: str) -> dict:
    result = CliRunner().invoke(app, ["run", site_key(base_url), name, "--json", *args])
    return json.loads(result.output)


def _stored(data_dir: Path) -> str:
    return "".join(
        p.read_bytes().decode("utf-8", "replace") for p in data_dir.rglob("*") if p.is_file()
    )


def _session(url: str, data_dir: Path, *lines: str) -> tuple[int, str]:
    script = data_dir / "commands.txt"
    script.write_text("\n".join(lines) + "\n")
    args = ["discover", url, "--interactive", "--commands", str(script), "--no-enhance"]
    result = CliRunner().invoke(app, args)
    script.unlink()
    return result.exit_code, result.output


# --- registration and run rules: no browser needed -------------------------


def test_one_capture_stores_names_and_literal_ids_but_no_session_value(
    base_url: str, data_dir: Path
) -> None:
    action, note = _register(base_url, _post(base_url, 230))
    assert action is not None, note
    assert "captured once" in note and "literal" in note
    endpoint = action.endpoint
    captured = endpoint.html_form_submit["captured"]
    assert (endpoint.method, endpoint.path_pattern, action.tier) == (
        "POST", "/orders/230/ship", Tier.API,
    )
    assert captured["target"] == "/orders/230/ship/save" and captured["captures"] == 1
    assert [f["name"] for f in captured["fields"]] == [
        "form_key", "order_id", "shipment[items][1565]", "carrier", "tracking",
    ]
    assert captured["fields"][0] == {"name": "form_key", "from": "page"}  # no value
    assert not is_replay_safe(endpoint)
    # The key is a parameter of nothing: it cannot be given, only re-read.
    assert [p.name for p in endpoint.parameters] == [
        "order_id", "shipment[items][1565]", "carrier", "tracking",
    ]
    assert BROWSER_KEY not in _stored(data_dir)
    assert not any(key in _stored(data_dir) for key in _Shop.keys)
    assert {m for m, _ in _Shop.posts} == set()  # registration only read the page


def test_runs_only_with_submit_and_rereads_the_key_with_its_cookie(
    base_url: str, data_dir: Path
) -> None:
    action, _ = _register(base_url, _post(base_url, 230))
    refused = _run(base_url, action.name, "tracking=TRK-2")
    assert refused["confirmation_required"] and _Shop.requests == []

    result = _run(base_url, action.name, "tracking=TRK-2", "--submit")
    assert result["outcome"] == "success" and result["submitted"] is True, result
    assert [m for m, _ in _Shop.requests].count("POST") == 1
    sent = _Shop.posts[-1]
    assert sent["path"] == "/orders/230/ship/save"
    # The server only accepts the key issued with this run's own session cookie.
    assert sent["fields"]["form_key"] == _Shop.keys[-1] != BROWSER_KEY
    assert sent["fields"]["tracking"] == "TRK-2" and sent["fields"]["carrier"] == "fedex"
    assert "form_key" not in result["data"]["submitted"]["fields"]
    after = _action(base_url)
    assert (after.tier, after.transport) == (action.tier, action.transport)  # never promoted


def test_unknown_or_missing_arguments_are_rejected_before_any_request(base_url: str) -> None:
    action, _ = _register(base_url, _post(base_url, 230), _post(base_url, 231, "TRK-9"))
    for args in (
        ("orders_id=232", "items_id=1569", "tracking=T", "nope=1"),
        ("orders_id=232", "tracking=T"),  # items_id missing
        ("orders_id=232", "items_id=1569"),  # tracking varied between captures: required
        ("orders_id=../x", "items_id=1569", "tracking=T"),
        ("orders_id=232", "items_id=1569", "tracking=T", "form_key=mine"),
    ):
        result = _run(base_url, action.name, *args, "--submit")
        assert result["invalid_arguments"] and result["dispatched"] is False, (args, result)
    assert _Shop.requests == []


def test_second_record_turns_path_and_field_name_ids_into_parameters(
    base_url: str, data_dir: Path
) -> None:
    action, note = _register(base_url, _post(base_url, 230), _post(base_url, 231, "TRK-9"))
    assert action is not None, note
    endpoint = action.endpoint
    captured = endpoint.html_form_submit["captured"]
    assert endpoint.path_pattern == "/orders/{orders_id}/ship"
    assert captured["target"] == "/orders/{orders_id}/ship/save" and captured["captures"] == 2
    assert captured["fields"][1:] == [
        {"name": "order_id", "value": "{orders_id}"},  # the same pair of ids as the path
        {"name": "shipment[items][{items_id}]", "value": "1"},
        {"name": "carrier", "value": "fedex"},
        {"name": "tracking"},  # varied, and not an id seen elsewhere: no value kept
    ]
    required = {p.name for p in endpoint.parameters if p.required}
    assert required == {"orders_id", "items_id", "tracking"}
    assert "TRK-1" not in _stored(data_dir) and "TRK-9" not in _stored(data_dir)

    result = _run(
        base_url, action.name, "orders_id=232", "items_id=1569", "tracking=T-3",
        "shipment[items][{items_id}]=4", "--submit",
    )
    assert result["outcome"] == "success", result
    assert _Shop.posts[-1] == {
        "path": "/orders/232/ship/save",
        "fields": {
            "form_key": _Shop.keys[-1], "order_id": "232", "shipment[items][1569]": "4",
            "carrier": "fedex", "tracking": "T-3",
        },
    }
    # A wrong item id is the server's to refuse, and its error page is not success.
    wrong = _run(
        base_url, action.name, "orders_id=232", "items_id=1", "tracking=T", "--submit"
    )
    assert wrong["outcome"] == "failed" and "Bad items" in wrong["error"]


def test_different_field_sets_are_not_merged(base_url: str) -> None:
    from site2cli.content.captured_forms import group_posts

    a, b = _post(base_url, 230), _post(base_url, 231, extra="1")
    assert [len(g) for g in group_posts([a, b, _post(base_url, 233)])] == [2, 1]


def test_rate_limited_submission_is_sent_once(base_url: str) -> None:
    action, _ = _register(base_url, _post(base_url, 230))
    _Shop.mode = "rate_limited"
    result = _run(base_url, action.name, "--submit")
    assert result["outcome"] == "rate_limited" and result["submitted"] is True
    assert [m for m, _ in _Shop.requests].count("POST") == 1


def test_login_page_instead_of_the_form_page_sends_nothing(base_url: str) -> None:
    action, _ = _register(base_url, _post(base_url, 230))
    _Shop.mode = "logged_out"
    result = _run(base_url, action.name, "--submit")
    assert result["outcome"] == "auth_required" and result["submitted"] is False
    assert _Shop.posts == []
    # Discovery refuses too, rather than register an action from a login page.
    refused, why = _register(base_url, _post(base_url, 231))
    assert refused is None and "login page" in why


def test_password_or_typed_secret_is_refused_and_never_stored(
    base_url: str, data_dir: Path
) -> None:
    for post, secrets in (
        (_post(base_url, 230, password=SECRET), frozenset()),
        (_post(base_url, 230, note=f"pin {SECRET}"), frozenset({SECRET})),
        (_post(base_url, 230, api_token="t-1"), frozenset()),  # secret-named, not on the page
    ):
        action, why = _register(base_url, post, secrets=secrets)
        assert action is None and "not registered" in why.lower(), why
        assert SECRET not in why
    assert _get_registry().get_site(site_key(base_url)) is None
    assert SECRET not in _stored(data_dir)


def test_har_does_not_hold_the_reread_key(base_url: str, data_dir: Path) -> None:
    action, _ = _register(base_url, _post(base_url, 230))
    har = data_dir / "run.har"
    result = _run(base_url, action.name, "--submit", "--har", str(har))
    assert result["outcome"] == "success", result
    text = har.read_text()
    assert "/orders/230/ship/save" in text and "tracking" in text
    assert _Shop.keys[-1] not in text and BROWSER_KEY not in text


# --- the capture itself: a real Chromium page ------------------------------


def test_script_built_form_is_captured_and_registered(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    # [1] Qty  [2] Carrier (options added by script)  [3] Tracking  [4] the script's button.
    code, out = _session(
        f"{base_url}/orders/230/ship", data_dir,
        "select 2 fedex", "fill 3 TRK-1", "4", "y", "done", "y",
    )
    assert code == 0, out
    assert "may submit or change something" in out  # the existing confirmation
    assert "Form POST /orders/230/ship/save (5 fields)" in out
    assert "captured once" in out and "--submit" in out
    assert _Shop.posts[0]["fields"]["carrier"] == "fedex"  # really sent, once, by the browser
    assert len(_Shop.posts) == 1

    action = _action(base_url)
    captured = action.endpoint.html_form_submit["captured"]
    assert action.endpoint.path_pattern == "/orders/230/ship"
    assert {"name": "carrier", "value": "fedex"} in captured["fields"]
    assert {"name": "form_key", "from": "page"} in captured["fields"]
    assert not any(key in _stored(data_dir) or key in out for key in _Shop.keys)

    result = _run(base_url, action.name, "tracking=TRK-2", "--submit")
    assert result["outcome"] == "success", result
    assert _Shop.posts[-1]["fields"] == {
        "form_key": _Shop.keys[-1], "order_id": "230", "shipment[items][1565]": "1",
        "carrier": "fedex", "tracking": "TRK-2",
    }


def test_second_record_in_one_session_and_a_later_discover_keeps_the_action(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    code, out = _session(
        f"{base_url}/orders/230/ship", data_dir,
        "fill 3 TRK-1", "4", "y", "go /orders/231/ship", "fill 3 TRK-9", "4", "y", "done", "y",
    )
    assert code == 0, out
    assert len(_Shop.posts) == 2 and "captured for 2 records" in out
    action = _action(base_url)
    assert action.endpoint.path_pattern == "/orders/{orders_id}/ship"
    assert "shipment[items][{items_id}]" in [p.name for p in action.endpoint.parameters]

    # A full discover of another page of the site rebuilds every action.
    found = CliRunner().invoke(app, ["discover", f"{base_url}/api-page", "--no-enhance"])
    assert found.exit_code == 0, found.output
    kept = next(
        a for a in _get_registry().get_site(site_key(base_url)).actions
        if a.endpoint.html_form_submit
    )
    assert kept.name == action.name and not is_replay_safe(kept.endpoint)
    result = _run(
        base_url, kept.name, "orders_id=232", "items_id=1569", "tracking=T-3", "--submit"
    )
    assert result["outcome"] == "success", result
    assert _Shop.posts[-1]["path"] == "/orders/232/ship/save"


def test_declined_click_declined_offer_and_multipart_register_nothing(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    code, out = _session(f"{base_url}/orders/230/ship", data_dir, "4", "n", "done")
    assert "Not clicked." in out and _Shop.posts == []
    assert "Register the captured form POST" not in out

    code, out = _session(f"{base_url}/orders/230/ship", data_dir, "4", "y", "done", "n")
    assert len(_Shop.posts) == 1 and "Not registered." in out

    # [1] Title  [2] the script's Upload button.
    code, out = _session(f"{base_url}/upload", data_dir, "2", "y", "done")
    assert "multipart" in out and "cannot be registered" in out
    assert "Register the captured form POST" not in out
    assert _get_registry().get_site(site_key(base_url)) is None


def test_password_typed_into_a_script_built_form_is_not_saved_or_shown(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    # [1] Email  [2] Current (password)  [3] the script's Save button.
    code, out = _session(
        f"{base_url}/account", data_dir, f"fill 2 {SECRET}", "3", "y", "done", "y"
    )
    assert _Shop.posts[0]["fields"]["current"] == SECRET  # it was really typed and sent
    assert "Not registered" in out and "current" in out
    assert SECRET not in out and SECRET not in _stored(data_dir)
    assert _get_registry().get_site(site_key(base_url)) is None
