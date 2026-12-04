"""A form's current field values as a read-only action (issue #111).

The pages are served by a real local HTTP server; markup is trimmed from the
Magento admin review edit page the issue was found on. The server refuses
every method but GET, so a submission would fail the test that caused it.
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

from site2cli.cli import _get_registry, app
from site2cli.config import reset_config
from site2cli.content.forms import field_values, parse_forms, select_form
from site2cli.discovery.spec_diff import diff_endpoints, endpoint_key
from site2cli.discovery.trace import save_trace
from site2cli.generators.test_gen import _returns_json
from site2cli.models import (
    CapturedExchange,
    CapturedRequest,
    CapturedResponse,
    EndpointInfo,
    Transport,
    html_kind,
    is_html_action,
)
from site2cli.registry import site_key

CSRF = "awKPs8VC1kEBKJnk"
PASSWORD = "hunter2-current"
API_KEY = "sk-live-0001"

REVIEWS = {
    # id: (nickname, checked rating radio 1-5, status option value, detail)
    "353": ("Hannah Lim", 1, "2", "I was really disappointed.\nToo thin."),
    "352": ("Emma", 4, "1", "Great fit"),
}


def _edit(rid: str) -> str:
    nickname, stars, status, detail = REVIEWS[rid]
    radios = "".join(
        f'<input type="radio" name="ratings[4]" id="Rating_{n}" value="{15 + n}"'
        f'{" checked" if n == stars else ""} /><label for="Rating_{n}">{n} star</label>'
        for n in (5, 4, 3, 2, 1)
    )
    statuses = "".join(
        f'<option value="{v}"{" selected" if v == status else ""}>{t}</option>'
        for v, t in (("1", "Approved"), ("2", "Pending"), ("3", "Not Approved"))
    )
    return f"""<html><body>
    <form action="#" id="form-search"><input type="text" name="query" aria-label="Search"/></form>
    <form id="edit_form" class="[bold]edit review" method="post"
          action="/admin/review/product/save/id/{rid}/">
      <div><input name="form_key" type="hidden" value="{CSRF}" /></div>
      <label><span>Rating</span></label>{radios}
      <label class="label" for="status_id"><span>Status</span></label>
      <select id="status_id" name="status_id">{statuses}</select>
      <label for="visible_in">Visibility</label>
      <select id="visible_in" name="stores[]" multiple>
        <option value="1" selected>Main &amp; Web</option><option value="2">Outlet</option>
        <option value="3" selected>Wholesale</option></select>
      <label for="nickname"><span>Nickname</span></label>
      <input id="nickname" name="nickname" value="{nickname}" type="text"/>
      <label>Notify <input type="checkbox" name="notify" value="1" checked></label>
      <label>Featured <input type="checkbox" name="featured" value="1"></label>
      <input name="product_id" type="hidden" value="1210"/>
      <input name="legacy_ref" value="L-9" disabled>
      <label for="detail">Review</label>
      <textarea id="detail" name="detail">{detail}</textarea>
      <script>var x = "<label for='nickname'>not a label</label>";</script>
      <button type="submit" name="save">Save</button><input type="submit" name="go" value="Go">
    </form></body></html>"""


# An account form: a real edit form that happens to hold secrets.
ACCOUNT = f"""<html><body><form id="account" action="/admin/account/save/" method="post">
  <input type="hidden" name="form_key" value="{CSRF}"/>
  <label for="email">Email</label><input id="email" name="email" value="a@example.com"/>
  <label for="cur">Current password</label>
  <input id="cur" name="current" type="password" value="{PASSWORD}"/>
  <label for="key">Key</label><input id="key" name="api_key" value="{API_KEY}"/>
