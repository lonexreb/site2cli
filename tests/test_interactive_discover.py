"""`discover --interactive`: a scripted person drives a real Chromium page (issue #12)."""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from typer.testing import CliRunner

from site2cli.cli import app
from site2cli.config import extra_headers, get_config, reset_config
from site2cli.registry import SiteRegistry, site_key

SECRET = "hunter2-Zq9"
PAGE = """<html><head><title>Shop [bold]</title></head><body>
<button id="load" onclick="fetch('/api/items')">Load items</button>
<input id="q" aria-label="Query">
<button id="go" onclick="fetch('/api/search?q=' + window.q.value)">Search</button>
<form action="/submit" method="post"><input name="note" aria-label="Note">
<button id="send" type="submit">Send</button></form>
<input id="pin" name="pin" type="password" aria-label="PIN">
<button id="login" onclick="fetch('/api/login', {method: 'POST',
  headers: {'Content-Type': 'application/json'},
  body: JSON.stringify({pin: document.getElementById('pin').value})})">Log in</button>
<form action="/page" method="get"><input name="pw" type="password" aria-label="Code">
<button type="submit">Enter</button></form>
<button onclick="fetch('/api/slow', {method: 'POST', body: window.pin.value})">Slow</button>
</body></html>"""

PRODUCT = """<html><head><title>Product</title></head><body>
<form action="/product/save" method="post">
<label for="w">Websites</label><select id="w" name="websites[]" multiple>
<option value="1">Main</option><option value="2" selected>Second</option>
<option value="3">Third</option></select>
<span id="gl">Groups</span><input type="hidden" name="groups" id="g" value="Retail">
<div role="listbox" aria-multiselectable="true" aria-labelledby="gl" tabindex="0">
<div role="option" aria-selected="false" onclick="pick(this)">General</div>
<div role="option" aria-selected="true" onclick="pick(this)">Retail</div>
<div role="option" aria-selected="false" onclick="pick(this)">VIP</div></div>
<button type="submit">Save</button></form>
<script>function pick(o) {
  o.setAttribute('aria-selected', o.getAttribute('aria-selected') !== 'true');
  document.getElementById('g').value = [...document.querySelectorAll(
    '[role=option][aria-selected=true]')].map(e => e.textContent).join('|');
}</script></body></html>"""

# The page fills the SKU from the name until the SKU is edited (issue #133), and
# the code box upper-cases whatever is typed.
SKU = """<html><head><title>New product</title></head><body>
<input id="n" aria-label="Name" value="site2cli capture b2">
<input id="s" aria-label="SKU"><input id="c" aria-label="Code">
<button onclick="fetch('/api/search?q=' + encodeURIComponent(s.value + '|' + c.value))">
Check</button><script>let edited = false;
s.addEventListener('input', () => { if (!edited) { edited = true; s.value = n.value + s.value; } });
c.addEventListener('input', () => { c.value = c.value.toUpperCase(); });
</script></body></html>"""

# Switches as a shop admin draws them (issue #127): the checkbox is there but cannot
# be hit, and its styled label is what a person clicks.
TOGGLES = """<html><head><title>Rule</title><style>
.sw { position: relative; display: block; height: 30px; }
.sw label { position: relative; display: inline-block; width: 60px; height: 24px;
  background: #ccc; }
#a { position: absolute; opacity: 0; width: 60px; height: 24px; margin: 0;
  clip: rect(0, 0, 0, 0); overflow: hidden; }
#b { position: absolute; left: -9999px; }
#c { position: absolute; left: -9999px; }
</style></head><body><form action="/rule/save" method="post">
<div class="sw"><input type="checkbox" id="a" name="active" value="1" aria-label="Active">
<label for="a"></label></div>
<div class="sw"><input type="checkbox" id="b" name="stop" value="1" aria-label="Stop" checked>
<label for="b"></label></div>
<div class="sw"><input type="checkbox" id="c" name="lone" value="1" aria-label="Lone"></div>
<button type="submit">Save</button></form></body></html>"""
SLOW_TOGGLE = """<html><head><title>Rule</title><style>
#a { position: absolute; left: -9999px; }</style></head><body>
<input type="checkbox" id="a" aria-label="Active"
  onchange="location.href = '/toggled?on=' + this.checked"><label for="a">Active</label>
</body></html>"""

