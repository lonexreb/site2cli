"""A form POST captured in `discover --interactive` as a write action (issue #122).

The fixture's form does not exist in the page's HTML: a script creates the
form, its fields, the select's options and the button that submits it. The
form key is tied to the session cookie, so a stored key would be refused: the
server, not the test, says whether a run re-read it.
"""

from __future__ import annotations

import asyncio
import io
import json
import re
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest
from typer.testing import CliRunner

from site2cli.cli import _get_registry, app
from site2cli.config import extra_headers, reset_config
from site2cli.content.captured_forms import FormPost, group_posts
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
COMMENT = """<html><head><title>Order %(order)s</title></head><body>
<input type="hidden" name="form_key" value="%(key)s">
<textarea id="c" aria-label="Comment"></textarea>
<button type="button" onclick="send()">Submit Comment</button><div id="out"></div>
<script>function send() {
  const text = document.getElementById('c').value;
  const key = document.querySelector('[name=form_key]').value;
  const json = %(json)s;
  fetch('/orders/%(order)s/comment/' + (json ? 'json' : 'add'), {
    method: 'POST',
    headers: json ? {'Content-Type': 'application/json'} : {'X-Requested-With': 'XMLHttpRequest'},
    body: json ? JSON.stringify({comment: text})
               : new URLSearchParams({form_key: key, comment: text}),
  }).then(r => r.text()).then(t => { document.getElementById('out').textContent = t; });
}</script></body></html>"""
# Save first posts the fields to /validate by fetch, then submits the form to /save.
PRECHECK = """<html><body><form id="f" method="post" action="/catalog/5/save">
<input type="hidden" name="form_key" value="fk-static">
<input name="name" aria-label="Name" value="Tee"><input name="price" aria-label="Price" value="9">
<button type="button" onclick="save()">Save</button></form>
<script>function save() {
  const f = document.getElementById('f');
  const body = new URLSearchParams({name: f.elements.name.value, price: f.elements.price.value});
  fetch('/catalog/5/validate', {method: 'POST', body}).then(() => f.submit());
}</script></body></html>"""
LOGIN = '<html><body><form method="post"><input name="pw" type="password"></form></body></html>'
# An order's comment block as a shop admin draws it (issue #133): its controls
# are inside no form, a script posts them; a filter form shares a field name.
HISTORY = """<html><body><input type="hidden" name="form_key" value="%(key)s">
<form method="get" action="/orders"><select name="history[status]">
<option value="closed" selected>Closed</option></select></form>
<div id="order_history_block"><select name="history[status]">
<option value="pending">Pending</option><option value="%(status)s" selected>Now</option></select>
<textarea name="history[comment]"></textarea>
<input type="checkbox" name="history[notify]" value="1"></div>%(more)s</body></html>"""
# Saving navigates to a page that loads its data with a form-encoded XHR POST.
WIZARD = """<html><body><form method="post" action="/wizard/save">
<input name="title" aria-label="Title" value="T"><button type="submit">Save</button></form>
</body></html>"""
WIZARD_NEXT = """<html><body><div id="out"></div><script>
fetch('/wizard/id/7', {method: 'POST', headers: {'X-Requested-With': 'XMLHttpRequest'},
  body: new URLSearchParams({step: '1'})}).then(r => r.text())
  .then(t => { document.getElementById('out').innerHTML = t; });
</script></body></html>"""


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


def _review_page(review: int, key: str, record: dict) -> str:
    """A review's edit form, in the page's HTML, holding that record's content."""
    options = "".join(
        f'<option value="{v}"{" selected" * (record["status_id"] == v)}>{v}</option>'
        for v in ("1", "2")
    )
    stores = search = ""
    if _Shop.stores:
        stores = _hidden(("stores[]", "1"), ("stores[]", "2"))
        search = f'<form method="post" action="/search">{_hidden(("stores[]", "9"))}</form>'
    return f"""<html><body><form id="edit" method="post" action="/reviews/{review}/save">
<input type="hidden" name="form_key" value="{key}"><input type="hidden" name="id" value="{review}">
{stores}
<input name="nickname" value="{record['nickname']}"><input name="title" value="{record['title']}">
<textarea name="detail">{record['detail']}</textarea>
<select name="status_id">{options}</select></form>{search}</body></html>"""


# Order -> its line-item ids and the quantity each still has to ship (issue #127).
LINE_ITEMS = {298: {1561: "1", 1563: "1"}, 299: {1565: "2", 1566: "3"}, 300: {}}


def _shipment_page(order: int) -> str:
    """A "new shipment" form in the page's HTML: one quantity field per line item of
    the order, named by the item's id. Tracking fields are added by script on the
    real page, so they are not here."""
    items = "".join(
        f'<input name="shipment[items][{item}]" value="{qty}">'
        for item, qty in LINE_ITEMS[order].items()
    )
    return (
        f'<html><body><form method="post" action="/shipments/{order}/save">'
        f'<input type="hidden" name="form_key" value="fk-ship">{items}'
        '<textarea name="shipment[comment_text]"></textarea>'
        '<button type="submit">Submit Shipment</button></form></body></html>'
    )


QTY = "product[quantity_and_stock_status][qty]"
SPECIAL = "product[special_price]"
ATTRIBUTE_SET = {237: 9, 721: 4, 1573: 9}


def _admin_save(product: int) -> str:
    """A long target path with several id-like segments, as a shop admin has."""
    return (
        f"/admin/catalog/product/save/id/{product}/type/simple/store/0"
        f"/set/{ATTRIBUTE_SET[product]}/back/edit"
    )


def _admin_fields(product: int) -> list[tuple[str, str]]:
    """What each product's form posts: only product 237 has a quantity field."""
    stock = [(QTY, "100")] if product == 237 else []
    return [("product[name]", f"Tee {product}"), (SPECIAL, ""), *stock]


def _admin_page(product: int) -> str:
    """A product form built by script and sent as multipart: no field is in the HTML."""
    fields = "".join(
        f"add('input', '{name}', '{name}', '{value}');" for name, value in _admin_fields(product)
    )
    return "<html><body>" + SCRIPT % {
        "action": _admin_save(product), "enctype": "f.enctype = 'multipart/form-data';",
        "fields": fields, "button": "Save",
    } + "</body></html>"


def _record(review: int) -> dict:
    return {
        "nickname": f"nick{review}", "title": f"Title {review}", "detail": "d", "status_id": "1"
    }


UPLOAD = "<html><body>" + SCRIPT % {
    "action": "/upload/save", "enctype": "f.enctype = 'multipart/form-data';",
    "fields": "add('input', 'title', 'Title', 'x'); add('textarea', 'body', 'Body', 'a\\nb');",
    "button": "Upload",
} + "</body></html>"
UPLOAD_FILE = "<html><body>" + SCRIPT % {
    "action": "/upload/save", "enctype": "f.enctype = 'multipart/form-data';",
    "fields": "add('input', 'title', 'Title', 'x'); add('input', 'doc', 'Doc', undefined, 'file');",
    "button": "Upload",
} + "</body></html>"
# The same form with a file chosen by script, as a user would through the file dialog.
UPLOAD_CHOSEN = UPLOAD_FILE.replace(
    "add('input', 'doc', 'Doc', undefined, 'file');",
    "const d = add('input', 'doc', 'Doc', undefined, 'file'); const dt = new DataTransfer();"
    " dt.items.add(new File(['hi'], 'a.txt')); d.files = dt.files;",
)
ACCOUNT = "<html><body>" + SCRIPT % {
    "action": "/account/save", "enctype": "",
    "fields": "add('input', 'email', 'Email', 'a@example.com');"
    " add('input', 'current', 'Current', '', 'password');",
    "button": "Save",
} + "</body></html>"


# A record's edit form (issue #133): a Save posts it whole, edited or not. In mode
# "note_script" a script builds the same form, so the HTML holds none of its values.
NOTE = """<html><head><title>Note</title></head><body>
<form method="post" action="/notes/save"><input type="hidden" name="form_key" value="fk-note">
<input name="title" aria-label="Title" value="Old title">
<textarea name="body" aria-label="Body">line one
line two</textarea>%s
<button type="submit">Save</button></form></body></html>"""
NOTE_SCRIPT = "<html><body>" + SCRIPT % {
    "action": "/notes/save", "enctype": "",
    "fields": "add('input', 'title', 'Title', 'Old title');"
    " add('textarea', 'body', 'Body', 'line one\\nline two');",
    "button": "Save",
} + "</body></html>"


def _goods_page(product: int, drawn: bool = False, box: object = False) -> str:
    """A product form built by script (no field is in the HTML): a name, a price
    and a status. ``drawn`` adds a switch that is no form control and has no
    name: clicking it sets the status through the page's script."""
    fields = """add('input', 'product[name]', 'Name', 'Tee');
add('input', 'product[price]', 'Price', '9.00');
const st = add('select', 'product[status]', 'Status');
for (const v of ['1', '2']) st.add(new Option('Status ' + v, v));"""
    if box:
        fields += "\nconst cb = add('input', 'product[featured]', 'Featured', '1', 'checkbox');"
    if box == "saves":
        # The switch saves at once: its change handler posts the form by fetch.
        fields += """
cb.onchange = () => fetch(f.action, {method: 'POST',
  headers: {'X-Requested-With': 'XMLHttpRequest'}, body: new URLSearchParams(new FormData(f))});"""
    if drawn:
        fields += """
const sw = document.createElement('div'); sw.setAttribute('role', 'switch');
sw.setAttribute('aria-label', 'Enable product'); sw.setAttribute('aria-checked', 'true');
sw.tabIndex = 0; sw.textContent = 'on'; sw.onclick = () => { st.value = '2'; };
f.appendChild(sw);"""
    return "<html><body>" + SCRIPT % {
        "action": f"/goods/{product}/save", "enctype": "", "fields": fields, "button": "Save",
    } + "</body></html>"