</form></body></html>"""

# Like Magento's: the login form carries the same form_key field as every page.
LOGIN = (
    f'<html><body><form action="/admin/" method="post" id="login-form">'
    f'<input name="form_key" type="hidden" value="{CSRF}"/><input name="login[username]"/>'
    '<input name="login[password]" type="password"/></form></body></html>'
)

PAGE = "/admin/review/product/edit/id/353/"
ACTION = "get_admin_review_product_edit"
LOGIN_HEADER = ["-H", "X-Login: yes"]


class _Admin(BaseHTTPRequestHandler):
    """Pages need the login header; otherwise a 200 login form. GET only."""

    accepts: list[str] = []
    methods: list[str] = []

    def do_GET(self) -> None:  # noqa: N802
        type(self).accepts.append(self.headers.get("Accept", ""))
        type(self).methods.append(self.command)
        path = urlparse(self.path).path
        ctype = "text/html; charset=UTF-8"
        mode = self.server.mode  # type: ignore[attr-defined]
        if path == "/api/orders":
            body, ctype = json.dumps({"items": [{"id": 1}]}), "application/json"
        elif not self.headers.get("X-Login"):
            body = LOGIN
        elif path == "/admin/account/":
            body = ACCOUNT
        elif path == "/admin/about/":
            body = (
                "<html><head><title>About</title></head><body><p>Version 2.4.6</p>"
                '<form><input name="q"/></form></body></html>'
            )
        elif mode == "no_form":
            body = "<html><body><p>The review no longer exists.</p></body></html>"
        elif mode == "other_form":
            body = (
                f'<form id="edit_form"><input name="form_key" type="hidden" value="{CSRF}"/>'
                '<input name="sku" value="A1"/></form>'
            )
        else:
            body = _edit(path.rstrip("/").rsplit("/", 1)[-1])
        data = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self) -> None:  # noqa: N802
        type(self).methods.append(self.command)
        self.send_error(405)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture(autouse=True)
def _isolate_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    reset_config()
    _Admin.accepts.clear()
    _Admin.methods.clear()
    yield
    reset_config()


@pytest.fixture
def server() -> Iterator[ThreadingHTTPServer]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Admin)
    srv.mode = "edit"  # type: ignore[attr-defined]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def base_url(server: ThreadingHTTPServer) -> str:
    return f"http://127.0.0.1:{server.server_address[1]}"


def _discover(base_url: str, *extra: str, page: str = PAGE, form: str = "auto") -> object:
    return CliRunner().invoke(app, ["discover", base_url + page, "--form", form, *extra])


def _run(base_url: str, *args: str, record: str = "353") -> tuple[int, dict]:
    result = CliRunner().invoke(
        app, ["run", site_key(base_url), ACTION, "--json", f"id={record}", *args]
    )
    return result.exit_code, json.loads(result.output)


def _stored(tmp_path: Path) -> str:
    """Everything written under the data directory (registry, specs, clients...)."""
    return "".join(
        p.read_bytes().decode("utf-8", "replace") for p in tmp_path.rglob("*") if p.is_file()
    )


# --- parser ---


def test_fields_carry_labels_values_and_selected_option_text() -> None:
    form = select_form(parse_forms(_edit("353")))
    assert form is not None and (form.index, form.id, form.method) == (2, "edit_form", "post")
    fields = {f["name"]: f for f in form.fields()}
    assert list(fields) == [
        "form_key",
        "ratings[4]",
        "status_id",
        "stores[]",
        "nickname",
        "notify",
        "featured",
        "product_id",
        "legacy_ref",
        "detail",
    ]  # document order; one entry for the radio group; buttons are not fields
    assert fields["ratings[4]"] == {
        "name": "ratings[4]",
        "type": "radio",
        "label": "",
        "value": "16",
        "text": "1 star",
        "checked": True,
        "disabled": False,
        "id": "Rating_1",
    }
    assert fields["status_id"] == {
        "name": "status_id",
        "type": "select",
        "label": "Status",
        "value": "2",
        "text": "Pending",
        "disabled": False,
    }
    assert (fields["stores[]"]["type"], fields["stores[]"]["label"]) == (
        "select-multiple",
        "Visibility",
    )
    assert fields["stores[]"]["value"] == ["1", "3"]
    assert fields["stores[]"]["text"] == ["Main & Web", "Wholesale"]
    assert fields["nickname"]["label"] == "Nickname" and fields["nickname"]["value"] == "Hannah Lim"
    assert (fields["notify"]["label"], fields["notify"]["checked"]) == ("Notify", True)  # wrapping
    assert (fields["featured"]["label"], fields["featured"]["checked"]) == ("Featured", False)
    assert fields["product_id"]["type"] == "hidden" and fields["product_id"]["value"] == "1210"
    assert fields["legacy_ref"]["disabled"] is True and fields["nickname"]["disabled"] is False
    assert fields["detail"] == {
        "name": "detail",
        "type": "textarea",
        "label": "Review",
        "value": "I was really disappointed.\nToo thin.",
        "disabled": False,
    }
    assert field_values(form.fields()) == {
        "ratings[4]": "16",
        "status_id": "2",
        "stores[]": ["1", "3"],
        "nickname": "Hannah Lim",
        "notify": "1",
        "featured": None,
        "product_id": "1210",
        "legacy_ref": "L-9",
        "detail": "I was really disappointed.\nToo thin.",
    }


def test_select_and_radio_defaults_and_repeated_names() -> None:
    html = (
        "<form><select name=size><option>S<option value=m>Medium</select>"
        "<select name=tags multiple><option>a</option></select>"
        "<input type=radio name=r value=1><input type=radio name=r value=2>"
        "<input type=checkbox name='c[]' value=x checked aria-label='X'>"
        "<input type=checkbox name='c[]' value=y>"
        "<input type=checkbox name='c[]' value=z checked></form>"
    )
    (form,) = parse_forms(html)
    fields = form.fields()
    size, tags, radio = fields[:3]
    # No selected attribute: a browser shows the first option; no value: its text.
    assert (size["value"], size["text"]) == ("S", "S")
    assert (tags["value"], tags["text"]) == ([], [])
    assert (radio["value"], radio["text"], radio["checked"]) == (None, "", False)
    assert fields[3]["label"] == "X"
    assert field_values(fields) == {"size": "S", "tags": [], "r": None, "c[]": ["x", "z"]}


def test_password_and_secret_named_fields_have_no_value() -> None:
    (form,) = parse_forms(ACCOUNT)
    fields = form.fields()
    redacted = {f["name"]: f for f in fields if f.get("redacted")}
    assert set(redacted) == {"form_key", "current", "api_key"}
    assert redacted["current"] == {
        "name": "current",
        "type": "password",
        "label": "Current password",
        "redacted": True,
        "disabled": False,
    }
    assert all("value" not in f for f in redacted.values())
    assert field_values(fields) == {"email": "a@example.com"}
    assert form.names == {"email"} and form.has_password  # a secret name is not evidence


def test_pick_form_by_index_id_or_class() -> None:
    forms = parse_forms(_edit("353"))
    for pick in ("", "2", "edit_form", "#edit_form", ".review"):
        assert select_form(forms, pick) is forms[1], pick
    assert select_form(forms, "1") is forms[0]
    assert select_form(forms, "9") is None and select_form(forms, "nope") is None
    # A form of hidden and secret fields only is never what "auto" means.
    hidden = "<form><input type=hidden name=form_key value=1></form>"
    assert select_form(parse_forms(hidden)) is None


# --- discover + run ---


def test_discover_form_registers_a_read_only_action(base_url: str, tmp_path: Path) -> None:
    result = _discover(base_url, *LOGIN_HEADER)
    assert result.exit_code == 0, result.output
    assert f"Registered form action for {site_key(base_url)}: {ACTION}" in result.output
    assert f"run: site2cli run {site_key(base_url)} {ACTION} id=353" in result.output
    # The form not chosen is listed; the chosen one is not an alternative.
    assert "Not chosen" in result.output and "1: #form-search, 1 fields" in result.output
    assert "2: #edit_form" not in result.output

    site = _get_registry().get_site(site_key(base_url))
    assert site is not None
    (action,) = site.actions
    assert action.name == ACTION and action.transport is Transport.HTTP_CANDIDATE
    endpoint = action.endpoint
    assert endpoint is not None and endpoint.method == "GET" and is_html_action(endpoint)
    assert endpoint.path_pattern == "/admin/review/product/edit/id/{id}/"
    # Names and labels only; the secret field is not even named as evidence.
    assert endpoint.html_form == {
        "select": "",
        "fields": [
            "ratings[4]",
            "status_id",
            "stores[]",
            "nickname",
            "notify",
            "featured",
            "product_id",
            "legacy_ref",
            "detail",
        ],
        "labels": {
            "status_id": "Status",
            "stores[]": "Visibility",
            "nickname": "Nickname",
            "notify": "Notify",
            "featured": "Featured",
            "detail": "Review",
        },
    }

    code, out = _run(base_url, *LOGIN_HEADER)
    assert code == 0
    assert out["outcome"] == "success" and out["transport"] == "http"
    data = out["data"]
    assert data["form"] == {
        "index": 2,
        "id": "edit_form",
        "action": "/admin/review/product/save/id/353/",
        "method": "post",
        "forms_on_page": 2,
    }
    assert "candidates" not in data
    assert data["values"]["nickname"] == "Hannah Lim" and data["values"]["ratings[4]"] == "16"
    by_name = {f["name"]: f for f in data["fields"]}
    assert by_name["status_id"]["text"] == "Pending" and by_name["ratings[4]"]["text"] == "1 star"
    assert by_name["form_key"] == {
        "name": "form_key",
        "type": "hidden",
        "label": "",
        "redacted": True,
        "disabled": False,
    }
    assert "form_key" not in data["values"]

    # Every request was a page-like GET: nothing was submitted.
    assert set(_Admin.methods) == {"GET"}
    assert all(a.startswith("text/html") for a in _Admin.accepts)
    # No field value was stored, only names and labels.
    stored = _stored(tmp_path)
    assert "nickname" in stored and "Hannah Lim" not in stored and "Pending" not in stored


def test_one_action_serves_every_record_through_its_path_parameter(base_url: str) -> None:
    assert _discover(base_url, *LOGIN_HEADER).exit_code == 0
    code, out = _run(base_url, *LOGIN_HEADER, record="352")
    assert code == 0
    by_name = {f["name"]: f for f in out["data"]["fields"]}
    assert out["data"]["values"]["nickname"] == "Emma"
    assert (by_name["ratings[4]"]["value"], by_name["ratings[4]"]["id"]) == ("19", "Rating_4")
    assert by_name["status_id"]["text"] == "Approved"
    assert out["data"]["form"]["action"].endswith("/id/352/")


def test_secret_values_reach_neither_stdout_nor_registry_nor_har(
    base_url: str, tmp_path: Path
) -> None:
    # Under "auto" a form asking for a password is taken for a login page.
    refused = _discover(base_url, *LOGIN_HEADER, page="/admin/account/")
    assert refused.exit_code == 1 and "auth_required" in refused.output
    assert "--form 1" in refused.output
    assert _get_registry().get_site(site_key(base_url)) is None

    found = _discover(base_url, *LOGIN_HEADER, page="/admin/account/", form="account")
    assert found.exit_code == 0, found.output
    assert "Not chosen" not in found.output
    har = tmp_path / "out" / "run.har"
    har.parent.mkdir()
    run = CliRunner().invoke(
        app,
        ["run", site_key(base_url), "get_admin_account", "--json", "--har", str(har)]
        + LOGIN_HEADER,
    )
    assert run.exit_code == 0, run.output
    data = json.loads(run.output)["data"]
    assert data["values"] == {"email": "a@example.com"}
    assert [f["name"] for f in data["fields"] if f.get("redacted")] == [
        "form_key",
        "current",
        "api_key",
    ]
    site = _get_registry().get_site(site_key(base_url))
    assert site is not None and site.actions[0].endpoint is not None
    assert site.actions[0].endpoint.html_form == {
        "select": "account",
        "fields": ["email"],
        "labels": {"email": "Email"},
    }
    everything = found.output + run.output + _stored(tmp_path)
    assert json.loads(har.read_text())["log"]["entries"]  # the HAR is among the files read
    for secret in (CSRF, PASSWORD, API_KEY):
        assert secret not in everything, secret


def test_logged_out_page_is_auth_required_and_registers_nothing(base_url: str) -> None:
    result = _discover(base_url)  # logged out at discovery
    assert result.exit_code == 1 and "auth_required" in result.output
    assert _get_registry().get_site(site_key(base_url)) is None

    assert _discover(base_url, *LOGIN_HEADER).exit_code == 0
    # Logged out at run time. The login form has form_key too, as the edit form
    # does: a shared token field must not make it pass for the recorded form.
    code, out = _run(base_url)
    assert code == 1
    assert out["outcome"] == "auth_required"
    assert out["data"] is None and "fields" not in out


@pytest.mark.parametrize(
    ("mode", "message"),
    [("no_form", "Page has no form"), ("other_form", "Page has no form")],
)
def test_page_without_the_recorded_form_is_unexpected_response(
    server: ThreadingHTTPServer, base_url: str, mode: str, message: str
) -> None:
    assert _discover(base_url, *LOGIN_HEADER).exit_code == 0
    server.mode = mode  # type: ignore[attr-defined]
    code, out = _run(base_url, *LOGIN_HEADER)
    assert code == 1
    assert out["outcome"] == "unexpected_response" and message in out["error"]
    assert out["data"] is None


def test_named_form_with_other_fields_is_unexpected_response(
    server: ThreadingHTTPServer, base_url: str
) -> None:
    assert _discover(base_url, *LOGIN_HEADER, form="edit_form").exit_code == 0
    server.mode = "other_form"  # type: ignore[attr-defined]  # same id, other fields
    code, out = _run(base_url, *LOGIN_HEADER)
    assert code == 1
    assert out["outcome"] == "unexpected_response"
    assert "none of the fields seen at discovery" in out["error"]


def test_form_is_exclusive_with_table_and_browser_modes(base_url: str) -> None:
    for extra in (["--table", "auto"], ["--replay", "trace.json"], ["--webmcp"]):
        result = _discover(base_url, *extra)
        assert result.exit_code == 2, extra
        assert "--form" in result.output
    assert _get_registry().get_site(site_key(base_url)) is None


def test_form_and_page_are_exclusive_but_coexist_on_different_paths(base_url: str) -> None:
    refused = _discover(base_url, "--page", *LOGIN_HEADER)
    assert refused.exit_code == 2
    assert "--page and --form cannot be combined" in refused.output
    assert _get_registry().get_site(site_key(base_url)) is None

    assert _discover(base_url, *LOGIN_HEADER).exit_code == 0
    about = CliRunner().invoke(
        app, ["discover", base_url + "/admin/about/", "--page", *LOGIN_HEADER]
    )
    assert about.exit_code == 0, about.output
    site = _get_registry().get_site(site_key(base_url))
    assert site is not None
    kinds = {a.name: html_kind(a.endpoint) for a in site.actions if a.endpoint}
    assert kinds == {ACTION: "form", "get_admin_about": "page"}

    code, out = _run(base_url, *LOGIN_HEADER)
    assert code == 0 and out["data"]["values"]["nickname"] == "Hannah Lim"
    page = CliRunner().invoke(
        app, ["run", site_key(base_url), "get_admin_about", "--json", *LOGIN_HEADER]
    )
    assert page.exit_code == 0, page.output
    data = json.loads(page.output)["data"]
    assert data["title"] == "About" and "Version 2.4.6" in data["text"]



def _kinds(base_url: str) -> dict[str, str | None]:
    site = _get_registry().get_site(site_key(base_url))
    assert site is not None
    return {a.name: html_kind(a.endpoint) for a in site.actions if a.endpoint}


def _json(base_url: str, action: str, *args: str) -> dict:
    result = CliRunner().invoke(
        app, ["run", site_key(base_url), action, "--json", *args, *LOGIN_HEADER]
    )
    assert result.exit_code == 0, result.output
    return json.loads(result.output)["data"]


def test_form_and_page_actions_coexist_on_one_path_with_stable_names(
    base_url: str, tmp_path: Path
) -> None:
    """#115: one action per kind; the first keeps its name, the second says its kind."""
    assert _discover(base_url, *LOGIN_HEADER).exit_code == 0
    assert _kinds(base_url) == {ACTION: "form"}  # alone on its path: the name it always had
    page = CliRunner().invoke(app, ["discover", base_url + PAGE, "--page", *LOGIN_HEADER])
    assert page.exit_code == 0, page.output
    assert f"{ACTION}_page" in page.output and "_page suffix" in page.output
    # The other order, on another path: the page came first, the form is suffixed.
    about = base_url + "/admin/about/"
    assert CliRunner().invoke(app, ["discover", about, "--page", *LOGIN_HEADER]).exit_code == 0
    form = CliRunner().invoke(app, ["discover", about, "--form", "auto", *LOGIN_HEADER])
    assert form.exit_code == 0, form.output
    kinds = {
        ACTION: "form",
        f"{ACTION}_page": "page",
        "get_admin_about": "page",
        "get_admin_about_form": "form",
    }
    assert _kinds(base_url) == kinds

    def check_runs() -> None:
        values = _json(base_url, ACTION, "id=352")
        assert values["values"]["nickname"] == "Emma" and "text" not in values
        text = _json(base_url, f"{ACTION}_page", "id=352")
        assert "Great fit" in text["text"] and "links" in text and "values" not in text
        assert _json(base_url, "get_admin_about")["title"] == "About"
        assert [f["name"] for f in _json(base_url, "get_admin_about_form")["fields"]] == ["q"]

    check_runs()

    # Registering a kind again updates that action: no third one, no renaming.
    assert _discover(base_url, *LOGIN_HEADER).exit_code == 0
    for flags in (["--form", "auto"], ["--page"]):
        again = CliRunner().invoke(app, ["discover", about, *flags, *LOGIN_HEADER])
        assert again.exit_code == 0 and "suffix" not in again.output, again.output
    assert _kinds(base_url) == kinds

    # A normal re-discovery merges by kind and recomputes every name.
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
    for _ in range(2):
        result = CliRunner().invoke(
            app, ["discover", base_url + "/admin/", "--replay", str(trace), "--no-enhance"]
        )
        assert result.exit_code == 0, result.output
        assert _kinds(base_url) == {**kinds, "get_api_orders": None}
    site = _get_registry().get_site(site_key(base_url))
    assert site is not None
    counts = {a.name: a.success_count for a in site.actions}
    assert counts[ACTION] == counts[f"{ACTION}_page"] == 1  # each kept its own history
    check_runs()