# A grid's mass-action menus as a shop admin draws them (issue #133): one with ARIA
# roles, one of bare elements that only have a click handler, and a wizard whose
# controls a script inserts later than a step waits.
MENU = """<html><head><title>Grid</title></head><body>
<span onclick="hit('caption')">Sort by name</span>
<button onclick="m.style.display = 'block'">Actions</button>
<ul id="m" role="menu" style="display:none">
<li role="none"><span role="menuitem" onclick="hit('aria')">Update attributes</span></li></ul>
<button onclick="p.style.display = 'block'">More</button>
<ul id="p" style="display:none">
<li><span onclick="hit('span')">Change status</span></li>
<li><div id="dv">Assign group</div></li>
<li><a id="an">Subscribe</a></li>
<li id="li">Delete rows</li>
<li><span>Only a caption</span></li></ul>
<button onclick="setTimeout(() => { const b = document.createElement('button');
  b.textContent = 'Next step'; b.onclick = () => hit('wizard'); w.appendChild(b); }, 1200)">
Wizard</button><div id="w"></div>
<script>function hit(what) { fetch('/api/search?q=' + what); }
for (const id of ['dv', 'an', 'li'])
  document.getElementById(id).addEventListener('click', () => hit(id));
</script></body></html>"""

# A bulk "Update attributes" page as a shop admin draws it (issue #133): one row per
# attribute, its input disabled until the row's own "Change" box is ticked. Every
# box has the same label; what differs is its name, its id or only the row header.
_ATTRIBUTES = ["Price", "Sale", "Tax Class"] + [f"Attribute {n}" for n in range(4, 43)]

# Controls that hold a state (issue #133): a grid's row checkboxes, boxes with a
# value, a password box and a secret-named box, a dropdown and a collapsible.
STATE = """<html><head><title>State</title></head><body>
<input type="checkbox" aria-label="Row 1"><input type="checkbox" aria-label="Row 2" checked>
<input type="checkbox" id="all" aria-label="All rows">
<input type="radio" name="r" aria-label="Asc" checked>
<input type="radio" name="r" aria-label="Desc">
<input aria-label="Comment"><textarea aria-label="Notes"></textarea>
<input type="number" aria-label="Qty" value="3">
<input type="password" aria-label="PIN" value="pin-Va1ue-77">
<input name="api_token" aria-label="Key" value="tok-Zz81-xy">
<select aria-label="Status"><option>Pending</option><option selected>Shipped</option></select>
<button aria-expanded="false" onclick="this.setAttribute('aria-expanded', 'true')">Filters</button>
<input name="auth_token" list="dl" aria-label="Scope" value="scope-Qq42-zz">
<datalist id="dl"><option value="read"></datalist>
<script>document.getElementById('all').indeterminate = true;</script></body></html>"""


def _bulk_row(label: str) -> str:
    key = label.lower().replace(" ", "_")
    field, box = f'name="{key}"', f'name="toggle_{key}"'
    if label == "Sale":
        box = 'id="toggle_sale"'  # no name: a stable id
    elif label == "Tax Class":
        field, box = "", 'id="F0O998T"'  # no name and a generated id: the row header
    toggle = "this.closest('tr').querySelector('input[type=text]').disabled = !this.checked"
    return (
        f'<tr><th>{label}</th><td><input type="text" {field} disabled></td>'
        f'<td><label><input type="checkbox" {box} onclick="{toggle}"> Change</label></td></tr>'
    )


BULK = (
    "<html><head><title>Update attributes</title></head><body><table>"
    + "".join(_bulk_row(label) for label in _ATTRIBUTES)
    + """</table><button onclick="fetch('/api/search?q='
  + document.querySelector('[name=price]').value)">Check</button></body></html>"""
)

# Review of #142: two boxes whose `aria-label` replaces their own (differing) label and
# whose ids are generated, and a disabled input whose only neighbour is a checkbox
# disabled through ARIA alone.
LABELS = """<html><head><title>Sizes</title></head><body><table>
<tr><td><label for="A1B2C3D">Width</label><input id="A1B2C3D" aria-label="Size"></td></tr>
<tr><td><label for="E4F5G6H">Height</label><input id="E4F5G6H" aria-label="Size"></td></tr>
<tr><td><input name="locked" aria-label="Locked" disabled>
<input type="checkbox" aria-disabled="true" aria-label="Unlock"></td></tr>
</table></body></html>"""