class _Shop(BaseHTTPRequestHandler):
    requests: list[tuple[str, str]] = []
    posts: list[dict] = []
    keys: list[str] = []  # every form key handed out
    reviews: dict[int, dict] = {}  # review id -> its content, changed by a save
    pages: dict[int, dict] = {}  # CMS page id -> its content
    stores = False
    validate_delay = 0.0  # seconds before a pre-check is answered
    shipped: set[int] = set()  # orders whose shipment was submitted (mode "one_shot")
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
        elif path == "/upload-file":
            self._send(200, UPLOAD_FILE)
        elif path == "/upload-chosen":
            self._send(200, UPLOAD_CHOSEN)
        elif path == "/account":
            self._send(200, ACCOUNT)
        elif path == "/wizard/next":
            self._send(200, WIZARD_NEXT)
        elif parts[0] == "wizard":
            self._send(200, WIZARD)
        elif parts[0] == "notes":
            self._send(200, NOTE_SCRIPT if self.mode == "note_script" else NOTE % "")
        elif parts[0] == "catalog" and self.mode == "late_save":
            # The save waits for events, not for a timer (issue #146): the form is sent
            # once the check has answered and the user has typed into Price again.
            # In either order: the listener is there from the click on.
            typed = (
                "function save() { const typed = new Promise(done => document.getElementById('f')"
                ".elements.price.addEventListener('input', done, {once: true}));"
            )
            page = PRECHECK.replace("function save() {", typed)
            self._send(200, page.replace("f.submit()", "typed.then(() => f.submit())"))
        elif parts[0] == "catalog":
            self._send(200, PRECHECK)
        elif parts[0] == "admin":
            self._send(200, _admin_page(int(parts[-1])))
        elif parts[0] == "goods":
            self._send(
                200,
                _goods_page(
                    int(parts[1]),
                    drawn=self.mode == "drawn",
                    box={"box": True, "saves": "saves"}.get(self.mode, False),
                ),
            )
        elif parts[0] == "cms":
            # The form is in the HTML only in mode "cms_html": else a script builds it.
            page = self.pages[int(parts[-1])]
            form = (
                f'<form method="post" action="/cms/save"><input name="page_id" value="{parts[-1]}">'
                f'<input name="title" value="{page["title"]}">'
                f'<textarea name="content">{page["content"]}</textarea></form>'
            )
            self._send(200, f"<html><body>{form * (self.mode == 'cms_html')}</body></html>")
        elif parts[0] == "shipments" and int(parts[1]) in self.shipped:
            self._send(302, Location="/saved")  # fully shipped: no form any more
        elif parts[0] == "shipments":
            self._send(200, _shipment_page(int(parts[1])))
        elif parts[0] == "product":
            price = {
                "enabled": '<input name="product[price]" value="">',
                "disabled": '<input name="product[price]" value="" disabled>',
                "priced": '<input name="product[price]" value="70.00">',
            }.get(self.mode, "")
            self._send(
                200,
                '<html><body><form method="post" action="/product/save">'
                f'<input name="product[name]" value="Tee">{price}</form></body></html>',
            )
        elif path == "/login" or (self.mode == "logged_out" and parts[-1] == "ship"):
            self._send(200, LOGIN)
        elif self.mode == "empty" and parts[-1] == "ship":
            self._send(204)
        elif (
            parts[-1] in ("ship", "comment", "json-comment", "push-comment", "history")
            or parts[0] == "reviews"
        ):
            sid = self._sid() or f"s{len(self.keys) + 1}"
            type(self).keys.append(f"fk-{sid}-Zq9")
            number = int(parts[1])
            page = _ship(number, self.keys[-1])
            if "comment" in parts[-1]:
                json_body = "true" if parts[-1] == "json-comment" else "false"
                page = COMMENT % {"order": number, "key": self.keys[-1], "json": json_body}
            if parts[-1] == "push-comment":
                # The script changes the address, then posts: still the same document.
                push = "function send() { history.pushState({}, '', '?sent=1');"
                page = page.replace("function send() {", push)
            if parts[-1] == "history":
                block = HISTORY.split("<div")[1].split("</div>")[0].replace("Now", "Then")
                page = HISTORY % {
                    "key": self.keys[-1],
                    "status": f"status-{number}",
                    # A second such block: which one the script reads is not known.
                    "more": f"<div{block}</div>" % {"status": "other"} * (self.mode == "twice"),
                }
            if parts[0] == "reviews":
                record = self.reviews.get(number, _record(number))
                page = _review_page(number, self.keys[-1], record)
            self._send(200, page, Set_Cookie=f"sid={sid}; Path=/")
        else:
            self._send(200, '<html><body><div class="message-success">Done.</div></body></html>')

    def do_POST(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        type(self).requests.append(("POST", path))
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        kind = self.headers.get("Content-Type") or ""
        fields = dict(parse_qsl(body, keep_blank_values=True)) if "urlencoded" in kind else {}
        if "multipart" in kind:
            fields = dict(re.findall(r'name="([^"]+)"\r\n\r\n(.*?)\r\n--', body, re.S))
        sent = {"path": path, "fields": fields}
        if "stores[]" in fields:
            sent["pairs"] = parse_qsl(body, keep_blank_values=True)
        if "multipart" in kind:
            sent["multipart"] = True
            files = re.findall(
                r'name="([^"]+)"; filename="([^"]*)"\r\nContent-Type: ([^\r]+)\r\n\r\n(.*?)\r\n--',
                body, re.S,
            )
            if files:  # (name, filename, type, content) of each file part
                sent["files"] = files
        if urlsplit(self.path).query:
            sent["query"] = urlsplit(self.path).query
        type(self).posts.append(sent)
        parts = path.strip("/").split("/")
        if self.mode == "rate_limited":
            self._send(429, "slow down", Retry_After="0")
        elif parts[-2:] == ["comment", "json"] or parts[-1] == "validate":
            time.sleep(self.validate_delay)  # a slow pre-check (issue #146)
            self._send(200, '{"ok": true}', "application/json")
        elif path == "/wizard/save":
            self._send(302, Location="/wizard/next")
        elif parts[0] == "wizard":
            self._send(200, "<ul><li>Step 1</li></ul>")
        elif parts[-2:] == ["history", "add"]:
            ok = fields.get("form_key") == f"fk-{self._sid()}-Zq9"
            self._send(200, json.dumps({"error": not ok}), "application/json")
        elif parts[0] == "product" and self.mode == "strict" and "product[price]" not in fields:
            self._send(500)  # a required field is missing: nothing is created, nothing is said
        elif parts[-2:] == ["comment", "add"]:
            sent["requested_with"] = self.headers.get("X-Requested-With")
            if fields.get("form_key") != f"fk-{self._sid()}-Zq9":
                error = {"error": True, "message": "Invalid Form Key. Please refresh the page."}
                self._send(200, json.dumps(error), "application/json")
            elif not fields.get("comment"):
                error = {"error": True, "message": "Please enter a comment."}
                self._send(200, json.dumps(error), "application/json")
            elif self.mode == "fragment":
                self._send(200, f"<ul><li>{fields['comment']}</li></ul>")
            else:
                self._send(200, '{"error": false}', "application/json")
        elif parts[0] == "cms":
            self.pages[int(fields["page_id"])].update(
                {k: v for k, v in fields.items() if k != "page_id"}
            )
            self._send(302, Location="/saved")
        elif parts[0] == "product" and self.mode == "enabled" and "product[price]" not in fields:
            self._send(200, '<html><body><div class="message-error">Price?</div></body></html>')
        elif parts[0] not in ("orders", "reviews"):
            if self.mode == "one_shot" and parts[0] == "shipments":
                self.shipped.add(int(parts[1]))
            self._send(302, Location="/saved")
        elif fields.get("form_key") != f"fk-{self._sid()}-Zq9":
            self._send(302, Location="/login")  # a key from another session
        elif parts[0] == "reviews":
            if int(parts[1]) in self.reviews and parts[2] == "save":
                kept = {k: v for k, v in fields.items() if k in self.reviews[int(parts[1])]}
                self.reviews[int(parts[1])].update(kept)
            self._send(302, Location="/saved")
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
    _Shop.stores = False
    _Shop.validate_delay = 0.0
    _Shop.shipped = set()
    _Shop.pages = {n: {"title": f"Page {n}", "content": f"Content {n}"} for n in (3, 5)}
    _Shop.reviews = {
        1: {"nickname": "Ann", "title": "Great", "detail": "Loved it", "status_id": "1"},
        2: {"nickname": "Bob", "title": "Poor", "detail": "Broke", "status_id": "1"},
    }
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


def _review(base_url: str, review: int, target: str, multipart: bool = False):
    from site2cli.content.captured_forms import FormPost

    return FormPost(
        page=f"{base_url}/reviews/{review}",
        url=f"{base_url}/reviews/{review}/{target}",
        pairs=[("form_key", BROWSER_KEY), ("id", str(review)), ("title", "Fine")],
        multipart=multipart,
    )


def _register(
    base_url: str,
    *posts: object,
    secrets: frozenset[str] = frozenset(),
    confirm: object = None,
    **more: object,
):
    from site2cli.discovery.interactive import register_form_post

    domain = site_key(base_url)
    found = asyncio.run(
        register_form_post(
            _get_registry(), domain, base_url, list(posts), set(secrets),
            **({"confirm": confirm} if confirm else {}), **more,
        )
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
    assert "captured once" in note and "already ran" in note and "same record" in note
    # The literal ids are named: the one in the URL and the one in a field name.
    assert "orders_id=230" in note and "shipment[items][1565]" in note
    endpoint = action.endpoint
    captured = endpoint.html_form_submit["captured"]
    assert (endpoint.method, endpoint.path_pattern, action.tier) == (
        "POST", "/orders/{orders_id}/ship/save", Tier.API,
    )
    assert captured["page"] == "/orders/{orders_id}/ship" and captured["captures"] == 1
    assert captured["defaults"] == {"orders_id": "230"}  # literal unless given
    assert not any(p.required for p in endpoint.parameters)
    assert [f["name"] for f in captured["fields"]] == [
        "form_key", "order_id", "shipment[items][1565]", "carrier", "tracking",
    ]
    assert captured["fields"][0] == {"name": "form_key", "from": "page"}  # no value
    assert not is_replay_safe(endpoint)
    # The key is a parameter of nothing: it cannot be given, only re-read.
    assert [p.name for p in endpoint.parameters] == [
        "orders_id", "order_id", "shipment[items][1565]", "carrier", "tracking",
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
        ("orders_id=232", "items_id=1569", "tracking=T", "order_id=231"),  # bound to orders_id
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
    assert endpoint.path_pattern == "/orders/{orders_id}/ship/save"
    assert captured["page"] == "/orders/{orders_id}/ship" and captured["captures"] == 2
    assert "defaults" not in captured and "already ran" not in note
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


def test_one_capture_runs_on_another_record_when_its_ids_are_given(base_url: str) -> None:
    action, _ = _register(base_url, _review(base_url, 353, "save"))
    same = _run(base_url, action.name, "--submit")
    assert same["outcome"] == "success" and _Shop.posts[-1]["path"] == "/reviews/353/save"

    _Shop.requests.clear()
    other = _run(base_url, action.name, "reviews_id=354", "--submit")
    assert other["outcome"] == "success", other
    assert _Shop.requests[:2] == [("GET", "/reviews/354"), ("POST", "/reviews/354/save")]
    # Not the captured record's title ("Fine"): what review 354's own page holds.
    assert _Shop.posts[-1]["fields"] == {
        "form_key": _Shop.keys[-1], "id": "354", "title": "Title 354",
    }
    _Shop.requests.clear()
    for args in (
        ("reviews_id=354", "nope=1"), ("reviews_id=../x",), ("reviews_id=",),
        ("reviews_id=354", "id=354"),  # read from the page, never given
    ):
        result = _run(base_url, action.name, *args, "--submit")
        assert result["invalid_arguments"] and result["dispatched"] is False, (args, result)
    assert _Shop.requests == []


def test_two_targets_from_one_page_are_two_actions(base_url: str) -> None:
    save, _ = _register(base_url, _review(base_url, 353, "save"))
    delete, _ = _register(base_url, _review(base_url, 353, "delete"))
    assert (save.name, delete.name) == (
        "submit_reviews_reviews_id_save", "submit_reviews_reviews_id_delete",
    )
    actions = _get_registry().get_site(site_key(base_url)).actions
    assert {a.name for a in actions} == {save.name, delete.name}  # neither replaced the other
    for action, path in ((save, "/reviews/353/save"), (delete, "/reviews/353/delete")):
        assert _run(base_url, action.name, "--submit")["outcome"] == "success"
        assert _Shop.posts[-1]["path"] == path


def test_replacing_an_action_that_has_another_target_asks_first(base_url: str) -> None:
    from rich.console import Console

    from site2cli.discovery.interactive import InteractiveSession, offer_form_actions

    # The same path, told apart only by the query string: one action name.
    save, delete = _review(base_url, 353, "act?do=save"), _review(base_url, 353, "act?do=delete")
    out = io.StringIO()
    answers = iter(["y", "y", "n"])  # register save; register delete; replace? no
    asked: list[str] = []

    def read(prompt: str) -> str | None:
        asked.append(prompt)
        return next(answers, None)

    session = InteractiveSession(None, base_url, read, Console(file=out, width=500))
    session.form_posts = [save, delete]
    domain = site_key(base_url)
    names = asyncio.run(offer_form_actions(session, _get_registry(), domain, base_url))
    assert names == ["submit_reviews_reviews_id_act"]
    assert "do=save" in asked[2] and "do=delete" in asked[2] and "Replace" in asked[2]
    assert "Not registered" in out.getvalue()
    target = _action(base_url).endpoint.html_form_submit["captured"]["target"]
    assert target.endswith("do=save")  # the first one is still there

    replaced, note = _register(base_url, delete, confirm=lambda question: True)
    assert replaced is not None and "replaced" in note and "do=save" in note
    assert len(_get_registry().get_site(domain).actions) == 1
    assert _run(base_url, replaced.name, "--submit")["outcome"] == "success"
    assert _Shop.posts[-1]["query"] == "do=delete"
    # Capturing the same target again is not a replacement to ask about.
    again, note = _register(base_url, delete)
    assert again is not None and "replaced" not in note


def test_multipart_body_is_read_only_when_it_holds_no_file() -> None:
    from site2cli.content.captured_forms import encode_multipart, parse_multipart

    kind = "multipart/form-data; boundary=XX"
    text = (
        '--XX\r\nContent-Disposition: form-data; name="title"\r\n\r\nh\u00e9 llo\r\n'
        '--XX\r\nContent-Disposition: form-data; name="body"\r\n\r\na\r\nb\r\n--XX--\r\n'
    )
    assert parse_multipart(kind, text) == ([("title", "h\u00e9 llo"), ("body", "a\r\nb")], [])
    # A file input left empty: a marker at its position among the text fields, no field.
    empty = (
        '--XX\r\nContent-Disposition: form-data; name="title"\r\n\r\nT\r\n'
        '--XX\r\nContent-Disposition: form-data; name="doc"; filename=""\r\n'
        "Content-Type: application/octet-stream\r\n\r\n\r\n"
        '--XX\r\nContent-Disposition: form-data; name="body"\r\n\r\nB\r\n--XX--\r\n'
    )
    assert parse_multipart(kind, empty) == ([("title", "T"), ("body", "B")], [(1, "doc")])
    assert encode_multipart(*parse_multipart(kind, empty), boundary="XX")[0].decode() == empty
    # An empty name with content is still a file.
    filled = empty.replace("\r\n\r\n\r\n--XX", "\r\n\r\nx\r\n--XX")
    assert filled != empty and parse_multipart(kind, filled) is None
    file_part = (
        '--XX\r\nContent-Disposition: form-data; name="doc"; filename="a.txt"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n\r\n--XX--\r\n"
    )
    assert parse_multipart(kind, file_part) is None  # a chosen file, even an empty one
    assert parse_multipart(kind, None) is None  # a body the browser would not hand over
    # A part whose body is itself multipart has content, whatever its filename says.
    nested = empty.replace(
        "Content-Type: application/octet-stream\r\n\r\n\r\n",
        "Content-Type: multipart/mixed; boundary=YY\r\n\r\n--YY\r\n\r\nx\r\n--YY--\r\n\r\n",
    )
    assert nested != empty and parse_multipart(kind, nested) is None
    # Two file inputs next to each other keep their order.
    two = encode_multipart([("title", "T")], [(1, "a"), (1, "b")], boundary="XX")[0].decode()
    assert two.index('name="a"') < two.index('name="b"')
    assert parse_multipart(kind, two) == ([("title", "T")], [(1, "a"), (1, "b")])


def test_multipart_capture_is_sent_as_multipart(base_url: str) -> None:
    action, note = _register(base_url, _review(base_url, 353, "save", multipart=True))
    assert action is not None, note
    assert action.endpoint.html_form_submit["captured"]["enctype"] == "multipart"
    result = _run(base_url, action.name, "title=Better", "--submit")
    assert result["outcome"] == "success", result
    assert _Shop.posts[-1] == {
        "path": "/reviews/353/save", "multipart": True,
        "fields": {"form_key": _Shop.keys[-1], "id": "353", "title": "Better"},
    }


def test_different_field_sets_of_one_step_are_one_group(base_url: str) -> None:
    from site2cli.content.captured_forms import group_posts

    # A script-built form posts another set of fields per record (issue #127);
    # another target is still another step.
    a, b = _post(base_url, 230), _post(base_url, 231, extra="1")
    other = _review(base_url, 5, "save")
    assert [len(g) for g in group_posts([a, b, other, _post(base_url, 233)])] == [3, 1]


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
    sent = next(
        e["request"]["postData"]
        for e in json.loads(text)["log"]["entries"]
        if e["request"]["method"] == "POST"
    )
    assert {"name": "carrier", "value": "fedex"} in sent["params"]
    assert {"name": "form_key", "value": "[redacted]"} in sent["params"]
    assert "carrier=fedex" in sent["text"]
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
    assert "No spec, client or report was written" in out
    assert _Shop.posts[0]["fields"]["carrier"] == "fedex"  # really sent, once, by the browser
    assert len(_Shop.posts) == 1

    action = _action(base_url)
    captured = action.endpoint.html_form_submit["captured"]
    assert action.name == "submit_orders_orders_id_ship_save" and "already ran" in out
    # The carrier and the tracking number were this session's choices: no value is kept.
    assert {"name": "carrier", "edited": True} in captured["fields"]
    assert {"name": "form_key", "from": "page"} in captured["fields"]
    assert not any(key in _stored(data_dir) or key in out for key in _Shop.keys)

    refused = _run(base_url, action.name, "tracking=TRK-2", "--submit")
    assert refused["invalid_arguments"] and "carrier" in refused["error"], refused
    result = _run(base_url, action.name, "tracking=TRK-2", "carrier=fedex", "--submit")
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
    assert action.endpoint.path_pattern == "/orders/{orders_id}/ship/save"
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

    # [1] Title  [2] Doc (a file input holding a file)  [3] the script's Upload button.
    code, out = _session(f"{base_url}/upload-chosen", data_dir, "3", "y", "done")
    assert _Shop.posts[-1]["files"] == [("doc", "a.txt", "application/octet-stream", "hi")]
    assert "file upload" in out and "cannot be registered" in out
    assert "Register the captured form POST" not in out
    assert _get_registry().get_site(site_key(base_url)) is None


def test_multipart_form_of_text_fields_is_captured_and_sent_as_multipart(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    # [1] Title  [2] Body  [3] the script's Upload button.
    code, out = _session(f"{base_url}/upload", data_dir, "fill 1 First", "3", "y", "done", "y")
    assert code == 0, out
    assert "Form POST /upload/save (2 fields, multipart)" in out
    assert _Shop.posts[0] == {
        "path": "/upload/save", "multipart": True, "fields": {"title": "First", "body": "a\r\nb"},
    }
    action = _action(base_url)
    assert action.endpoint.html_form_submit["captured"]["enctype"] == "multipart"
    result = _run(base_url, action.name, "title=Second", "--submit")
    assert result["outcome"] == "success", result
    assert _Shop.posts[-1] == {
        "path": "/upload/save", "multipart": True, "fields": {"title": "Second", "body": "a\r\nb"},
    }


def test_form_with_a_file_input_left_empty_registers_and_sends_the_empty_part(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    empty = [("doc", "", "application/octet-stream", "")]
    # [1] Title  [2] Doc (a file input, untouched)  [3] the script's Upload button.
    code, out = _session(f"{base_url}/upload-file", data_dir, "fill 1 First", "3", "y", "done", "y")
    assert code == 0, out
    assert "Form POST /upload/save (1 fields, multipart, 1 empty file field)" in out
    assert _Shop.posts[0]["files"] == empty  # what the browser itself sent
    flat = " ".join(out.split())
    assert "file field(s) left empty" in flat and "sent empty on every run: doc" in flat
    action = _action(base_url)
    captured = action.endpoint.html_form_submit["captured"]
    assert captured["empty_files"] == [[1, "doc"]]
    assert [f["name"] for f in captured["fields"]] == ["title"]
    assert "doc" not in {p.name for p in action.endpoint.parameters}

    har = data_dir / "run.har"
    result = _run(base_url, action.name, "title=Second", "--submit", "--har", str(har))
    assert result["outcome"] == "success", result
    assert _Shop.posts[-1] == {
        "path": "/upload/save", "multipart": True, "fields": {"title": "Second"}, "files": empty,
    }
    entries = json.loads(har.read_text())["log"]["entries"]
    sent = next(e["request"] for e in entries if e["request"]["method"] == "POST")
    assert sent["postData"]["params"] == [
        {"name": "title", "value": "Second"}, {"name": "doc", "fileName": ""},
    ]
    assert 'name="doc"; filename=""\r\n' in sent["postData"]["text"]
    # It is no argument: uploading a file stays out of scope.
    refused = _run(base_url, action.name, "title=Third", "doc=x", "--submit")
    assert refused["outcome"] != "success" and len(_Shop.posts) == 2


def test_empty_file_part_is_kept_only_when_every_capture_of_the_step_had_it(
    base_url: str,
) -> None:
    from dataclasses import replace

    one = replace(_admin(base_url, 237), empty_files=[(0, "image")])
    two = replace(_admin(base_url, 721), empty_files=[(0, "image")])
    _, (action, note) = _offer(base_url, one, two)
    assert action.endpoint.html_form_submit["captured"]["empty_files"] == [[0, "image"]]
    assert "sent empty on every run: image" in note
    _, (action, note) = _offer(base_url, one, _admin(base_url, 721))
    assert action is None and "file field" in note
    # The same name posted another number of times (docs[]) is not the same set.
    twice = replace(two, empty_files=[(0, "image"), (0, "image")])
    _, (action, note) = _offer(base_url, one, twice)
    assert action is None and "file field" in note


def test_password_typed_into_a_script_built_form_is_not_saved_or_shown(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    # [1] Email  [2] Current (password)  [3] the script's Save button.
    code, out = _session(
        f"{base_url}/account", data_dir, f"fill 2 {SECRET}", "3", "y", "done", "y"
    )
    assert _Shop.posts[0]["fields"]["current"] == SECRET  # it was really typed and sent
    assert "Not registered" in out and "current" in out
    assert "password or secret-named field" in " ".join(out.split())
    assert "could not be inspected" not in out  # a confirmed password box, said as before
    assert SECRET not in out and SECRET not in _stored(data_dir)
    assert _get_registry().get_site(site_key(base_url)) is None


# --- a form sent by fetch/XHR (issue #127) -----------------------------------


def test_form_posted_by_fetch_is_offered_registered_and_judged_by_its_json(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    # [1] Comment  [2] the button whose script posts the form with fetch.
    code, out = _session(
        f"{base_url}/orders/230/comment", data_dir, "fill 1 Hello", "2", "y", "done", "y"
    )
    assert code == 0, out
    assert "may submit or change something" in out  # confirmed before the step
    assert "Form POST /orders/230/comment/add (2 fields, sent by fetch/XHR)" in out
    # Nothing tells a save from a call that loads data (issue #133): said twice.
    assert " ".join(out.split()).count("it may only load data: register it only if") == 2
    assert "Registered write action" in out and "--submit" in out
    # The POST answered JSON, yet it is this write action only: no plain API endpoint.
    assert "No spec, client or report was written" in out
    assert [p["fields"]["comment"] for p in _Shop.posts] == ["Hello"]

    actions = _get_registry().get_site(site_key(base_url)).actions
    assert len(actions) == 1 and not is_replay_safe(actions[0].endpoint)
    captured = actions[0].endpoint.html_form_submit["captured"]
    assert captured["xhr"] is True
    assert captured["fields"] == [
        {"name": "form_key", "from": "page"}, {"name": "comment", "value": "Hello"},
    ]
    assert not any(key in _stored(data_dir) or key in out for key in _Shop.keys)

    name = actions[0].name
    refused = _run(base_url, name, "comment=Again")
    assert refused["confirmation_required"] is True and len(_Shop.posts) == 1

    result = _run(base_url, name, "comment=Again", "--submit")
    assert result["outcome"] == "success", result
    assert _Shop.posts[-1]["fields"] == {"form_key": _Shop.keys[-1], "comment": "Again"}
    assert _Shop.posts[-1]["requested_with"] == "XMLHttpRequest"

    # A 2xx whose JSON carries an error flag is not success, and is sent once.
    result = _run(base_url, name, "comment=", "--submit")
    assert result["outcome"] == "failed" and result["submitted"] is True, result
    assert "Please enter a comment." in result["error"] and result["requires_review"] is True
    assert len(_Shop.posts) == 3


def test_form_posted_by_fetch_that_answers_a_fragment_is_still_offered(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    # What the report came from: an HTML fragment is no API call, so nothing was said.
    _Shop.mode = "fragment"
    code, out = _session(
        f"{base_url}/orders/230/comment", data_dir, "fill 1 Hello", "2", "y", "done", "y"
    )
    assert code == 0, out
    after = out.split('Clicking button "Submit Comment" caused 0 API call(s)')[1]
    assert "Form POST /orders/230/comment/add (2 fields, sent by fetch/XHR)" in after
    result = _run(base_url, _action(base_url).name, "comment=Again", "--submit")
    assert result["outcome"] == "success", result
    assert _Shop.posts[-1]["fields"]["comment"] == "Again"


def test_form_post_sent_by_the_page_a_confirmed_click_opened_is_not_offered(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    # Issue #133: [2] Save navigates; the page it lands on loads its data with a
    # form-encoded XHR POST while the confirmed click is still being watched.
    code, out = _session(f"{base_url}/wizard", data_dir, "2", "y", "done", "y", "y")
    assert code == 0, out
    assert [p["path"] for p in _Shop.posts] == ["/wizard/save", "/wizard/id/7"]
    flat = " ".join(out.split())
    assert (
        "POST /wizard/id/7 was sent by fetch/XHR by the page the click opened, not by the"
        " click: it is not offered as a write action." in flat
    )
    assert flat.count("Register the captured form POST") == 1
    assert "it may only load data" not in flat  # the save navigated: no doubt about it
    targets = [
        a.endpoint.html_form_submit["captured"]["target"]
        for a in _get_registry().get_site(site_key(base_url)).actions
    ]
    assert targets == ["/wizard/save"]


def test_save_sent_after_the_script_changed_the_address_is_still_offered(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    # pushState, then the POST: the same document sent it, under another address.
    code, out = _session(
        f"{base_url}/orders/230/push-comment", data_dir, "fill 1 Hello", "2", "y", "done", "y"
    )
    assert code == 0, out
    assert "not by the click" not in " ".join(out.split())
    assert "Registered write action" in out
    captured = _action(base_url).endpoint.html_form_submit["captured"]
    assert captured["target"] == "/orders/{orders_id}/comment/add"


def test_json_body_posted_by_fetch_is_named_but_not_offered(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    code, out = _session(
        f"{base_url}/orders/230/json-comment", data_dir, "fill 1 Hello", "2", "y", "done", "n"
    )
    assert "POST /orders/230/comment/json was sent by fetch/XHR with a JSON body" in out
    assert "Register the captured form POST" not in out


def test_fetch_precheck_before_the_real_save_is_skipped_and_only_the_save_is_offered(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    # [1] Name  [2] Price  [3] Save: a fetch POST to /validate, then the form to /save.
    code, out = _session(
        f"{base_url}/catalog/5/edit", data_dir, "fill 1 Cap", "3", "y", "done", "y"
    )
    assert code == 0, out
    assert [p["path"] for p in _Shop.posts] == ["/catalog/5/validate", "/catalog/5/save"]
    flat = " ".join(out.split())
    # Counted when the response arrives: the page navigates at once, so whether the
    # body read finishes within the step's wait is a matter of timing.
    assert 'Clicking button "Save" caused 1 API call(s) and 1 form POST:' in flat
    assert (
        "Form POST /catalog/5/validate (2 fields, sent by fetch/XHR) was seen and skipped:"
        " a pre-check of the form POST to /catalog/5/save" in flat
    )
    assert flat.count("Register the captured form POST") == 1
    assert "Register the captured form POST /catalog/5/save" in flat
    actions = _get_registry().get_site(site_key(base_url)).actions
    # The pre-check answered JSON, so it stays what it was before: a captured API call.
    writes = [a.endpoint.html_form_submit for a in actions if a.endpoint.html_form_submit]
    assert [w["captured"]["target"] for w in writes] == ["/catalog/{catalog_id}/save"]
    plain = [a.name for a in actions if not a.endpoint.html_form_submit]
    assert plain == ["post_catalog_id_validate"]
    assert "Registered write action" in out and flat.count("Registered write action") == 1


def test_step_line_mentions_a_form_post_that_is_no_api_call(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    _, out = _session(
        f"{base_url}/orders/230/ship", data_dir, "fill 3 TRK-1", "4", "y", "done", "n"
    )
    assert "caused 0 API call(s) and 1 form POST:" in " ".join(out.split())


def test_only_an_earlier_fetch_post_of_the_same_fields_to_another_target_is_a_precheck() -> None:
    from site2cli.content.captured_forms import precheck_of

    def post(url: str, *names: str, xhr: bool = False) -> FormPost:
        return FormPost(page="http://h/p", url=url, pairs=[(n, "v") for n in names], xhr=xhr)

    check = post("http://h/validate", "name", "price", xhr=True)
    save = post("http://h/save", "name", "price", "form_key")
    assert precheck_of(check, [save]) is save
    assert precheck_of(check, []) is None  # an XHR form that stands alone is offered
    assert precheck_of(check, [post("http://h/other", "comment")]) is None  # another form
    assert precheck_of(check, [post("http://h/validate", "name", "price")]) is None  # same target
    assert precheck_of(save, [check]) is None  # a navigating POST is never a pre-check
    # The navigating POST is offered first, whatever order the two were sent in.
    lone = post("http://h/comment", "comment", xhr=True)
    assert group_posts([lone, save]) == [[save], [lone]]


def test_group_holding_a_navigating_post_is_offered_before_an_all_xhr_group() -> None:
    def post(url: str, name: str, xhr: bool) -> FormPost:
        return FormPost(page="http://h/p", url=url, pairs=[(name, "v")], xhr=xhr)

    comment = post("http://h/comment", "comment", True)
    by_xhr, by_form = post("http://h/save", "name", True), post("http://h/save", "name", False)
    # The two /save posts are one group whose first post was sent by XHR.
    assert group_posts([comment, by_xhr, by_form]) == [[by_xhr, by_form], [comment]]


def test_step_line_counts_a_response_that_arrived_even_if_its_body_is_still_unread() -> None:
    # What CI showed once (#130): the page navigated right after a fetch answered, the
    # body read did not finish within the step's wait, and the line said "0 API call(s)".
    from types import SimpleNamespace

    from rich.console import Console

    from site2cli.discovery.interactive import InteractiveSession

    class Page:
        url = "http://h/saved"

        async def wait_for_load_state(self, *args: object, **kwargs: object) -> None: ...

        async def wait_for_timeout(self, ms: int) -> None: ...

    exchange = SimpleNamespace(request=SimpleNamespace(method="POST", url="http://h/validate"))
    capture = SimpleNamespace(stats=SimpleNamespace(seen=1, kept=1), exchanges=[])
    out = io.StringIO()
    console = Console(file=out, width=200)
    session = InteractiveSession(capture, "http://h/p", lambda _: None, console)
    asyncio.run(session._report(Page(), "Clicking Save"))
    assert "Clicking Save caused 1 API call(s):" in out.getvalue()
    assert "1 response(s) not read yet: named with a later step" in out.getvalue()

    capture.exchanges.append(exchange)  # the read finishes during the next step
    asyncio.run(session._report(Page(), "Fill on Name"))
    later = out.getvalue().split("Fill on Name")[1]
    assert later.startswith(" caused 0 API call(s):") and "POST /validate" in later
    assert "(1 of these answered an earlier step)" in later


@pytest.mark.parametrize(
    ("body", "verdict"),
    [
        ('{"error": false, "id": 3}', ""),
        ('{"ok": true, "message": "Saved"}', ""),
        ('{"error": true, "message": "Bad key"}', "Bad key"),
        ('{"error": "Not allowed"}', "Not allowed"),
        ('{"errors": ["Too long"]}', '["Too long"]'),
        ('{"errors": []}', ""),
        ('{"success": false}', "an error flag is set"),
        ("<ul><li>Hello</li></ul>", None),
        ("[1, 2]", None),
    ],
)
def test_json_answer_is_an_error_only_with_an_explicit_flag(body: str, verdict: object) -> None:
    from site2cli.content.captured_forms import json_error

    assert json_error(body) == verdict


# --- review findings on the template itself ---------------------------------


def _form(pairs: list[tuple[str, str]], page: str = "http://h/p"):
    from site2cli.content.captured_forms import FormPost

    return FormPost(page=page, url=f"{page}/save", pairs=pairs)


def _hidden(*pairs: tuple[str, str]) -> str:
    return "".join(f'<input type="hidden" name="{n}" value="{v}">' for n, v in pairs)


def test_write_actions_are_not_exported_to_the_spec_or_generated_clients(base_url: str) -> None:
    from site2cli.discovery.client_generator import generate_client_code
    from site2cli.discovery.js_client_generator import generate_js_client
    from site2cli.discovery.spec_generator import generate_openapi_spec
    from site2cli.models import DiscoveredAPI, EndpointInfo

    action, _ = _register(base_url, _post(base_url, 230))
    api = DiscoveredAPI(
        site_url=site_key(base_url),
        base_url=base_url,
        endpoints=[EndpointInfo(method="GET", path_pattern="/api/items"), action.endpoint],
    )
    spec = generate_openapi_spec(api)
    # A plain POST to the path would skip the page read and the --submit gate.
    assert list(spec["paths"]) == ["/api/items"]
    assert spec["x-form-submit-actions"] == [
        {"operationId": action.name, "path": "/orders/{orders_id}/ship/save"}
    ]
    assert "ship" not in generate_client_code(spec) and "ship" not in generate_js_client(spec)


def test_hidden_name_the_page_holds_with_two_values_is_refused() -> None:
    from site2cli.content.captured_forms import build, hidden_inputs, replay_pairs

    twice = _hidden(("state_key", "a"), ("state_key", "b"))
    _, _, error = build([_form([("state_key", "a"), ("t", "x")])], hidden_inputs(twice))
    assert "state_key" in error and "different values" in error  # not kept as a literal
    captured, _, error = build(
        [_form([("state_key", "a")])], hidden_inputs(_hidden(("state_key", "a")))
    )
    assert not error
    pairs, _, problem, _, _ = replay_pairs(captured, twice, {})
    assert pairs == [] and "state_key" in problem  # nor guessed at run time


def test_repeated_name_keeps_the_source_of_each_occurrence() -> None:
    from site2cli.content.captured_forms import build, hidden_inputs, replay_pairs

    # A hidden default and a ticked checkbox share a name.
    page = _hidden(("enabled", "0"))
    captured, parameters, error = build(
        [_form([("enabled", "0"), ("enabled", "1")])], hidden_inputs(page)
    )
    assert not error and parameters == []
    assert captured["fields"] == [
        {"name": "enabled", "from": "page"}, {"name": "enabled", "value": "1"},
    ]
    assert replay_pairs(captured, page, {})[0] == [("enabled", "0"), ("enabled", "1")]
    # A repeated per-session field cannot be told apart by value: refused.
    _, _, error = build(
        [_form([("form_key", "k"), ("form_key", "k")])], hidden_inputs(_hidden(("form_key", "z")))
    )
    assert "form_key" in error and "more than once" in error


def test_page_sourced_field_is_never_an_argument_and_is_always_reread() -> None:
    from site2cli.content.captured_forms import build, hidden_inputs, replay_pairs

    captured, parameters, error = build(
        [_form([("__VIEWSTATE", "old"), ("t", "x")])],
        hidden_inputs(_hidden(("__VIEWSTATE", "v1"))),
    )
    assert not error and [p.name for p in parameters] == ["t"]
    pairs, reread, _, _, _ = replay_pairs(
        captured, _hidden(("__VIEWSTATE", "fresh")), {"__VIEWSTATE": "stale", "t": "y"}
    )
    assert pairs == [("__VIEWSTATE", "fresh"), ("t", "y")]
    assert reread == {"__VIEWSTATE"}  # the names a HAR redacts


def test_repeated_field_that_varies_between_captures_is_refused() -> None:
    from site2cli.content.captured_forms import build

    first = _form([("tag", "red"), ("tag", "blue")])
    _, _, error = build([first, _form([("tag", "green"), ("tag", "blue")])], {})
    assert "tag" in error and "more than once" in error  # never replayed empty
    captured, parameters, error = build([first, _form([("tag", "red"), ("tag", "blue")])], {})
    assert not error and parameters == []
    assert [f["value"] for f in captured["fields"]] == ["red", "blue"]  # fixed: kept in order


def test_capture_on_another_scheme_than_the_registered_site_is_refused(base_url: str) -> None:
    # The site is registered as http: a relative path would be replayed there,
    # sending the site's stored credentials in cleartext.
    post = _post(base_url.replace("http://", "https://"), 230)
    action, why = _register(base_url, post)
    assert action is None and "https://" in why and "not registered" in why.lower()
    assert _Shop.keys == []  # the page was not even fetched
    assert _get_registry().get_site(site_key(base_url)) is None


def test_registration_prompt_masks_a_secret_in_the_post_path(base_url: str) -> None:
    from rich.console import Console

    from site2cli.content.captured_forms import FormPost
    from site2cli.discovery.interactive import InteractiveSession, offer_form_actions

    stored = "tok-stored-77"
    out = io.StringIO()
    asked: list[str] = []

    def read(prompt: str) -> str | None:
        asked.append(prompt)
        return "y"

    session = InteractiveSession(None, base_url, read, Console(file=out, width=500))
    session.typed_secrets.add(SECRET)
    session.trace.secrets.add(stored)
    session.form_posts = [
        FormPost(f"{base_url}/reviews/1", f"{base_url}/reviews/{value}/save", [("t", "x")])
        for value in (SECRET, stored)
    ]
    domain = site_key(base_url)
    assert asyncio.run(offer_form_actions(session, _get_registry(), domain, base_url)) == []
    shown = "".join(asked) + out.getvalue()
    assert len(asked) == 2 and "/reviews/********/save" in asked[0]
    assert SECRET not in shown and stored not in shown


def test_empty_form_page_is_unexpected_response_and_sends_nothing(base_url: str) -> None:
    action, _ = _register(base_url, _post(base_url, 230))
    _Shop.mode = "empty"
    result = _run(base_url, action.name, "--submit")
    assert result["outcome"] == "unexpected_response" and result["submitted"] is False, result
    assert _Shop.posts == []
    refused, why = _register(base_url, _post(base_url, 231))
    assert refused is None and "Not registered" in why


# --- found on the real admin after the second commit ------------------------


def _saved_review(base_url: str, review: int, **kwargs: bool):
    from site2cli.content.captured_forms import FormPost

    return FormPost(
        page=f"{base_url}/reviews/{review}",
        url=f"{base_url}/reviews/{review}/save",
        pairs=[
            ("form_key", BROWSER_KEY), ("id", str(review)), *_Shop.reviews[review].items()
        ],
        **kwargs,
    )


def test_another_record_keeps_its_own_content_when_only_its_id_is_given(base_url: str) -> None:
    action, note = _register(base_url, _saved_review(base_url, 1))
    # status_id is "1" like the review's id: a coincidence, and the note does not
    # claim otherwise.
    assert "status_id" not in note and "hold the URL" not in note
    assert "reviews_id=1" in note

    result = _run(base_url, action.name, "reviews_id=2", "status_id=2", "--submit")
    assert result["outcome"] == "success", result
    assert _Shop.posts[-1]["path"] == "/reviews/2/save"
    # Review 1's nickname, title and detail were captured; none of them was sent.
    assert _Shop.reviews[2] == {
        "nickname": "Bob", "title": "Poor", "detail": "Broke", "status_id": "2",
    }
    assert _Shop.reviews[1]["nickname"] == "Ann"
    # On the captured record itself the captured values are still the defaults.
    assert _run(base_url, action.name, "title=Good", "--submit")["outcome"] == "success"
    assert _Shop.reviews[1] == {
        "nickname": "Ann", "title": "Good", "detail": "Loved it", "status_id": "1",
    }


def test_another_record_whose_page_lacks_a_field_is_refused_by_name(base_url: str) -> None:
    # The ship form is built by script: order 232's page does not say what its
    # fields hold, and order 230's captured values are not order 232's.
    action, _ = _register(base_url, _post(base_url, 230))
    sent = len(_Shop.posts)
    result = _run(base_url, action.name, "orders_id=232", "tracking=T", "--submit")
    assert result["invalid_arguments"] and result["submitted"] is False, result
    assert "carrier" in result["error"] and "order_id" in result["error"]
    assert "tracking" not in result["error"].split("field(s)")[1]  # it was given
    assert len(_Shop.posts) == sent


def test_har_lists_the_fields_of_a_multipart_submit(base_url: str, data_dir: Path) -> None:
    action, _ = _register(base_url, _saved_review(base_url, 1, multipart=True))
    har = data_dir / "run.har"
    result = _run(base_url, action.name, "title=Good", "--submit", "--har", str(har))
    assert result["outcome"] == "success", result
    assert _Shop.posts[-1]["multipart"] and _Shop.reviews[1]["title"] == "Good"
    entries = json.loads(har.read_text())["log"]["entries"]
    sent = next(e["request"] for e in entries if e["request"]["method"] == "POST")
    assert sent["postData"]["mimeType"].startswith("multipart/form-data")
    params = {p["name"]: p["value"] for p in sent["postData"]["params"]}
    assert params == {
        "form_key": "[redacted]", "id": "[redacted]", "nickname": "Ann", "title": "Good",
        "detail": "Loved it", "status_id": "1",
    }
    # `text` is the body as sent, boundary and all, with the same values redacted.
    boundary = sent["postData"]["mimeType"].split("boundary=")[1]
    text = sent["postData"]["text"]
    assert text.startswith(f"--{boundary}\r\n") and text.endswith(f"--{boundary}--\r\n")
    assert 'name="detail"\r\n\r\nLoved it\r\n' in text
    assert 'name="form_key"\r\n\r\n[redacted]\r\n' in text
    assert _Shop.keys[-1] not in har.read_text() and BROWSER_KEY not in har.read_text()


# --- hidden fields are read from the form that was submitted ----------------


def _static(action: str, *pairs: tuple[str, str]) -> str:
    return f'<form method="post" action="{action}">{_hidden(*pairs)}</form>'


def test_hidden_name_shared_with_another_form_is_read_from_the_submitted_one() -> None:
    from site2cli.content.captured_forms import build, hidden_inputs, replay_pairs

    post = _form([("state_key", "a"), ("t", "x")])  # posts to http://h/p/save

    def page(mine: str, other: str) -> str:
        return _static("/p/save", ("state_key", mine)) + _static("/search", ("state_key", other))

    captured, parameters, error = build([post], hidden_inputs(page("a", "b"), post.url, post.page))
    assert not error, error
    assert captured["fields"][0] == {"name": "state_key", "from": "page"}
    assert [p.name for p in parameters] == ["t"]
    pairs, _, problem, _, _ = replay_pairs(
        captured, page("a2", "b2"), {}, target=post.url, page=post.page
    )
    assert not problem and pairs == [("state_key", "a2"), ("t", "x")]


def test_hidden_name_repeated_in_the_submitted_form_is_reread_in_order() -> None:
    from site2cli.content.captured_forms import build, hidden_inputs, replay_pairs

    post = _form([("stores[]", "1"), ("stores[]", "2"), ("t", "x")])
    html = _static("/p/save", ("stores[]", "1"), ("stores[]", "2"))
    captured, parameters, error = build([post], hidden_inputs(html, post.url, post.page))
    assert not error, error
    assert captured["fields"][:2] == [{"name": "stores[]", "from": "page"}] * 2
    assert [p.name for p in parameters] == ["t"]
    fresh = _static("/p/save", ("stores[]", "3"), ("stores[]", "4"))
    pairs, _, problem, _, _ = replay_pairs(captured, fresh, {}, target=post.url, page=post.page)
    assert not problem and pairs == [("stores[]", "3"), ("stores[]", "4"), ("t", "x")]
    # One more of them than was captured: which is which is no longer known.
    more = _static("/p/save", ("stores[]", "3"), ("stores[]", "4"), ("stores[]", "5"))
    pairs, _, problem, _, _ = replay_pairs(captured, more, {}, target=post.url, page=post.page)
    assert "stores[]" in problem


def test_hidden_name_is_refused_when_the_submitted_form_cannot_be_identified() -> None:
    from site2cli.content.captured_forms import build, hidden_inputs

    post = _form([("state_key", "a"), ("t", "x")])
    for html in (
        # No form posts to the target (the form is built by script).
        _static("/search", ("state_key", "a")) + _static("/other", ("state_key", "b")),
        # Two forms post to it.
        _static("/p/save", ("state_key", "a")) + _static("/p/save", ("state_key", "b")),
    ):
        _, _, error = build([post], hidden_inputs(html, post.url, post.page))
        assert "state_key" in error and "different values" in error
    # Three in the form, two in the capture: the counts do not line up.
    three = _static("/p/save", ("stores[]", "1"), ("stores[]", "2"), ("stores[]", "3"))
    post = _form([("stores[]", "1"), ("stores[]", "2")])
    _, _, error = build([post], hidden_inputs(three, post.url, post.page))
    assert "stores[]" in error


def test_review_form_with_a_repeated_hidden_field_registers_and_runs(base_url: str) -> None:
    _Shop.stores = True  # the review page now holds stores[] twice, and a second form with it
    post = _saved_review(base_url, 1)
    post.pairs[2:2] = [("stores[]", "1"), ("stores[]", "2")]
    action, note = _register(base_url, post)
    assert action is not None, note
    result = _run(base_url, action.name, "title=Good", "--submit")
    assert result["outcome"] == "success", result
    assert _Shop.posts[-1]["pairs"][2:4] == [("stores[]", "1"), ("stores[]", "2")]
    assert _Shop.reviews[1]["title"] == "Good"


# --- issue #126: wrong data written on a real admin --------------------------


def _cms(base_url: str):
    from site2cli.content.captured_forms import FormPost

    return FormPost(
        page=f"{base_url}/cms/edit/page_id/3",
        url=f"{base_url}/cms/save",
        pairs=[("page_id", "3"), ("title", "Page 3"), ("content", "Content 3")],
    )


def test_overridden_body_id_never_carries_the_captured_records_content(base_url: str) -> None:
    # The record id is a body field (page_id) and the id in the page's URL.
    action, _ = _register(base_url, _cms(base_url))
    refused = _run(base_url, action.name, "page_id=5", "title=New", "--submit")
    # The form is built by script: page 5's content is not known, so nothing goes.
    assert refused["invalid_arguments"] and refused["submitted"] is False, refused
    assert "content" in refused["error"] and _Shop.posts == []
    assert _Shop.requests == [("GET", "/cms/edit/page_id/5")]  # page 5's page was read

    _Shop.mode = "cms_html"
    for args in (("page_id=5",), ("page_id_2=5",)):  # the body field or the path id
        _Shop.pages[5]["title"] = "Page 5"
        result = _run(base_url, action.name, *args, "title=New", "--submit")
        assert result["outcome"] == "success", result
        assert _Shop.posts[-1]["fields"] == {
            "page_id": "5", "title": "New", "content": "Content 5",
        }
    assert _Shop.pages[3] == {"title": "Page 3", "content": "Content 3"}
    sent = len(_Shop.posts)
    clash = _run(base_url, action.name, "page_id=5", "page_id_2=3", "--submit")
    assert clash["invalid_arguments"] and len(_Shop.posts) == sent, clash


def _product(base_url: str, price: str = "", page: str = "edit?id=7"):
    from site2cli.content.captured_forms import FormPost

    # An edit form: its URL names the record (issue #133 tells it from a new one).
    return FormPost(
        page=f"{base_url}/product/{page}",
        url=f"{base_url}/product/save",
        pairs=[("product[name]", "Tee"), ("product[price]", price), ("product[sku]", "T-1")],
    )


@pytest.mark.parametrize("mode", ["ok", "disabled"])
def test_empty_captured_value_is_not_sent_for_a_field_the_page_does_not_offer(
    base_url: str, mode: str
) -> None:
    # The browser posted product[price]='' for a field the page manages by
    # script (absent from the form) or shows disabled.
    action, _ = _register(base_url, _product(base_url))
    _Shop.mode = mode
    result = _run(base_url, action.name, "product[name]=Polo", "--submit")
    assert result["outcome"] == "success", result
    # Left out and said so; a non-empty captured value the page lacks still goes.
    assert _Shop.posts[-1]["fields"] == {"product[name]": "Polo", "product[sku]": "T-1"}
    assert result["omitted_fields"] == ["product[price]"]
    given = _run(base_url, action.name, "product[price]=", "--submit")  # asked for: sent
    assert _Shop.posts[-1]["fields"]["product[price]"] == "" and "omitted_fields" not in given


def test_empty_value_the_fresh_form_holds_enabled_is_still_sent(base_url: str) -> None:
    # The other direction: the server requires the field, the form has it empty.
    action, _ = _register(base_url, _product(base_url))
    _Shop.mode = "enabled"
    result = _run(base_url, action.name, "--submit")
    assert result["outcome"] == "success" and "omitted_fields" not in result, result
    assert _Shop.posts[-1]["fields"]["product[price]"] == ""


def test_create_form_sends_its_captured_empty_fields(base_url: str) -> None:
    # Issue #133: a "new record" form built by script. Its URLs name no record,
    # so there is no value to protect, and the server requires the field.
    action, _ = _register(base_url, _product(base_url, page="new"))
    _Shop.mode = "strict"
    result = _run(base_url, action.name, "product[name]=Polo", "--submit")
    assert result["outcome"] == "success" and "omitted_fields" not in result, result
    assert _Shop.posts[-1]["fields"] == {
        "product[name]": "Polo", "product[price]": "", "product[sku]": "T-1",
    }


# "edit": the record is known to the session only; no id in the URL makes it no create form.
@pytest.mark.parametrize("page", ["edit?id=7", "edit/7", "edit", "renew"])
def test_server_error_after_omitted_fields_says_they_may_be_required(
    base_url: str, page: str
) -> None:
    # The edit form still leaves the empty field out; when the server then
    # answers 500, the result names what was left out and how to pass it.
    action, _ = _register(base_url, _product(base_url, page=page))
    _Shop.mode = "strict"
    result = _run(base_url, action.name, "--submit")
    assert result["outcome"] != "success" and result["submitted"] is True, result
    assert result["omitted_fields"] == ["product[price]"]
    assert "product[price] were captured empty and left out" in result["error"]
    assert "pass product[price]= (or product[price]=value)" in result["error"]
    assert "new, create or add" in result["error"]  # how a create form is recognised
    assert "product[price]" not in _Shop.posts[-1]["fields"]
    # Without omitted fields a 500 is said as before.
    plain = _run(base_url, action.name, "product[price]=", "--submit")
    assert plain["outcome"] == "success", plain


def test_hint_offers_an_argument_only_for_an_omitted_field_that_takes_one(base_url: str) -> None:
    # tag is posted twice, so it is no argument: "pass tag=" would be refused.
    post = _product(base_url)
    post.pairs += [("tag", ""), ("tag", "")]
    action, _ = _register(base_url, post)
    _Shop.mode = "strict"
    result = _run(base_url, action.name, "--submit")
    assert result["omitted_fields"] == ["product[price]", "tag"], result
    error = result["error"]
    assert "pass product[price]= (or product[price]=value)" in error and "tag=" not in error
    assert "tag is posted more than once and cannot be given" in error
    sent = len(_Shop.posts)
    assert "Unknown argument" in _run(base_url, action.name, "tag=", "--submit")["error"]
    assert len(_Shop.posts) == sent


def _loose(html: str, name: str = "history[status]"):
    """A fetch/XHR capture of one field, run on another record whose page is ``html``."""
    from site2cli.content.captured_forms import replay_pairs

    captured = {
        "page": "/o/{o_id}/view", "target": "/o/{o_id}/add", "params": ["o_id"],
        "defaults": {"o_id": "1"}, "xhr": True, "fields": [{"name": name, "value": "1"}],
    }
    pairs, _, _, missing, _ = replay_pairs(
        captured, html, {"o_id": "2"}, moved=True, target="http://h/o/2/add",
        page="http://h/o/2/view",
    )
    return pairs, missing


def test_loose_name_held_with_different_values_is_refused_not_swapped_for_a_sibling() -> None:
    def box(n: int, v: int) -> str:
        return f'<input name="items[{n}]" value="{v}">'

    # Only the record's own number: the family is swapped, as inside a form.
    assert _loose(box(1565, 3), "items[1561]") == ([("items[1565]", "3")], "")
    # The captured name is there twice with different values: not absent, unclear.
    pairs, missing = _loose(box(1561, 1) + box(1561, 2) + box(1565, 3), "items[1561]")
    assert pairs == [] and "items[1561]" in missing
    # An unclear sibling is no value to send either.
    pairs, missing = _loose(box(1565, 1) + box(1565, 2), "items[1561]")
    assert pairs == [] and "items[1565]" in missing


def test_control_owned_by_another_form_through_its_form_attribute_is_not_loose() -> None:
    owned = '<form id="filter" action="/o"></form><input form="filter" name="%s" value="closed">'
    pairs, missing = _loose(owned % "history[status]")
    assert pairs == [] and "history[status]" in missing
    assert _loose('<input name="history[status]" value="open">')[0] == [("history[status]", "open")]


# --- issue #133: a block of controls outside any form, posted by script -------


def _history(base_url: str, order: int, xhr: bool = True):
    return FormPost(
        page=f"{base_url}/orders/{order}/history",
        url=f"{base_url}/orders/{order}/history/add",
        pairs=[
            ("form_key", BROWSER_KEY),
            ("history[status]", f"status-{order}"),
            ("history[comment]", "Hello"),
        ],
        xhr=xhr,
        requested_with=xhr,
    )


def test_another_record_takes_fields_that_are_outside_any_form(base_url: str) -> None:
    action, _ = _register(base_url, _history(base_url, 230))
    result = _run(base_url, action.name, "orders_id=232", "history[comment]=Hi", "--submit")
    assert result["outcome"] == "success", result
    # Order 232's own status, from its comment block: not the captured order's,
    # and not the filter form's "closed".
    assert _Shop.posts[-1]["fields"] == {
        "form_key": _Shop.keys[-1], "history[status]": "status-232", "history[comment]": "Hi",
    }
    # On the captured order the captured values are still the defaults.
    assert _run(base_url, action.name, "--submit")["outcome"] == "success"
    assert _Shop.posts[-1]["fields"]["history[comment]"] == "Hello"

    # Two blocks holding the name with different values: which is meant is not known.
    _Shop.mode, sent = "twice", len(_Shop.posts)
    refused = _run(base_url, action.name, "orders_id=232", "history[comment]=Hi", "--submit")
    assert refused["invalid_arguments"] and "history[status]" in refused["error"], refused
    assert len(_Shop.posts) == sent


def test_fields_outside_a_form_are_not_read_for_a_form_that_navigated(base_url: str) -> None:
    # Not sent by script: the form was built by script, and the page's loose
    # controls are not known to be it.
    action, _ = _register(base_url, _history(base_url, 230, xhr=False))
    refused = _run(base_url, action.name, "orders_id=232", "history[comment]=Hi", "--submit")
    assert refused["invalid_arguments"] and "history[status]" in refused["error"], refused
    assert _Shop.posts == []


def test_unpassed_field_takes_the_fresh_pages_value_not_the_captured_one(base_url: str) -> None:
    action, _ = _register(base_url, _cms(base_url))
    _Shop.mode = "cms_html"
    _Shop.pages[3]["content"] = "Edited since the capture"
    assert _run(base_url, action.name, "title=T", "--submit")["outcome"] == "success"
    assert _Shop.pages[3] == {"title": "T", "content": "Edited since the capture"}


# --- review of the #126 fix ---------------------------------------------------


def _visible(action: str, *pairs: tuple[str, str]) -> str:
    inputs = "".join(f'<input name="{n}" value="{v}">' for n, v in pairs)
    return f'<form method="post" action="{action}">{inputs}</form>'


def test_current_values_come_from_the_submitted_form_never_from_another() -> None:
    from site2cli.content.captured_forms import build, replay_pairs

    post = _form([("title", "T"), ("content", "C")])  # posts to http://h/p/save
    captured, _, error = build([post], {})
    assert not error, error
    search = _visible("/search", ("title", "searched"), ("content", "for"))
    save = _visible("/p/save", ("title", "Now"), ("content", "Fresh"))
    where = {"target": post.url, "page": post.page}
    # An equal score: the first form on the page is not the submitted one.
    assert replay_pairs(captured, search + save, {}, **where)[0] == [
        ("title", "Now"), ("content", "Fresh"),
    ]
    # The captured form is built by script: the search form does not stand in.
    assert replay_pairs(captured, search, {}, **where)[0] == [("title", "T"), ("content", "C")]
    moved = replay_pairs(captured, search, {}, moved=True, **where)
    assert moved[0] == [] and "title, content" in moved[3]


def test_repeated_name_takes_the_fresh_values_as_a_group() -> None:
    from site2cli.content.captured_forms import build, replay_pairs

    post = _form([("tags[]", "A"), ("tags[]", "B"), ("t", "x")])
    captured, _, error = build([post], {})
    assert not error, error
    where = {"target": post.url, "page": post.page}

    def page(*chosen: str) -> str:
        options = "".join(f"<option selected>{v}</option>" for v in chosen)
        return f'<form method="post" action="/p/save"><select name="tags[]" multiple>{options}</select></form>'  # noqa: E501

    # Captured A,B; the record now holds C alone, or C,D,E: never a mix.
    assert replay_pairs(captured, page("C"), {}, **where)[0] == [("tags[]", "C"), ("t", "x")]
    assert replay_pairs(captured, page("C", "D", "E"), {}, **where)[0] == [
        ("tags[]", "C"), ("tags[]", "D"), ("tags[]", "E"), ("t", "x"),
    ]
    # A hidden default re-read from the page is not sent again by its checkbox.
    post = _form([("on", "0"), ("on", "1")])
    html = (
        '<form method="post" action="/p/save"><input type="hidden" name="on" value="0">'
        '<input type="checkbox" name="on" value="1" checked></form>'
    )
    from site2cli.content.captured_forms import hidden_inputs

    captured, _, error = build([post], hidden_inputs(html, post.url, post.page))
    assert not error, error
    assert replay_pairs(captured, html, {}, **where)[0] == [("on", "0"), ("on", "1")]


# --- several records in one session; fields as arguments; cleared fields (#127) ---


def _admin(base_url: str, product: int) -> FormPost:
    return FormPost(
        page=f"{base_url}/admin/catalog/product/edit/id/{product}/",
        url=base_url + _admin_save(product),
        pairs=_admin_fields(product),
        multipart=True,
    )


def _offer(base_url: str, *posts: FormPost):
    """Register every group, in order, as answering `y` to each offer at `done` does."""
    groups = group_posts(list(posts))
    return groups, [_register(base_url, *group) for group in groups][-1]


def test_three_records_with_different_field_sets_merge_into_one_action(base_url: str) -> None:
    # Each product posts its own set of fields, so no two captures have the same
    # names: each was a step of its own and replaced the one before.
    groups, (action, note) = _offer(base_url, *(_admin(base_url, n) for n in (237, 721, 1573)))
    assert [len(group) for group in groups] == [3] and action is not None, note
    captured = action.endpoint.html_form_submit["captured"]
    target = "/admin/catalog/product/save/id/{id}/type/simple/store/0/set/{set_id}/back/edit"
    assert action.endpoint.path_pattern == target and captured["captures"] == 3
    assert captured["page"] == "/admin/catalog/product/edit/id/{id}/"
    assert "defaults" not in captured
    assert len(_get_registry().get_site(site_key(base_url)).actions) == 1
    assert captured["fields"] == [
        {"name": "product[name]"},  # differed: no record's name is kept
        {"name": SPECIAL, "value": ""},
        {"name": QTY, "optional": True},  # only one record posted it
    ]
    required = {p.name for p in action.endpoint.parameters if p.required}
    assert required == {"id", "set_id", "product[name]"}
    assert "captured for 3 records: id, set_id differed" in note
    assert "required arguments too, and no value is kept for them: product[name]" in note
    assert f"page form holds them: {QTY}" in note

    missing = _run(base_url, action.name, "id=721", "set_id=4", "--submit")
    assert missing["invalid_arguments"] and "product[name]" in missing["error"], missing
    result = _run(base_url, action.name, "id=721", "set_id=4", "product[name]=Polo", "--submit")
    assert result["outcome"] == "success", result
    assert _Shop.posts[-1] == {
        "path": "/admin/catalog/product/save/id/721/type/simple/store/0/set/4/back/edit",
        "multipart": True,
        "fields": {"product[name]": "Polo"},
    }
    assert result["omitted_fields"] == [SPECIAL, QTY]


def test_field_any_capture_posted_is_an_optional_argument(base_url: str) -> None:
    # Product 237 posted the quantity, the later products did not: the action
    # kept only the last capture, and the field was an unknown argument.
    _, (action, note) = _offer(base_url, *(_admin(base_url, n) for n in (237, 721, 1573)))
    assert action is not None, note
    optional = {p.name for p in action.endpoint.parameters if not p.required}
    assert optional == {QTY, SPECIAL}
    result = _run(
        base_url, action.name, "id=237", "set_id=9", "product[name]=Tee", f"{QTY}=5",
        f"{SPECIAL}=3", "--submit",
    )
    assert result["outcome"] == "success" and "omitted_fields" not in result, result
    # A field left out because its captured value was empty is sent when passed.
    assert _Shop.posts[-1]["fields"] == {"product[name]": "Tee", SPECIAL: "3", QTY: "5"}


def test_page_held_field_stays_no_argument_when_field_sets_differ() -> None:
    from site2cli.content.captured_forms import build

    a = _form([("form_key", "k1"), ("name", "A"), ("qty", "1")], page="http://h/p/1")
    b = _form([("form_key", "k2"), ("name", "B")], page="http://h/p/2")
    captured, parameters, error = build([a, b, b], {"form_key": ["k3"]})
    assert not error, error
    assert captured["fields"][0] == {"name": "form_key", "from": "page"}
    assert [(p.name, p.required) for p in parameters] == [
        ("p_id", True), ("name", True), ("qty", False),
    ]


def test_three_script_built_multipart_saves_in_one_session_are_one_action(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    # 237: [1] name [2] special price [3] quantity [4] Save; the others have no quantity.
    edit = "/admin/catalog/product/edit/id"
    code, out = _session(
        f"{base_url}{edit}/237/", data_dir,
        "4", "y", f"go {edit}/721/", "3", "y", f"go {edit}/1573/", "3", "y", "done", "y",
    )
    assert code == 0, out
    flat = " ".join(out.split())
    assert len(_Shop.posts) == 3 and out.count("Register the captured form POST") == 1, out
    assert "captured for 3 records" in flat and "product[name]" in flat
    action = _action(base_url)
    assert action.endpoint.html_form_submit["captured"]["captures"] == 3
    result = _run(
        base_url, action.name, "id=1573", "set_id=9", "product[name]=Cap", f"{QTY}=5", "--submit"
    )
    assert result["outcome"] == "success", result
    assert _Shop.posts[-1]["path"] == _admin_save(1573) and _Shop.posts[-1]["multipart"]
    assert _Shop.posts[-1]["fields"] == {"product[name]": "Cap", QTY: "5"}


def test_empty_value_posted_for_a_field_that_held_one_is_noted_at_registration(
    base_url: str,
) -> None:
    said = "posted an empty value for product[price]"
    # An earlier capture of the same record in the session posted a price.
    action, note = _register(base_url, _product(base_url, "70.00"), _product(base_url))
    assert action is not None and said in note and "may have cleared" in note, note
    assert "70.00" not in note

    # The page's own form holds a price (static HTML).
    _Shop.mode = "priced"
    action, note = _register(base_url, _product(base_url))
    assert action is not None and said in note, note

    # Nothing known about the field before the step: no note, and no guess.
    _Shop.mode = "ok"
    action, note = _register(base_url, _product(base_url))
    assert action is not None and "empty value" not in note, note


# --- real-site findings on PR #131 ---------------------------------------------


def test_precheck_may_carry_a_few_fields_the_save_does_not() -> None:
    from site2cli.content.captured_forms import precheck_of

    def post(url: str, names: list[str], xhr: bool = False) -> FormPost:
        return FormPost(page="http://h/p", url=url, pairs=[(n, "v") for n in names], xhr=xhr)

    shared = [f"product[f{i}]" for i in range(40)]
    save = post("http://h/save", ["form_key", *shared])
    assert precheck_of(post("http://h/validate", shared, xhr=True), [save]) is save  # a subset
    # A configurable product's check carries a few fields its save does not.
    near = post("http://h/validate", [*shared, "variations", "matrix"], xhr=True)
    assert precheck_of(near, [save]) is save
    # Another form of the same step, sharing some names with the save: still offered.
    other = post("http://h/comment", [*shared[:20], *(f"note[{i}]" for i in range(20))], xhr=True)
    assert precheck_of(other, [save]) is None
    assert [g[0].url for g in group_posts([other, save])] == ["http://h/save", "http://h/comment"]


def test_unknown_argument_on_a_captured_action_says_how_to_make_it_one(base_url: str) -> None:
    action, _ = _register(base_url, _product(base_url))
    result = _run(base_url, action.name, f"{QTY}=5", "--submit")
    assert result["invalid_arguments"] and result["dispatched"] is False, result
    assert f"Unknown argument(s): {QTY}" in result["error"]
    assert "captured step never posted" in result["error"]
    assert "with that field edited" in result["error"]
    assert _Shop.requests == []


def test_precheck_is_skipped_when_the_save_comes_after_the_steps_wait_has_ended(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    # The save is sent when Price is next typed into, after the check answered: the
    # click's step is over by then and saw only the check. No timer (issue #146):
    # with one, a slow runner had the page leave while a fill was being looked at,
    # so the fill's text was kept as a possible secret and the save was refused.
    _Shop.mode = "late_save"
    code, out = _session(
        f"{base_url}/catalog/5/edit", data_dir, "fill 1 Cap", "3", "y", "fill 2 9", "done", "y"
    )
    assert code == 0, out
    assert [p["path"] for p in _Shop.posts] == ["/catalog/5/validate", "/catalog/5/save"]
    flat = " ".join(out.split())
    assert (
        "Form POST /catalog/5/validate (2 fields, sent by fetch/XHR) was seen and skipped:"
        " a pre-check of the form POST to /catalog/5/save" in flat
    )
    assert "Form POST /catalog/5/save (3 fields)" in flat  # the late save is named
    assert flat.count("Register the captured form POST") == 1
    assert "Register the captured form POST /catalog/5/save" in flat
    writes = [
        a.endpoint.html_form_submit["captured"]["target"]
        for a in _get_registry().get_site(site_key(base_url)).actions
        if a.endpoint.html_form_submit
    ]
    assert writes == ["/catalog/{catalog_id}/save"]


def test_save_that_follows_a_slow_precheck_after_done_is_waited_for(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    # Issue #146: the check answers 1.5 s after the click, long after `done` was
    # typed. The click had sent a request (the check), so `done` used not to wait,
    # and the check itself was offered as the write. The save is sent only when the
    # check has answered, so its capture depends on that wait and on no timing.
    _Shop.mode, _Shop.validate_delay = "late_save", 1.5
    code, out = _session(
        f"{base_url}/catalog/5/edit", data_dir, "fill 1 Cap", "3", "y", "fill 2 9", "done", "y"
    )
    assert code == 0, out
    assert [p["path"] for p in _Shop.posts] == ["/catalog/5/validate", "/catalog/5/save"]
    flat = " ".join(out.split())
    assert "had shown only fetch/XHR form POSTs: waited for the page to become quiet" in flat
    assert flat.count("Register the captured form POST") == 1
    assert "Register the captured form POST /catalog/5/save" in flat
    writes = [
        a.endpoint.html_form_submit["captured"]["target"]
        for a in _get_registry().get_site(site_key(base_url)).actions
        if a.endpoint.html_form_submit
    ]
    assert writes == ["/catalog/{catalog_id}/save"]


def test_precheck_is_of_the_same_confirmed_step_and_page_only() -> None:
    from site2cli.content.captured_forms import prechecks

    def post(url: str, step: int, xhr: bool = False, page: str = "http://h/p") -> FormPost:
        return FormPost(page=page, url=url, pairs=[("name", "v")], xhr=xhr, step=step)

    check, save = post("http://h/validate", 1, xhr=True), post("http://h/save", 1)
    assert prechecks([check, save]) == {0: save}
    # Two deliberate steps are never collapsed, nor are posts from two pages.
    assert prechecks([check, post("http://h/save", 2)]) == {}
    assert prechecks([check, post("http://h/save", 1, page="http://h/q")]) == {}


# --- review of PR #131 ----------------------------------------------------------


def test_parameter_name_is_not_one_a_later_capture_posts_as_a_field() -> None:
    from site2cli.content.captured_forms import build

    a = _form([("name", "A")], page="http://h/p/1")
    b = _form([("name", "B"), ("p_id", "x")], page="http://h/p/2")  # only this one posts p_id
    captured, parameters, error = build([a, b], {})
    assert not error, error
    names = [p.name for p in parameters]
    assert len(names) == len(set(names)), names
    assert captured["page"] == "/p/{p_id_2}" and "p_id" in names


def test_repeated_name_not_posted_as_often_in_every_capture_is_refused() -> None:
    from site2cli.content.captured_forms import build

    one = _form([("tag", "A"), ("t", "x")], page="http://h/p/1")
    two = _form([("tag", "A"), ("tag", "B"), ("t", "x")], page="http://h/p/2")
    for posts in ([one, two], [two, one]):
        captured, _, error = build(posts, {})
        # It was registered with the second tag dropped and `tag` no argument.
        assert captured == {} and "tag is posted more than once" in error, (captured, error)
    # A field of its own that only some captures post stays an optional argument.
    extra = _form([("tag", "A"), ("t", "x"), ("note", "n")], page="http://h/p/2")
    captured, parameters, error = build([one, extra], {})
    assert not error and {"name": "note", "optional": True} in captured["fields"], error


def test_optional_field_takes_the_records_own_page_value_or_is_left_out() -> None:
    from site2cli.content.captured_forms import build, replay_pairs

    one = _form([("name", "A")], page="http://h/p/1")
    two = _form([("name", "B"), ("note", "captured on 2")], page="http://h/p/2")
    captured, _, error = build([one, two], {})
    assert not error, error
    where = {"target": "http://h/p/3/save", "page": "http://h/p/3"}
    args = {"p_id": "3", "name": "C"}
    # Record 3's own form holds the field: a browser would post it, so it is sent,
    # with that record's value. Never the value captured on record 2.
    held = _visible("/p/3/save", ("name", "now"), ("note", "of 3"))
    pairs, _, _, _, omitted = replay_pairs(captured, held, args, **where)
    assert pairs == [("name", "C"), ("note", "of 3")] and omitted == []
    # The page does not hold it (a form built by script): left out, and said.
    pairs, _, _, _, omitted = replay_pairs(captured, "<html></html>", args, **where)
    assert pairs == [("name", "C")] and omitted == ["note"]
    pairs = replay_pairs(captured, "<html></html>", {**args, "note": "mine"}, **where)[0]
    assert pairs == [("name", "C"), ("note", "mine")]


def test_unknown_argument_hint_tells_a_posted_field_from_one_never_posted(base_url: str) -> None:
    action, _ = _register(base_url, _post(base_url, 230), _post(base_url, 231, "TRK-9"))
    never = "captured step never posted"
    # The capture posted these: the page's key, and a field bound to the record id.
    for name in ("form_key", "order_id"):
        error = _run(
            base_url, action.name, "orders_id=232", "items_id=1569", "tracking=T", f"{name}=1",
            "--submit",
        )["error"]
        assert never not in error and f"{name} was posted by the captured step" in error, error
        assert "cannot be given" in error, error
    error = _run(
        base_url, action.name, "orders_id=232", "items_id=1569", "tracking=T", "nope=1",
        "form_key=1", "--submit",
    )["error"]
    assert "captured step never posted nope" in error and "form_key was posted" in error, error
    assert _Shop.requests == []


# --- record-specific numbers inside field names (issue #127) -----------------


def _shipment(base_url: str):
    from site2cli.content.captured_forms import FormPost

    action, _ = _register(
        base_url,
        FormPost(
            page=f"{base_url}/shipments/298/new",
            url=f"{base_url}/shipments/298/save",
            pairs=[
                ("form_key", BROWSER_KEY),
                ("shipment[items][1561]", "1"),
                ("shipment[items][1563]", "1"),
                ("shipment[comment_text]", ""),
                ("tracking[1][carrier_code]", "ups"),
                ("tracking[1][number]", "TRK-298"),
            ],
        ),
    )
    return action


TRACKING = ("tracking[1][carrier_code]=fedex", "tracking[1][number]=TRK-299")


def test_another_record_sends_its_own_numbered_fields_never_the_captured_ones(
    base_url: str,
) -> None:
    action = _shipment(base_url)
    result = _run(base_url, action.name, "shipments_id=299", *TRACKING, "--submit")
    assert result["outcome"] == "success", result
    assert _Shop.posts[-1]["path"] == "/shipments/299/save"
    # Order 299's own line items with its own quantities; 1561 and 1563 are order 298's.
    assert _Shop.posts[-1]["fields"] == {
        "form_key": "fk-ship",
        "shipment[items][1565]": "2",
        "shipment[items][1566]": "3",
        "shipment[comment_text]": "",
        "tracking[1][carrier_code]": "fedex",
        "tracking[1][number]": "TRK-299",
    }
    assert result["record_fields"] == ["shipment[items][1565]", "shipment[items][1566]"]

    # One of the record's own members may be given; the other keeps the page's value.
    result = _run(
        base_url, action.name, "shipments_id=299", *TRACKING, "shipment[items][1566]=1",
        "--submit",
    )
    assert result["outcome"] == "success", result
    sent = _Shop.posts[-1]["fields"]
    assert (sent["shipment[items][1565]"], sent["shipment[items][1566]"]) == ("2", "1")

    # On the captured record nothing is substituted: the capture is replayed.
    result = _run(base_url, action.name, "--submit")
    assert result["outcome"] == "success" and "record_fields" not in result, result
    assert _Shop.posts[-1]["path"] == "/shipments/298/save"
    assert {"shipment[items][1561]", "shipment[items][1563]"} <= set(_Shop.posts[-1]["fields"])


def test_numbered_field_of_another_record_is_refused_and_nothing_is_sent(base_url: str) -> None:
    action = _shipment(base_url)
    sent = len(_Shop.posts)
    for args, said in (
        # Order 300's page holds no field of the family: the refusal of before.
        (("shipments_id=300", *TRACKING), "shipment[items][1561], shipment[items][1563]"),
        # A captured number given for another record, and a number that is nobody's.
        (("shipments_id=299", *TRACKING, "shipment[items][1561]=1"), "shipment[items][1561]"),
        (("shipments_id=299", *TRACKING, "shipment[items][7]=1"), "shipment[items][7]"),
        # On the captured record only the captured names are arguments.
        ((*TRACKING, "shipment[items][1565]=1"), "shipment[items][1565]"),
        (("shipments_id=299", *TRACKING, "shipment[other][1565]=1"), "Unknown argument"),
    ):
        result = _run(base_url, action.name, *args, "--submit")
        assert result["invalid_arguments"] and said in result["error"], (args, result)
        assert result.get("submitted") is not True, (args, result)
    assert len(_Shop.posts) == sent


def test_form_whose_page_is_gone_after_the_step_is_registered_from_the_read_before_it(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    # Issue #127: submitting the shipment ships the order, and a shipped order's
    # form page answers 302 from then on.
    _Shop.mode = "one_shot"
    code, out = _session(
        f"{base_url}/shipments/298/new", data_dir,
        "4", "y", "done", "y",  # [4] Submit Shipment
    )
    assert code == 0, out
    assert "Not registered" not in out, out
    assert _Shop.shipped == {298} and len(_Shop.posts) == 1
    # Read over HTTP once before the confirmed click, by GET; the browser's own load first.
    assert _Shop.requests[:3] == [
        ("GET", "/shipments/298/new"), ("GET", "/shipments/298/new"),
        ("POST", "/shipments/298/save"),
    ]
    action = _action(base_url)
    captured = action.endpoint.html_form_submit["captured"]
    assert {"name": "form_key", "from": "page"} in captured["fields"]
    assert "fk-ship" not in _stored(data_dir)

    result = _run(base_url, action.name, "shipments_id=299", "--submit")
    assert result["outcome"] == "success", result
    assert _Shop.posts[-1]["path"] == "/shipments/299/save"
    assert _Shop.posts[-1]["fields"] == {
        "form_key": "fk-ship",
        "shipment[items][1565]": "2",
        "shipment[items][1566]": "3",
        "shipment[comment_text]": "",
    }
    assert result["record_fields"] == ["shipment[items][1565]", "shipment[items][1566]"]


def test_numbered_family_is_swapped_only_when_the_record_holds_none_of_the_captured_numbers(
) -> None:
    from site2cli.content.captured_forms import build, replay_pairs

    post = _form(
        [
            ("memo[items][1561][qty]", "1"),  # a line-item id, not the last segment
            ("tracking[1][number]", "TRK"),  # rows the page numbers 1, 2, ... on any record
            ("tracking[2][number]", "TRK-B"),
        ]
    )
    captured, _, error = build([post], {})
    assert not error, error
    where = {"target": "http://h/p/save", "page": "http://h/p", "moved": True}

    def run(html: str, params: dict, own: dict | None = None) -> tuple:
        listed: list[str] = []
        pairs, _, _, missing, _ = replay_pairs(
            captured, html, params, own=own, record_fields=listed, **where
        )
        return pairs, missing, listed

    # The record holds another item id and tracking row 1 only. The item family is its
    # own (no captured number is there). Row 2 is not a number of another record: row 1
    # of the same family is held, so the family is the same rows and row 2 is missing.
    html = _visible("/p/save", ("memo[items][1565][qty]", "4"), ("tracking[1][number]", "own"))
    pairs, missing, listed = run(html, {})
    assert "tracking[2][number]" in missing and "memo" not in missing, missing
    pairs, missing, listed = run(html, {"tracking[2][number]": "B"})
    assert not missing and listed == ["memo[items][1565][qty]"]
    assert pairs == [
        ("memo[items][1565][qty]", "4"), ("tracking[1][number]", "own"),
        ("tracking[2][number]", "B"),
    ]
    rows = _visible(
        "/p/save", ("memo[items][1565][qty]", "4"), ("tracking[1][number]", "own"),
        ("tracking[3][number]", "third"),
    )
    pairs, missing, listed = run(rows, {})
    assert "tracking[2][number]" in missing and listed == ["memo[items][1565][qty]"], missing
    # No captured row is held but another is: the record's own row, with its own value.
    # A value is sent to it only when the caller names that row; one given for a
    # captured row is refused, never moved to the record's row.
    html = _visible("/p/save", ("memo[items][1565][qty]", "4"), ("tracking[3][number]", "own"))
    pairs, missing, listed = run(html, {})
    assert not missing and ("tracking[3][number]", "own") in pairs
    assert listed == ["memo[items][1565][qty]", "tracking[3][number]"]
    assert not any(name.startswith(("tracking[1]", "tracking[2]")) for name, _ in pairs)
    pairs, missing, _ = run(html, {}, own={"tracking[3][number]": "mine"})
    assert not missing and ("tracking[3][number]", "mine") in pairs
    _, missing, _ = run(html, {"tracking[1][number]": "X"})
    assert missing.startswith("tracking[1][number] is no field of this record")
    assert "Nothing was sent" in missing


# --- what a confirmed Save changed on the record (issue #133) --------------------

LINE_ENDINGS = "posted body with other line endings only than the form's page held"
OTHER_VALUE = "posted another value than the form's page held for"
NOT_COMPARED = "the captured step changed on the record could not be compared"


def test_unedited_save_reports_that_only_line_endings_differ(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    # [1] Title  [2] Body  [3] Save. Nothing is edited, and the record is rewritten anyway.
    code, out = _session(f"{base_url}/notes/3", data_dir, "3", "y", "done", "y")
    assert code == 0 and "Registered write action" in out, out
    assert _Shop.posts[0]["fields"]["body"] == "line one\r\nline two"  # what the browser sent
    assert LINE_ENDINGS in out and OTHER_VALUE not in out and NOT_COMPARED not in out, out
    assert "empty value" not in out and "fk-note" not in out, out


def test_edited_field_is_reported_as_changed_with_both_values(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    code, out = _session(
        f"{base_url}/notes/3", data_dir, "fill 1 New title", "3", "y", "done", "y"
    )
    assert code == 0 and "Registered write action" in out, out
    assert f"{OTHER_VALUE} title ('Old title' -> 'New title')" in out, out
    assert LINE_ENDINGS in out, out


def test_script_built_form_says_no_comparison_could_be_made(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    _Shop.mode = "note_script"
    code, out = _session(f"{base_url}/notes/3", data_dir, "3", "y", "done", "y")
    assert code == 0 and "Registered write action" in out, out
    assert f"What {NOT_COMPARED}" in out and "a form built by script" in out, out
    assert LINE_ENDINGS not in out and OTHER_VALUE not in out, out


def test_save_note_skips_tokens_and_secrets_cuts_long_values_and_merges_the_cleared_note(
    base_url: str,
) -> None:
    more = (
        '<input type="hidden" name="api_token" value="tok-old-Zq9">'
        '<input name="sku" value="S-1" disabled><input name="price" value="70.00">'
        '<input type="hidden" name="rev" value="1">'
    )
    post = FormPost(
        page=f"{base_url}/notes/3",
        url=f"{base_url}/notes/save",
        pairs=[
            ("form_key", "fk-other"), ("rev", "2"), ("api_token", "tok-new-Zq9"),
            ("title", "N" * 300), ("body", "line one\r\nline two"), ("sku", ""), ("price", ""),
        ],
        page_html=NOTE % more,
    )
    action, note = _register(base_url, post)
    assert action is not None, note
    # One note: both cleared fields (a disabled one too), then the rest.
    assert note.count("Note:") == 1 and "posted an empty value for sku, price, which" in note
    assert LINE_ENDINGS in note and f"{OTHER_VALUE} title ('Old title' -> '{'N' * 40}...')" in note
    assert "N" * 41 not in note and "70.00" not in note and "S-1" not in note
    for unsaid in ("tok-", "api_token", "form_key", "fk-", "rev", NOT_COMPARED):
        assert unsaid not in note, (unsaid, note)

    # A visible secret-named field is refused at registration; it is not compared either.
    post.page_html = post.page_html.replace('type="hidden" name="api_token"', 'name="api_token"')
    from site2cli.content.captured_forms import step_changes

    found, why = step_changes([post])
    assert not why and "tok-" not in str(found) and "api_token" not in str(found), found

    # No copy of the page from before the step: said, and still registered.
    post.page_html, post.pairs = None, [("form_key", "fk-other"), ("title", "T"), ("body", "b")]
    action, note = _register(base_url, post)
    assert action is not None and f"What {NOT_COMPARED}: no copy of the form's page" in note, note


# --- a value edited during the capture is not a default of the action (#127) ---

NAME, PRICE, STATUS = "product[name]", "product[price]", "product[status]"


def test_field_edited_in_the_capture_session_must_be_passed_on_every_run(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    # [1] Name  [2] Price  [3] Status  [4] Save. The session disables the product
    # (status 2) and saves: a later price change must not disable it again.
    code, out = _session(
        f"{base_url}/goods/7/edit", data_dir, "select 3 2", "4", "y", "done", "y",
    )
    assert code == 0, out
    flat = " ".join(out.split())
    assert _Shop.posts[0]["fields"] == {NAME: "Tee", PRICE: "9.00", STATUS: "2"}
    assert f"edited during the capture: {STATUS} (captured: '2')" in flat, out
    assert "must be passed on every run" in flat and f"{STATUS}=<value> --submit" in flat
    assert "differed between the captures" not in flat, out  # there was one capture

    action = _action(base_url)
    captured = action.endpoint.html_form_submit["captured"]
    assert captured["fields"] == [
        {"name": NAME, "value": "Tee"},
        {"name": PRICE, "value": "9.00"},
        {"name": STATUS, "edited": True},  # no value is kept
    ]
    assert [p.name for p in action.endpoint.parameters if p.required] == [STATUS]

    refused = _run(base_url, action.name, f"{PRICE}=62.10", "--submit")
    assert refused["invalid_arguments"] and STATUS in refused["error"], refused
    assert "edited during the capture" in refused["error"]
    assert len(_Shop.posts) == 1  # nothing was sent

    result = _run(base_url, action.name, f"{PRICE}=62.10", f"{STATUS}=1", "--submit")
    assert result["outcome"] == "success", result
    assert _Shop.posts[-1]["fields"] == {NAME: "Tee", PRICE: "62.10", STATUS: "1"}
    assert result["captured_values_sent"] == [NAME]


def test_capture_with_no_edit_has_no_required_field_and_says_what_it_carried_over(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    code, out = _session(f"{base_url}/goods/7/edit", data_dir, "4", "y", "done", "y")
    assert code == 0, out
    assert "edited during the capture" not in " ".join(out.split()), out
    action = _action(base_url)
    assert not [p.name for p in action.endpoint.parameters if p.required]
    assert not any("edited" in f for f in action.endpoint.html_form_submit["captured"]["fields"])
    result = _run(base_url, action.name, f"{PRICE}=5", "--submit")
    assert result["outcome"] == "success", result
    assert _Shop.posts[-1]["fields"] == {NAME: "Tee", PRICE: "5", STATUS: "1"}
    assert result["captured_values_sent"] == [NAME, STATUS]


def test_edit_through_a_drawn_control_with_no_name_is_said_at_registration(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    # [4] a switch drawn by script (a div): the session sees a click, not a field.
    _Shop.mode = "drawn"
    code, out = _session(
        f"{base_url}/goods/7/edit", data_dir, "4", "y", "5", "y", "done", "y",
    )
    assert code == 0, out
    flat = " ".join(out.split())
    assert _Shop.posts[0]["fields"][STATUS] == "2", out
    assert "could not tell which fields" in flat and "Enable product" in flat, out
    # Not known as an edit, so still sent as captured; the run result shows it.
    result = _run(base_url, _action(base_url).name, f"{PRICE}=5", "--submit")
    assert result["outcome"] == "success", result
    assert _Shop.posts[-1]["fields"][STATUS] == "2"
    assert result["captured_values_sent"] == [NAME, STATUS]


def test_switch_that_was_matched_to_a_posted_field_is_not_also_called_unclear(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    # [4] a checkbox: clicking one is confirmed like any click that may write, and
    # the session knows the field it set by its name.
    _Shop.mode = "box"
    code, out = _session(
        f"{base_url}/goods/7/edit", data_dir, "4", "y", "5", "y", "done", "y",
    )
    assert code == 0, out
    flat = " ".join(out.split())
    assert _Shop.posts[0]["fields"]["product[featured]"] == "1", out
    assert "edited during the capture: product[featured] (captured: '1')" in flat, out
    assert "could not tell" not in flat, out


def test_edited_multi_select_is_matched_by_its_bracketed_names_and_said_to_stay_captured(
    base_url: str,
) -> None:
    # The control is named website_ids; a browser posts website_ids[] per option,
    # a script may post groups[0], groups[1].
    post = _goods(base_url, 7, "website_ids", "groups", "website_ids[]")
    post.pairs += [("website_ids[]", "1"), ("website_ids[]", "2"), ("groups[0]", "a"),
                   ("groups[1]", "b"), ("groups_extra", "x")]
    action, note = _register(base_url, post)
    assert action is not None, note
    assert "could not tell" not in note and "edited control" not in note, note
    assert (
        "groups[0], groups[1], website_ids[] was edited, but a multi-select is sent as captured"
        in note
    ), note
    assert not [p.name for p in action.endpoint.parameters if p.required]
    result = _run(base_url, action.name, "--submit")
    assert result["outcome"] == "success", result
    assert {"website_ids[]", "groups[0]", "groups[1]"} <= set(result["captured_values_sent"])


def _goods(base_url: str, product: int, *edited: str, **values: str) -> FormPost:
    pairs = {NAME: "Tee", PRICE: "9.00", STATUS: "2", **values}
    return FormPost(
        page=f"{base_url}/goods/{product}/edit",
        url=f"{base_url}/goods/{product}/save",
        pairs=list(pairs.items()),
        edited=set(edited),
    )


def test_field_edited_in_any_merged_capture_is_required_and_keeps_no_value(
    base_url: str,
) -> None:
    # Two records, the same values; only the second capture edited the status.
    action, note = _register(base_url, _goods(base_url, 7), _goods(base_url, 8, STATUS))
    assert action is not None, note
    captured = action.endpoint.html_form_submit["captured"]
    assert {"name": STATUS, "edited": True} in captured["fields"]
    assert {"name": PRICE, "value": "9.00"} in captured["fields"]
    required = {p.name for p in action.endpoint.parameters if p.required}
    assert required == {"goods_id", STATUS}
    assert f"edited during the capture: {STATUS} (captured: '2')" in note
    assert "differed between the captures" not in note  # the status did not differ

    refused = _run(base_url, action.name, "goods_id=8", "--submit")
    assert refused["invalid_arguments"] and STATUS in refused["error"], refused
    result = _run(base_url, action.name, "goods_id=8", f"{STATUS}=1", "--submit")
    assert result["outcome"] == "success", result
    assert _Shop.posts[-1]["fields"] == {NAME: "Tee", PRICE: "9.00", STATUS: "1"}
    assert result["captured_values_sent"] == [NAME, PRICE]


def test_edited_field_only_some_captures_posted_stays_optional_with_no_value() -> None:
    from site2cli.content.captured_forms import build

    a = _goods("http://h", 7)
    b = _goods("http://h", 8, "note", note="mine")  # only this record posted a note
    captured, parameters, error = build([a, b], {})
    assert not error, error
    assert {"name": "note", "optional": True} in captured["fields"]
    assert ("note", False) in [(p.name, p.required) for p in parameters]


def test_static_field_posted_with_another_value_than_the_page_held_is_an_edit(
    base_url: str,
) -> None:
    # No fill step is known (a FormPost built by hand), but the page as read
    # before the step holds the form: its title was "Great", "Fine" was posted.
    post = _saved_review(base_url, 1)
    post.pairs = [(n, "Fine" if n == "title" else v) for n, v in post.pairs]
    post.page_html = _review_page(1, "fk-before", _Shop.reviews[1])
    action, note = _register(base_url, post)
    assert action is not None, note
    assert "edited during the capture: title (captured: 'Fine')" in note
    assert [p.name for p in action.endpoint.parameters if p.required] == ["title"]
    refused = _run(base_url, action.name, "nickname=Al", "--submit")
    assert refused["invalid_arguments"] and "title" in refused["error"], refused
    assert _Shop.reviews[1]["title"] == "Great"
    result = _run(base_url, action.name, "nickname=Al", "title=Good", "--submit")
    assert result["outcome"] == "success", result
    assert _Shop.reviews[1] == {
        "nickname": "Al", "title": "Good", "detail": "Loved it", "status_id": "1",
    }
    assert result["captured_values_sent"] == []  # the page held every other field


def test_action_registered_before_edit_marks_still_runs_and_reports_captured_values(
    base_url: str,
) -> None:
    action, _ = _register(base_url, _goods(base_url, 7, STATUS))
    site = _get_registry().get_site(site_key(base_url))
    # As stored before this change: the edited status is a captured value like any other.
    spec = action.endpoint.html_form_submit
    spec["captured"]["fields"][2] = {"name": STATUS, "value": "2"}
    old = [p.model_copy(update={"required": False}) for p in action.endpoint.parameters]
    endpoint = action.endpoint.model_copy(update={"parameters": old})
    _get_registry().add_site(
        site.model_copy(update={"actions": [action.model_copy(update={"endpoint": endpoint})]})
    )
    result = _run(base_url, action.name, f"{PRICE}=5", "--submit")
    assert result["outcome"] == "success", result
    assert _Shop.posts[-1]["fields"] == {NAME: "Tee", PRICE: "5", STATUS: "2"}
    assert result["captured_values_sent"] == [NAME, STATUS]


def test_edited_numbered_field_gives_way_to_the_other_records_own_fields(base_url: str) -> None:
    # The quantity of line item 1561 was edited on order 298. On order 299 that
    # name is nobody's: its own items go with their own values, as before.
    post = FormPost(
        page=f"{base_url}/shipments/298/new",
        url=f"{base_url}/shipments/298/save",
        pairs=[("form_key", BROWSER_KEY), ("shipment[items][1561]", "1"),
               ("shipment[items][1563]", "1"), ("shipment[comment_text]", "")],
        edited={"shipment[items][1561]"},
    )
    action, note = _register(base_url, post)
    assert action is not None, note
    refused = _run(base_url, action.name, "--submit")  # the captured record: say the quantity
    assert refused["invalid_arguments"] and "shipment[items][1561]" in refused["error"]
    result = _run(base_url, action.name, "shipments_id=299", "--submit")
    assert result["outcome"] == "success", result
    assert result["record_fields"] == ["shipment[items][1565]", "shipment[items][1566]"]
    assert _Shop.posts[-1]["fields"] == {
        "form_key": "fk-ship", "shipment[items][1565]": "2", "shipment[items][1566]": "3",
        "shipment[comment_text]": "",
    }


# --- review findings on PR #140 -------------------------------------------------


def test_edited_value_that_happens_to_equal_the_url_id_is_still_an_edit(base_url: str) -> None:
    # Product 2 was set to status 2: the same text as the id in the URL, and no more.
    action, note = _register(base_url, _goods(base_url, 2, STATUS))
    assert action is not None, note
    fields = action.endpoint.html_form_submit["captured"]["fields"]
    assert {"name": STATUS, "edited": True} in fields
    refused = _run(base_url, action.name, f"{PRICE}=5", "--submit")
    assert refused["invalid_arguments"] and STATUS in refused["error"], refused


def test_static_edit_is_judged_for_each_capture_on_its_own() -> None:
    from site2cli.content.captured_forms import edited_fields

    def capture(record: int, held: str) -> FormPost:
        page = f"http://h/notes/{record}"
        html = f'<form method="post" action="/notes/{record}/save"><textarea name="text">'
        return FormPost(
            page=page, url=f"{page}/save", pairs=[("text", "a\r\nb")],
            page_html=f"<html><body>{html}{held}</textarea></form></body></html>",
        )

    # The first record held the same text (other line endings only); the second
    # held another text, so there the posted one is an edit.
    assert edited_fields([capture(1, "a\nb")]) == set()
    assert edited_fields([capture(1, "a\nb"), capture(2, "old")]) == {"text"}


def test_switch_whose_own_change_posts_the_form_is_known_as_the_edit(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    # [4] a checkbox that saves by fetch as soon as it is ticked: the POST leaves
    # before the click step has returned.
    _Shop.mode = "saves"
    code, out = _session(f"{base_url}/goods/7/edit", data_dir, "4", "y", "done", "y")
    assert code == 0, out
    assert _Shop.posts[0]["fields"]["product[featured]"] == "1", out
    captured = _action(base_url).endpoint.html_form_submit["captured"]
    assert {"name": "product[featured]", "edited": True} in captured["fields"], out
    assert "could not tell" not in " ".join(out.split()), out


def test_edited_multi_select_of_merged_captures_is_named_as_it_was_posted(base_url: str) -> None:
    # Two records: the action stores items[{items_id}][tags][], the note says what was posted.
    posts = []
    for product, item in ((7, 1561), (8, 1565)):
        post = _goods(base_url, product, f"items[{item}][tags]")
        post.pairs += [(f"items[{item}][tags][]", "x"), (f"items[{item}][tags][]", "y")]
        posts.append(post)
    action, note = _register(base_url, *posts)
    assert action is not None, note
    assert "items[1561][tags][], items[1565][tags][] was edited, but a multi-select" in note
    assert "could not tell" not in note, note


# --- issue #148: a fill whose element could not be inspected ---------------------

TYPED = "62.10"


def test_value_of_an_uninspected_fill_is_a_required_argument_and_is_kept_nowhere(
    base_url: str, data_dir: Path, chromium: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # [1] Name  [2] Price  [3] Status  [4] Save. The inspection of the Price box is
    # made to fail, as it does when the page is leaving while the fill is typed.
    from site2cli.tiers.step_cache import StepTrace

    inspect = StepTrace.inspect

    async def failing(self: StepTrace, target: object, role: object = None) -> dict | None:
        return None if role and role[1] == "Price" else await inspect(self, target, role)

    monkeypatch.setattr(StepTrace, "inspect", failing)
    code, out = _session(
        f"{base_url}/goods/7/edit", data_dir, f"fill 2 {TYPED}", "4", "y", "done", "y"
    )
    assert code == 0, out
    assert _Shop.posts[0]["fields"][PRICE] == TYPED  # it was really typed and sent
    flat = " ".join(out.split())
    assert "could not be inspected because the page was changing" in flat, out
    assert "password or secret-named" not in flat and "Not registered" not in flat, out
    assert f"typed while the page was changing: {PRICE}" in flat, out
    assert TYPED not in out and TYPED not in _stored(data_dir)  # registry, workflows, traces

    action = _action(base_url)
    assert {"name": PRICE, "edited": True, "uninspected": True} in (
        action.endpoint.html_form_submit["captured"]["fields"]
    )
    assert PRICE in [p.name for p in action.endpoint.parameters if p.required]
    assert TYPED not in action.model_dump_json()

    refused = _run(base_url, action.name, "--submit")
    assert refused["invalid_arguments"] and PRICE in refused["error"], refused
    assert len(_Shop.posts) == 1  # nothing was sent
    result = _run(base_url, action.name, f"{PRICE}=5.00", "--submit")
    assert result["outcome"] == "success", result
    assert _Shop.posts[-1]["fields"][PRICE] == "5.00"


def test_uninspected_value_is_judged_by_the_posted_field_not_called_a_password(
    base_url: str, data_dir: Path
) -> None:
    seen = {"uninspected": {TYPED}}
    # A plain field: registered, required, and the note neither blames a password
    # field nor repeats the value.
    action, note = _register(base_url, _post(base_url, 230, tracking=TYPED), **seen)
    assert action is not None, note
    assert "typed while the page was changing: tracking" in note and TYPED not in note
    assert "tracking" in [p.name for p in action.endpoint.parameters if p.required]
    assert TYPED not in _stored(data_dir)
    # Its own name is secret-like, or the page showed it as a password box: as before.
    boxed = _post(base_url, 231, note=TYPED)
    boxed.password_names = {"note"}
    for post in (_post(base_url, 231, api_token=TYPED), boxed):
        action, why = _register(base_url, post, **seen)
        assert action is None and "password or secret-named field" in why, why
    # A value also typed into a confirmed password box stays a secret.
    action, why = _register(base_url, _post(base_url, 232, tracking=TYPED), secrets={TYPED}, **seen)
    assert action is None and "password or secret-named field" in why, why
    # Where it cannot be left out (a path), the refusal says what is true.
    moved = _post(base_url, 233)
    moved.url += f"/{TYPED}"
    action, why = _register(base_url, moved, **seen)
    assert action is None and "could not be inspected" in why and "password" not in why, why
    assert TYPED not in _stored(data_dir)


def test_uninspected_value_is_found_url_encoded_and_json_escaped(
    base_url: str, data_dir: Path
) -> None:
    # Review of PR #149: the forms a typed secret is masked in are the ones looked for.
    in_path = _post(base_url, 234)
    in_path.url += "/violet%20room"
    twice = _post(base_url, 235)
    twice.pairs += [("tag", 'cedar"lake'), ("tag", 'cedar"lake')]
    for post, typed in ((in_path, "violet room"), (twice, 'cedar"lake')):
        action, why = _register(base_url, post, uninspected={typed})
        assert action is None and "could not be inspected" in why, why
    assert "violet" not in _stored(data_dir) and "cedar" not in _stored(data_dir)


def test_changes_note_never_shows_an_uninspected_value_whatever_the_field_is_called(
    base_url: str,
) -> None:
    # Review of PR #149: a name with " (" in it, and a value long enough to be cut.
    typed = "Q" * 60
    post = FormPost(
        page=f"{base_url}/notes/3",
        url=f"{base_url}/notes/save",
        pairs=[
            ("form_key", "fk-other"), ("title", "New"), ("body", "line one\r\nline two"),
            ("memo (internal)", typed),
        ],
        page_html=NOTE % '<input name="memo (internal)" value="was">',
    )
    action, note = _register(base_url, post, uninspected={typed})
    assert action is not None, note
    assert "QQQ" not in note and "'was'" not in note, note
    assert "memo (internal)" in note and "title ('Old title' -> 'New')" in note, note