def test_endpoint_key_tells_html_kinds_apart_and_leaves_other_keys_alone() -> None:
    def key(**marker: dict) -> tuple[str, str]:
        return endpoint_key(EndpointInfo(method="get", path_pattern="/p", **marker))

    assert key() == ("GET", "/p")
    assert key(graphql={"key": "query:Orders"}) == ("GET", "/p#query:Orders")
    keys = {key(), key(html_form={}), key(html_page={}), key(html_table={})}
    assert len(keys) == 4


def test_form_action_survives_rediscovery_and_skips_generated_client(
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
    assert "not seen" not in result.output  # the page is never in captured traffic

    site = _get_registry().get_site(site_key(base_url))
    assert site is not None and site.client_module_path
    actions = {a.name: a for a in site.actions}
    assert set(actions) == {ACTION, "get_api_orders"}
    form = actions[ACTION]
    assert form.endpoint is not None and form.endpoint.html_form is not None
    assert (form.success_count, form.transport) == (1, Transport.HTTP_VERIFIED)
    # The generated client has a method for the page and would json()-decode it.
    assert f"def {ACTION}(" in Path(site.client_module_path).read_text()

    code, out = _run(base_url, *LOGIN_HEADER, record="352")
    assert code == 0
    assert out["transport"] == "http" and out["data"]["values"]["nickname"] == "Emma"

    # Re-registering the page keeps its counters and the JSON action.
    assert _discover(base_url, *LOGIN_HEADER).exit_code == 0
    site = _get_registry().get_site(site_key(base_url))
    assert site is not None
    again = {a.name: a for a in site.actions}
    assert set(again) == {ACTION, "get_api_orders"} and again[ACTION].success_count == 2


def test_form_marker_is_treated_like_the_table_marker() -> None:
    form = EndpointInfo(method="GET", path_pattern="/edit", html_form={"select": ""})
    table = EndpointInfo(method="GET", path_pattern="/grid", html_table={"select": ""})
    plain = EndpointInfo(method="GET", path_pattern="/api", response_content_type="text/html")
    page = EndpointInfo(method="GET", path_pattern="/about", html_page={})
    assert all(is_html_action(ep) for ep in (form, table, page)) and not is_html_action(plain)
    # Generated tests do not expect JSON from it, even with a JSON content type on record.
    form.response_content_type = "application/json"
    assert _returns_json(form) is False
    # Re-discovery does not report it as an endpoint that went missing.
    assert diff_endpoints([form, table], [form, table], []) == []
