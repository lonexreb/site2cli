"""`run --submit --read-with-browser`: a record's values read in a browser (issue #127).

The fixture's edit form is built entirely by script from JSON: the page's HTML
holds a form key and nothing of the record. The page also tries a POST of its
own, an image on another port and a redirect to that port, so the servers, not
the test, say what the browser read sent.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl

import pytest
from typer.testing import CliRunner

from site2cli.auth.cookies import CookieManager
from site2cli.auth.manager import AuthManager
from site2cli.cli import _get_registry, app
from site2cli.config import extra_headers, reset_config
from site2cli.content.captured_forms import FormPost
from site2cli.discovery.interactive import register_form_post
from site2cli.registry import site_key

KEY = "fk-page-Zq9"
STORED = "stored-header-Zq9"
FIELDS = ("name", "price", "sku", "status", "description")
PAGE = """<html><head><title>Product %(id)s</title></head><body>
<input type="hidden" name="form_key" value="%(key)s"><div id="app"></div>
<img src="%(other)s/pixel"><img src="/hop">
<script>
fetch('/beacon', {method: 'POST', body: 'written-by-the-page'}).catch(() => {});
fetch('/products/%(id)s.json').then(r => r.json()).then(record => {
  const f = document.createElement('form'); f.method = 'post';
  f.action = '/products/%(id)s/save';
  const add = (tag, name, value, type) => {
    const e = document.createElement(tag); e.name = name;
    if (type) e.type = type;
    if (value !== undefined) e.value = value;
    f.appendChild(e); return e;
  };
  add('input', 'form_key', document.querySelector('[name=form_key]').value, 'hidden');
  add('input', 'name', record.name); add('input', 'price', record.price);
  add('input', 'sku', record.sku);
  const s = add('select', 'status');
  for (const v of ['enabled', 'disabled']) s.add(new Option(v, v));
  s.value = record.status;
  add('textarea', 'description', record.description);
  if (record.upload) add('input', 'image', undefined, 'file');
  document.getElementById('app').appendChild(f);
});
</script></body></html>"""
LOGIN = '<html><body><form method="post"><input name="pw" type="password"></form></body></html>'


def _products() -> dict[int, dict]:
    return {
        1: {"name": "Tee", "price": "9", "sku": "T-1", "status": "enabled", "description": "One"},
        2: {"name": "Mug", "price": "4", "sku": "M-2", "status": "disabled", "description": "Two"},
        3: {"name": "Cap", "price": "6", "sku": "C-3", "status": "enabled", "description": "Tri"},
        4: {"name": "Bag", "price": "8", "sku": "B-4", "status": "enabled", "description": "For",
            "upload": True},
    }


class _Other(BaseHTTPRequestHandler):
    hits: list[str] = []

    def do_GET(self) -> None:
        _Other.hits.append(self.path)
        self.send_response(204)
        self.end_headers()

    def do_POST(self) -> None:
        self.do_GET()

    def log_message(self, *args: object) -> None:
        pass


class _Admin(BaseHTTPRequestHandler):
    other = ""
    products: dict[int, dict] = {}
    requests: list[tuple[str, str, str]] = []  # method, path, who (browser or http client)
    posts: list[dict] = []
    need_header = False

    def _send(self, body: str, kind: str = "text/html", status: int = 200) -> None:
        raw = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _note(self) -> bool:
        who = "browser" if "Mozilla" in self.headers.get("User-Agent", "") else "http"
        _Admin.requests.append((self.command, self.path, who))
        logged_in = "sid=ok" in self.headers.get("Cookie", "")
        return logged_in and (not _Admin.need_header or self.headers.get("X-Admin") == STORED)

    def do_GET(self) -> None:
        allowed = self._note()
        if self.path == "/hop":
            self.send_response(302)
            self.send_header("Location", f"{_Admin.other}/hopped")
            self.end_headers()
            return
        page = re.fullmatch(r"/products/(\d+)/edit", self.path)
        data = re.fullmatch(r"/products/(\d+)\.json", self.path)
        if not allowed:
            self._send(LOGIN)
        elif page:
            self._send(PAGE % {"id": page[1], "key": KEY, "other": _Admin.other})
        elif data:
            self._send(json.dumps(_Admin.products[int(data[1])]), "application/json")
        else:
            self._send("not found", status=404)

    def do_POST(self) -> None:
        allowed = self._note()
        body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
        pairs = parse_qsl(body, keep_blank_values=True)
        _Admin.posts.append({"path": self.path, "pairs": pairs})
        save = re.fullmatch(r"/products/(\d+)/save", self.path)
        if not (allowed and save and dict(pairs).get("form_key") == KEY):
            self._send("refused", status=403)
            return
        _Admin.products[int(save[1])].update({k: v for k, v in pairs if k in FIELDS})
        self.send_response(302)
        self.send_header("Location", f"/products/{save[1]}/edit")
        self.end_headers()

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture(autouse=True)
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    store: dict = {}
    keyring = "site2cli.auth.manager.keyring."
    monkeypatch.setattr(keyring + "set_password", lambda s, k, v: store.__setitem__((s, k), v))
    monkeypatch.setattr(keyring + "get_password", lambda s, k: store.get((s, k)))
    monkeypatch.setattr(keyring + "delete_password", lambda s, k: store.pop((s, k), None))
    reset_config()
    _Admin.products, _Admin.requests, _Admin.posts, _Admin.need_header = _products(), [], [], False
    _Other.hits = []
    yield tmp_path
    extra_headers.set({})
    reset_config()


@pytest.fixture
def base_url() -> Iterator[str]:
    servers = [ThreadingHTTPServer(("127.0.0.1", 0), h) for h in (_Admin, _Other)]
    for srv in servers:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    base, _Admin.other = (f"http://127.0.0.1:{srv.server_address[1]}" for srv in servers)
    CookieManager().set_all(
        site_key(base), [{"name": "sid", "value": "ok", "domain": "127.0.0.1", "path": "/"}]
    )
    yield base
    for srv in servers:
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


def _register(base_url: str, *products: int) -> str:
    """Register the save step as captured on ``products``, without a browser."""
    posts = [
        FormPost(
            page=f"{base_url}/products/{n}/edit",
            url=f"{base_url}/products/{n}/save",
            pairs=[("form_key", "fk-old"), *((k, _Admin.products[n][k]) for k in FIELDS)],
        )
        for n in products
    ]
    domain = site_key(base_url)
    action, note = asyncio.run(register_form_post(_get_registry(), domain, base_url, posts, set()))
    assert action is not None, note
    _Admin.requests.clear()
    return action.name


def _run(base_url: str, name: str, *args: str) -> dict:
    result = CliRunner().invoke(app, ["run", site_key(base_url), name, "--json", *args])
    return json.loads(result.output)


def _writes(who: str) -> list[tuple[str, str, str]]:
    return [r for r in _Admin.requests if r[0] != "GET" and r[2] == who]


def test_without_the_flag_another_record_is_refused_as_before(base_url: str) -> None:
    name = _register(base_url, 1)
    before = _products()
    result = _run(base_url, name, "products_id=2", "price=5", "--submit")
    assert result["invalid_arguments"] and result["submitted"] is False, result
    assert "The page of this record does not hold field(s)" in result["error"]
    assert "pass them explicitly. Nothing was sent." in result["error"]
    assert "values_from" not in result
    assert not _Admin.posts and _Admin.products == before
    assert {who for _, _, who in _Admin.requests} == {"http"}  # no browser was opened


def test_with_the_flag_one_field_changes_and_the_rest_are_the_records_own(
    base_url: str, chromium: None
) -> None:
    name = _register(base_url, 1)
    result = _run(
        base_url, name, "products_id=2", "price=5", "--submit", "--read-with-browser"
    )
    assert result["outcome"] == "success" and result["submitted"] is True, result
    assert result["values_from"] == "browser" and result["transport"] == "http"
    assert _Admin.products[2] == {**_products()[2], "price": "5"}
    assert _Admin.products[1] == _products()[1]  # the captured record is untouched
    sent = _Admin.posts[-1]
    assert sent["path"] == "/products/2/save"
    # The record's own values, not the captured ones; the key is the page's.
    assert sent["pairs"] == [
        ("form_key", KEY), ("name", "Mug"), ("price", "5"), ("sku", "M-2"),
        ("status", "disabled"), ("description", "Two"),
    ]
    # On the captured record too, the form's current value beats the captured one.
    _Admin.products[1]["sku"] = "T-1b"
    assert _run(base_url, name, "name=Tee2", "--submit", "--read-with-browser")["submitted"]
    assert _Admin.products[1] == {**_products()[1], "name": "Tee2", "sku": "T-1b"}


def test_browser_read_sends_no_write_and_nothing_to_another_port(
    base_url: str, chromium: None
) -> None:
    AuthManager().store_header(site_key(base_url), "X-Admin", STORED)
    _Admin.need_header = True  # the stored header and cookie reach the browser's requests
    name = _register(base_url, 1)
    result = _run(
        base_url, name, "products_id=2", "price=5", "--submit", "--read-with-browser"
    )
    assert result["outcome"] == "success", result
    # The page's own POST, its image on another port and its redirect to that
    # port were all stopped in the browser.
    assert _writes("browser") == []
    assert ("GET", "/products/2.json", "browser") in _Admin.requests
    assert _writes("http") == [("POST", "/products/2/save", "http")]  # once, never retried
    assert len(_Admin.posts) == 1
    assert _Other.hits == []
    assert STORED not in json.dumps(result) and KEY not in json.dumps(result)


def test_merged_action_takes_its_required_fields_from_the_browser_read(
    base_url: str, chromium: None
) -> None:
    name = _register(base_url, 1, 2)
    refused = _run(base_url, name, "products_id=3", "price=7", "--submit")
    assert "Missing required argument(s)" in refused["error"] and not _Admin.posts
    for field in ("name", "sku", "status", "description"):
        assert field in refused["error"]

    result = _run(
        base_url, name, "products_id=3", "price=7", "--submit", "--read-with-browser"
    )
    assert result["outcome"] == "success" and result["values_from"] == "browser", result
    assert _Admin.products[3] == {**_products()[3], "price": "7"}
    assert len(_Admin.posts) == 1


def test_form_with_a_file_input_is_refused_and_nothing_is_sent(
    base_url: str, chromium: None
) -> None:
    name = _register(base_url, 1)
    result = _run(
        base_url, name, "products_id=4", "price=5", "--submit", "--read-with-browser"
    )
    assert result["submitted"] is False and "file input" in result["error"], result
    assert not _Admin.posts and _Admin.products[4] == _products()[4]


def test_default_path_loads_no_browser_and_the_flag_says_what_to_install(
    base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = _register(base_url, 1)
    # As on a machine without the browser extra: any import of Playwright fails.
    monkeypatch.setitem(sys.modules, "playwright", None)
    monkeypatch.setitem(sys.modules, "playwright.async_api", None)
    monkeypatch.delitem(sys.modules, "site2cli.browser.form_read", raising=False)

    assert _run(base_url, name, "price=5", "--submit")["outcome"] == "success"
    assert _Admin.products[1]["price"] == "5"
    assert "site2cli.browser.form_read" not in sys.modules

    result = _run(base_url, name, "price=6", "--submit", "--read-with-browser")
    assert result["outcome"] == "failed" and result["submitted"] is False, result
    assert "site2cli[browser]" in result["error"] and "Nothing was sent" in result["error"]
    assert _Admin.products[1]["price"] == "5" and len(_Admin.posts) == 1


def test_flag_is_refused_without_submit_and_on_an_action_that_is_no_captured_form(
    base_url: str,
) -> None:
    name = _register(base_url, 1)
    alone = CliRunner().invoke(app, ["run", site_key(base_url), name, "--read-with-browser"])
    assert alone.exit_code == 2 and "--submit" in alone.output

    registry = _get_registry()
    site = registry.get_site(site_key(base_url))
    action = site.actions[-1]
    action.endpoint.html_form_submit.pop("captured")
    registry.add_site(site)
    result = _run(base_url, name, "--submit", "--read-with-browser")
    assert result["invalid_arguments"] and "captured" in result["error"], result
    assert not _Admin.requests