class _Site(BaseHTTPRequestHandler):
    queries: list[str] = []
    posts: list[str] = []

    def _send(self, body: str, kind: str) -> None:
        data = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802
        url = urlsplit(self.path)
        if url.path == "/api/search":
            type(self).queries.append(parse_qs(url.query).get("q", [""])[0])
            self._send(json.dumps({"results": [{"name": "widget"}]}), "application/json")
        elif url.path == "/api/items":
            self._send(json.dumps({"items": [{"id": 1}]}), "application/json")
        elif url.path == "/toggled":
            # The switch's change handler navigates here, slowly.
            type(self).queries.append(parse_qs(url.query).get("on", [""])[0])
            time.sleep(2.6)
            self._send("<html><body>Saved</body></html>", "text/html")
        elif url.path == "/slow-toggle":
            self._send(SLOW_TOGGLE, "text/html")
        elif url.path == "/toggles":
            self._send(TOGGLES, "text/html")
        elif url.path == "/product":
            self._send(PRODUCT, "text/html")
        elif url.path == "/bulk":
            self._send(BULK, "text/html")
        elif url.path == "/labels":
            self._send(LABELS, "text/html")
        elif url.path == "/menu":
            self._send(MENU, "text/html")
        elif url.path == "/state":
            self._send(STATE, "text/html")
        elif url.path == "/sku":
            self._send(SKU, "text/html")
        else:
            self._send(PAGE, "text/html")

    def do_POST(self) -> None:  # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        type(self).posts.append(f"{self.path} {body}")
        if self.path == "/api/slow":
            # Headers now, body later than the session waits: read after `done`.
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "11")
            self.end_headers()
            self.wfile.flush()
            time.sleep(3.6)
            self.wfile.write(b'{"ok":true}')
            return
        self._send(json.dumps({"ok": True}), "application/json")

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def base_url() -> Iterator[str]:
    _Site.queries, _Site.posts = [], []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Site)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


@pytest.fixture(autouse=True)
def data_dir(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    path = Path(tempfile.mkdtemp(prefix="s2c"))
    monkeypatch.setenv("XDG_DATA_HOME", str(path))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)  # this mode uses no LLM
    reset_config()
    yield path
    extra_headers.set({})
    reset_config()
    shutil.rmtree(path, ignore_errors=True)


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


def _session(url: str, data_dir: Path, *lines: str, trace: bool = False) -> tuple[int, str]:
    script = data_dir / "commands.txt"
    script.write_text("\n".join(lines) + "\n")
    args = ["discover", url, "--interactive", "--commands", str(script), "--no-enhance"]
    if trace:
        args += ["--save-trace", str(data_dir / "trace.json")]
    result = CliRunner().invoke(app, args)
    script.unlink()
    return result.exit_code, result.output


def _registry() -> SiteRegistry:
    return SiteRegistry(get_config().db_path)


def _workflows() -> list[Path]:
    return list(get_config().workflows_dir.glob("*.json"))


def test_click_reports_its_api_call_and_done_registers_it(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    # Element 1 is the "Load items" button; a script button may write, so: y.
    # Saving a workflow that may write is then declined.
    code, out = _session(base_url, data_dir, "1", "y", "done", "load", "n")
    assert code == 0, out
    assert "Loading the page caused 0 API call(s)" in out
    after_click = out.split('Clicking button "Load items" caused 1 API call(s)')[1]
    assert "GET /api/items" in after_click.split("site2cli>")[0]
    assert "Shop [bold]" in out  # page text is escaped, not read as markup
    site = _registry().get_site(site_key(base_url))
    assert [a.endpoint.path_pattern for a in site.actions] == ["/api/items"]
    assert "saving was not confirmed" in out and _workflows() == []


def test_fill_then_search_discovers_the_parameter_and_saves_a_replayable_workflow(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    code, out = _session(
        base_url, data_dir,
        "find quer", "1", "y", "fill 2 widget", "3", "y", "done", "find-widget", "y",
    )
    assert code == 0, out
    assert _Site.queries == ["widget"]
    assert '[2] textbox "Query"' in out.split("site2cli> find quer")[1].splitlines()[1]
    assert 'Fill on textbox "Query" caused 0 API call(s)' in out
    # Only this step's call: the earlier click's /api/items is not reported again.
    step = out.split('Clicking button "Search" caused 1 API call(s)')[1].split("Shop")[0]
    assert "GET /api/search" in step and "/api/items" not in step
    site = _registry().get_site(site_key(base_url))
    search = next(a for a in site.actions if a.endpoint and "search" in a.endpoint.path_pattern)
    assert [p.name for p in search.endpoint.parameters] == ["q"]
    saved = next(a for a in site.actions if a.name == "find-widget")
    assert saved.tier.value == "workflow" and saved.workflow_id

    # The existing Tier 2 path replays it: the page is driven again, no prompt.
    from site2cli.router import Router

    # A script button may write, so the replay needs the go-ahead (issue #138);
    # the typed text is an argument named after the box, with "widget" as default.
    router = Router(_registry())
    assert "--submit" in asyncio.run(router.execute(site.domain, "find-widget", {}))["error"]
    refused = asyncio.run(router.execute(site.domain, "find-widget", {}, confirm_submit=True))
    assert "Missing argument(s): q" in refused["error"]  # a write takes no session value
    result = asyncio.run(
        router.execute(site.domain, "find-widget", {"q": "widget"}, confirm_submit=True)
    )
    assert result.get("transport") == "workflow", result
    assert result["arguments"] == {"q": "widget"}
    asyncio.run(router.execute(site.domain, "find-widget", {"q": "gadget"}, confirm_submit=True))
    assert _Site.queries == ["widget", "widget", "gadget"]


def test_submit_needs_confirmation_other_site_is_refused_and_quit_saves_nothing(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    # Element 5 is the POST form's submit button; "1"+"y" performs a real step first.
    code, out = _session(
        base_url, data_dir, "go http://example.invalid/x", "5", "n", "bogus", "1", "y", "quit"
    )
    assert code == 0, out
    assert "may submit or change something" in out and "Not clicked." in out
    assert _Site.posts == []
    assert "example.invalid/x is not on" in out
    assert "Commands: N (click element N)" in out.split("site2cli> bogus")[1]
    assert "Left without saving anything." in out
    assert _registry().get_site(site_key(base_url)) is None
    assert _workflows() == [] and not list(get_config().specs_dir.glob("*"))


def test_password_value_is_never_shown_or_saved(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    code, out = _session(base_url, data_dir, f"fill 6 {SECRET}", "7", "y", "done")
    assert code == 0, out
    assert _Site.posts == [f'/api/login {{"pin":"{SECRET}"}}']  # it was really typed and sent
    assert "POST /api/login" in out and "fill 6 ********" in out
    assert SECRET not in out
    assert "Steps not saved as a workflow: a value was typed into a password" in out
    assert _leaks(data_dir) == [] and _workflows() == []
    assert _registry().get_site(site_key(base_url)).actions  # the endpoint itself is kept


def _leaks(data_dir: Path) -> list[Path]:
    return [p for p in data_dir.rglob("*") if p.is_file() and SECRET.encode() in p.read_bytes()]


def test_secret_in_a_response_read_after_done_is_scrubbed(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    code, out = _session(base_url, data_dir, f"fill 6 {SECRET}", "10", "y", "done", trace=True)
    assert code == 0, out
    assert _Site.posts == [f"/api/slow {SECRET}"]
    # The exchange was not complete at `done` (not reported) but was captured.
    assert "/api/slow" not in out.split("site2cli> done")[0]
    assert "/api/slow" in (data_dir / "trace.json").read_text()
    assert list(get_config().specs_dir.glob("*")) and list(get_config().clients_dir.glob("*"))
    assert SECRET not in out and _leaks(data_dir) == []


def test_secret_in_a_dropped_request_url_is_scrubbed(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    # A GET form sends the password in the URL of a page load, a dropped (non-API) request.
    code, out = _session(base_url, data_dir, f"fill 8 {SECRET}", "9", "done", trace=True)
    assert code == 1 and "No API traffic captured" in out, out
    assert "/page?pw=********" in (data_dir / "trace.json").read_text()
    assert "/page?pw=********" in out.replace("\n", "")
    assert SECRET not in out and _leaks(data_dir) == []


def test_interrupt_saves_nothing(
    base_url: str, data_dir: Path, chromium: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from site2cli.discovery.interactive import InteractiveSession

    async def interrupted(self: InteractiveSession, page: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(InteractiveSession, "run", interrupted)
    code, out = _session(base_url, data_dir, "done")
    assert code == 130 and "Interrupted: left without saving anything." in out
    assert _registry().get_site(site_key(base_url)) is None
    assert not list(get_config().specs_dir.glob("*"))


def test_multi_selects_are_listed_with_options_and_select_chooses_several(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    # Issue #127. [1] Websites (<select multiple>)  [2] Groups (role=listbox)  [3] Save.
    code, out = _session(
        f"{base_url}/product", data_dir,
        "find websites", "select 1 Main,Third", "select 2 General,VIP", "select 2 Nope",
        "3", "y", "done", "n", "n",
    )
    assert code == 0, out
    assert '[1] listbox "Websites" (options: Main, *Second, Third;' in out
    assert '[2] listbox "Groups" (options: General, *Retail, VIP;' in out
    assert "1 of 3 shown" not in out and out.count('[1] listbox "Websites"') >= 2  # find
    assert '[1] listbox "Websites" (options: *Main, Second, *Third;' in out
    assert '[2] listbox "Groups" (options: *General, Retail, *VIP;' in out
    assert "No option Nope" in out
    sent = parse_qs(_Site.posts[-1].split(" ", 1)[1])
    assert sent == {"websites[]": ["1", "3"], "groups": ["General|VIP"]}
    assert "select of several options" in out and _workflows() == []


def test_fill_leaves_exactly_the_text_in_a_box_the_page_fills_itself(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    # [1] Name  [2] SKU  [3] Code  [4] Check. The SKU became
    # "site2cli capture b2site2cli-capture-b2" on a real admin.
    code, out = _session(
        f"{base_url}/sku", data_dir,
        "fill 2 site2cli-capture-b2", "fill 3 ab1", "4", "y", "done", "check-sku", "y",
    )
    assert code == 0, out
    assert _Site.queries == ["site2cli-capture-b2|AB1"]
    flat = " ".join(out.split())
    assert "selected and typed again, and it now holds exactly the given text" in flat
    # A box whose script rewrites every input is reported as it is, not hidden.
    assert "The box does not hold the given text" in flat and "It now holds 'AB1'." in flat

    # The saved workflow's fill does the same when replayed, and says what differs.
    from site2cli.router import Router

    result = asyncio.run(
        Router(_registry()).execute(
            site_key(base_url),
            "check-sku",
            {"s": "site2cli-capture-b2", "c": "ab1"},
            confirm_submit=True,
        )
    )
    assert result.get("transport") == "workflow", result
    assert _Site.queries[1:] == ["site2cli-capture-b2|AB1"]
    assert '"differs": true' in json.dumps(result)


def test_switch_drawn_as_a_hidden_checkbox_under_its_label_is_toggled(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    # Issue #127. [1] Active (clipped, under its label)  [2] Stop (off-screen, with a
    # label)  [3] Lone (off-screen, no label)  [4] Save.
    code, out = _session(
        f"{base_url}/toggles", data_dir,
        "1", "y", "2", "y", "3", "y", "4", "y", "done", "n", "n",
    )
    assert code == 0, out
    assert "Not performed" not in out, out
    # On, off, on: each is what a click on the switch does.
    assert parse_qs(_Site.posts[-1].split(" ", 1)[1]) == {"active": ["1"], "lone": ["1"]}
    # The step says what was done in place of a click on the element itself.
    assert out.count("Clicked its label") == 2 and out.count("Set directly") == 1, out
    assert out.count("Now on.") == 2 and out.count("Now off.") == 1, out
    # The switches are replayable as states now (issue #138), so the steps are offered;
    # here the workflow (named "n") is not confirmed.
    assert "saving was not confirmed" in out and "cannot be replayed" not in out


def test_switch_whose_change_starts_a_slow_navigation_is_toggled_once(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    # The label click lands, and the page then navigates for longer than the click
    # waits: that is no reason to click again, which would switch it back.
    code, out = _session(f"{base_url}/slow-toggle", data_dir, "1", "y", "done", "n", "n")
    assert _Site.queries == ["true"], out
    assert "Clicked its label" in out and "Not performed" not in out, out


def test_menu_items_that_appear_after_a_click_are_found_and_clicked(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    # Issue #133: after "Actions", `find Update` said "(no elements)".
    code, out = _session(
        f"{base_url}/menu", data_dir,
        "find sort",  # there when the page loaded: a bare element is not listed
        "1", "y", "find update", "2", "y",  # [1] Actions  [2] the menuitem it opened
        "3", "y", "find status",  # [3] More: [4]-[7] its role-less items, [8] Wizard
        "4", "y", "5", "y", "6", "y", "7", "y",
        "list",  # the revealed items stay listed
        "done", "n", "n",
    )
    assert code == 0 and "Not performed" not in out, out
    assert '[2] menuitem "Update attributes"' in out, out
    for listed in (
        '[4] clickable "Change status"', '[5] clickable "Assign group"',
        '[6] link "Subscribe"', '[7] clickable "Delete rows"', '[8] button "Wizard"',
    ):
        assert listed in out, (listed, out)
    assert out.count('[4] clickable "Change status"') == 7, out  # 5 steps, find, list
    assert "Only a caption" not in out and "Sort by name" not in out, out
    # Clicking each one fired its handler.
    assert _Site.queries == ["aria", "span", "dv", "an", "li"], out


def test_find_reads_the_page_again_and_sees_controls_drawn_after_the_step(
    base_url: str, data_dir: Path, chromium: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Issue #133: a wizard's controls were found only after a `list`. They are drawn
    # 1.2 s after the click, later than the step waits before it lists the page.
    from site2cli.discovery.interactive import InteractiveSession

    answer = InteractiveSession.read_answer

    def think(self: InteractiveSession, prompt: str, **how: bool) -> str | None:
        line = answer(self, prompt, **how)
        if line == "find next":
            time.sleep(1.5)  # a person reads the page first; the wizard has drawn by then
        return line

    monkeypatch.setattr(InteractiveSession, "read_answer", think)
    # [1] Actions  [2] More  [3] Wizard, then [4] Next step.
    code, out = _session(
        f"{base_url}/menu", data_dir, "3", "y", "find next", "4", "y", "done", "n", "n"
    )
    assert code == 0, out
    assert "these numbers are new" in out and '[4] button "Next step"' in out, out
    assert _Site.queries == ["wizard"], out


def test_controls_with_the_same_label_are_told_apart_and_found_by_the_hint(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    # Issue #133: 42 checkboxes all listed as `checkbox "Change"`; `find sale` found nothing.
    code, out = _session(
        f"{base_url}/bulk", data_dir,
        "find toggle_price", "find sale", "find tax", "find change", *["more"] * 4, "quit",
    )
    assert code == 0, out
    assert '[2] checkbox "Change" (toggle_price)' in out, out  # its name
    assert '[4] checkbox "Change" (toggle_sale)' in out, out  # no name: its id
    assert '[6] checkbox "Change" (Tax Class)' in out, out  # a generated id: the row header
    assert '[5] textbox "" (Tax Class) (disabled)' in out, out
    assert "20 of 42 shown" in out, out  # `find change`: every box and nothing else
    # Over the whole list (each "more" is its next 20), each of the 42 boxes has a hint of its own.
    hints = {line.split("(")[1] for line in out.splitlines() if 'checkbox "Change" (' in line}
    assert len(hints) == 42, out
    assert '[85] button "Check"\n' in out, out  # a name nothing shares gets no hint


def test_disabled_input_is_listed_refuses_and_is_filled_once_its_box_is_ticked(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    # Issue #133: the inputs the boxes enable were not listed, so the task stopped.
    code, out = _session(
        f"{base_url}/bulk", data_dir,
        "fill 1 9.99",  # refused: disabled, and the row's box is named
        "2", "y",  # tick the row's box
        "fill 1 9.99",
        "85", "y", "done", "n", "n",
    )
    assert code == 0, out
    assert '[1] textbox "" (price) (disabled)' in out, out
    refusal = next(line for line in out.splitlines() if "is disabled" in line)
    assert 'textbox "" (price) is disabled' in refusal, out
    assert '[2] checkbox "Change" (toggle_price)' in refusal and "likely" in refusal, out
    # Once ticked, the same number is the enabled input; the other rows stay disabled.
    assert '[1] textbox "" (price)\n' in out, out
    assert '[3] textbox "" (sale) (disabled)' in out, out
    assert _Site.queries == ["9.99"], out  # the refused fill typed nothing; the second did


def test_label_replaced_by_an_aria_label_is_the_hint_and_an_aria_disabled_box_no_enabler(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    code, out = _session(f"{base_url}/labels", data_dir, "fill 3 x", "quit")
    assert code == 0, out
    # The control's own label is not in its accessible name, so it tells it apart.
    assert '[1] textbox "Size" (Width)' in out and '[2] textbox "Size" (Height)' in out, out
    refusal = next(line for line in out.splitlines() if "is disabled" in line)
    assert 'textbox "Locked" is disabled' in refusal, out
    assert "Unlock" not in refusal and "likely" not in refusal, out  # it is disabled too


def test_disabled_control_is_refused_when_its_enabler_cannot_be_looked_up(
    base_url: str, data_dir: Path, chromium: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from site2cli.discovery import interactive

    ask = interactive.ask_nodes

    async def failing(page: object, nodes: list, function: str, *, element: bool = False) -> list:
        if element:
            raise RuntimeError("no CDP session")
        return await ask(page, nodes, function)

    monkeypatch.setattr(interactive, "ask_nodes", failing)
    code, out = _session(f"{base_url}/bulk", data_dir, "fill 1 9.99", "1", "quit")
    assert code == 0, out
    # Both the fill and the click are refused, without a suggestion; nothing was tried.
    assert out.count('textbox "" (price) is disabled.') == 2, out
    assert "likely" not in out and "TimeoutError" not in out and "Click it?" not in out, out


def test_page_without_duplicates_or_disabled_controls_is_listed_as_before(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    code, out = _session(base_url, data_dir, "quit")
    assert code == 0, out
    listed = [line.strip() for line in out.splitlines() if line.lstrip().startswith("[")]
    assert listed == [
        '[1] button "Load items"', '[2] textbox "Query"', '[3] button "Search"',
        '[4] textbox "Note"', '[5] button "Send"', '[6] textbox "PIN"', '[7] button "Log in"',
        '[8] textbox "Code"', '[9] button "Enter"', '[10] button "Slow"',
    ], out


def _listed(out: str) -> list[str]:
    return [line.strip() for line in out.splitlines() if line.lstrip().startswith("[")]


def test_list_shows_the_state_of_controls_and_never_a_secret_value(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    # Issue #133: the list did not say which boxes were ticked or what a box held.
    long = "a comment that is longer than forty characters in all"
    code, out = _session(
        f"{base_url}/state", data_dir,
        "1", "y", f"fill 6 {long}", "fill 7 short", "fill 9 typed-Pw-123",
        "select 11 Pending", "12", "y", "list", "find shipped", "quit",
    )
    assert code == 0, out
    lists = out.split("State  http")
    assert _listed(lists[1])[:12] == [
        '[1] checkbox "Row 1" [ ]', '[2] checkbox "Row 2" [x]', '[3] checkbox "All rows" [-]',
        '[4] radio "Asc" [x]', '[5] radio "Desc" [ ]',
        '[6] textbox "Comment"', '[7] textbox "Notes"', '[8] spinbutton "Qty" = "3"',
        '[9] textbox "PIN" = (hidden)', '[10] textbox "Key" = (hidden)',
        '[11] combobox "Status" = "Shipped"', '[12] button "Filters" (collapsed)',
    ], out
    assert _listed(lists[-1])[:12] == [
        '[1] checkbox "Row 1" [x]', '[2] checkbox "Row 2" [x]', '[3] checkbox "All rows" [-]',
        '[4] radio "Asc" [x]', '[5] radio "Desc" [ ]',
        f'[6] textbox "Comment" = "{long[:40]}…"', '[7] textbox "Notes" = "short"',
        '[8] spinbutton "Qty" = "3"',
        '[9] textbox "PIN" = (hidden)', '[10] textbox "Key" = (hidden)',
        '[11] combobox "Status" = "Pending"', '[12] button "Filters" (expanded)',
    ], out
    # A dropdown that takes typed text is a box too: its secret name hides its value.
    scope = {line for line in _listed(out) if line.startswith("[13]")}
    assert scope == {'[13] combobox "Scope" = (hidden)'}, out
    for secret in ("pin-Va1ue-77", "tok-Zz81-xy", "typed-Pw-123", "scope-Qq42-zz"):
        assert secret not in out
    # `find` matches what is listed: the option no longer chosen is not found.
    assert "(no elements)" in lists[-1]


def test_typed_secret_is_not_shown_cut_short_in_another_box(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    # Review of #143: the value was cut to 40 characters before the typed secret was
    # looked for, so its first 40 characters were listed.
    secret = "pw-" + "Zk7q" * 12
    code, out = _session(
        f"{base_url}/state", data_dir, f"fill 9 {secret}", f"fill 6 {secret}", "list", "quit"
    )
    assert code == 0, out
    assert '[6] textbox "Comment" = "********"' in out, out
    assert secret[:12] not in out


def test_value_listed_is_the_one_read_with_the_type_and_names(
    base_url: str, data_dir: Path, chromium: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Review of #143: the value came from the tree and the secret check from a later
    # read; a page that renamed and emptied the box in between had its old value listed.
    from site2cli.discovery import interactive

    real = interactive.ask_nodes

    async def late(page: object, nodes: list, function: str, **kwargs: object) -> list:
        if function is interactive._SECRET_JS:
            await page.evaluate(
                "() => { const k = document.querySelector('[name=api_token]');"
                " if (k) { k.value = ''; k.name = 'q'; } }"
            )
        return await real(page, nodes, function, **kwargs)

    monkeypatch.setattr(interactive, "ask_nodes", late)
    code, out = _session(f"{base_url}/state", data_dir, "quit")
    assert code == 0, out
    assert '[10] textbox "Key"' in _listed(out) and "tok-Zz81-xy" not in out, out
    assert '[8] spinbutton "Qty" = "3"' in out and '[11] combobox "Status" = "Shipped"' in out


def test_state_display_leaves_the_numbering_as_it_was(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    # The numbers and labels main gave for these fixtures, whatever state follows them.
    code, out = _session(f"{base_url}/toggles", data_dir, "quit")
    assert code == 0, out
    assert [line.split(" [")[0] for line in _listed(out)] == [
        '[1] checkbox "Active"', '[2] checkbox "Stop"', '[3] checkbox "Lone"', '[4] button "Save"',
    ], out
    assert '[1] checkbox "Active" [ ]' in out and '[2] checkbox "Stop" [x]' in out
    code, out = _session(f"{base_url}/product", data_dir, "quit")
    assert [line.split(" (options")[0] for line in _listed(out)] == [
        '[1] listbox "Websites"', '[2] listbox "Groups"', '[3] button "Save"',
    ], out


def test_prompt_is_read_on_a_daemon_thread() -> None:
    from rich.console import Console

    from site2cli.discovery.interactive import InteractiveSession

    seen: list[bool] = []

    def read(prompt: str) -> str:
        seen.append(threading.current_thread().daemon)
        return "ok"

    session = InteractiveSession(None, "http://x/", read, Console())  # type: ignore[arg-type]
    assert asyncio.run(session._ask("? ")) == "ok" and seen == [True]


def test_missing_commands_file_is_a_usage_error(data_dir: Path) -> None:
    args = ["discover", "http://127.0.0.1:1/", "--interactive", "--commands", "/nonexistent/c"]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 2 and "Traceback" not in result.output
    assert result.exception is None or isinstance(result.exception, SystemExit)


def test_non_tty_without_commands_fails_fast(base_url: str) -> None:
    result = CliRunner().invoke(app, ["discover", base_url, "--interactive"])
    assert result.exit_code == 2
    assert "stdin is not a terminal" in result.output and "--commands FILE" in result.output


@pytest.mark.parametrize(
    ("extra", "why"),
    [
        (["--replay", "t.json"], "--replay reads a saved trace"),
        (["--table", "auto"], "--table fetches the page over HTTP"),
        (["--action", "search"], "--action hands the page to the LLM"),
        (["--session", "s"], "--session captures inside the daemon"),
        (["http://127.0.0.1:1/other"], "it starts from one URL"),
    ],
)
def test_refused_combinations(data_dir: Path, extra: list[str], why: str) -> None:
    script = data_dir / "c.txt"
    script.write_text("quit\n")
    args = ["discover", "http://127.0.0.1:1/", "--interactive", "--commands", str(script), *extra]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 2 and why in result.output
    assert _registry().get_site("127.0.0.1:1") is None
