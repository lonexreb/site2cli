"""A workflow saved by `discover --interactive` runs on another record (issue #138).

The fixture is a shop admin's product page as a script builds it: the inputs get
a new id on every load, and Save first checks the form by fetch and only then
posts it, after a pause the test controls.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import shutil
import tempfile
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

import pytest
from typer.testing import CliRunner

from site2cli.cli import app
from site2cli.config import extra_headers, get_config, reset_config
from site2cli.models import (
    EndpointInfo,
    OrchestrationPipeline,
    OrchestrationStep,
    ParameterInfo,
    RecordedWorkflow,
    SiteAction,
    SiteEntry,
    Tier,
    WorkflowStep,
)
from site2cli.orchestration.orchestrator import Orchestrator
from site2cli.registry import SiteRegistry, site_key
from site2cli.router import Router
from site2cli.tiers import cached_workflow
from site2cli.tiers.cached_workflow import load_workflow, save_workflow
from site2cli.tiers.direct_api import DirectAPIExecutor
from site2cli.tiers.step_cache import StepTrace

EDIT = """<html><head><title>Product</title></head><body><div id="root"></div>
<button id="save-button" type="button">Save</button><script>
const rec = %s;
const rid = () => 'F0O' + Array.from({length: 3},
  () => String.fromCharCode(65 + Math.floor(Math.random() * 26))).join('') + '8T';
const form = document.createElement('form');
form.method = 'post';
form.action = `/admin/product/save/id/${rec.id}/set/${rec.set}/back/edit` + rec.key;
for (const [field, label] of [['name', 'Name'], ['price', 'Price']]) {
  const input = document.createElement('input');
  input.id = rid(); input.name = `product[${field}]`; input.value = rec[field];
  input.setAttribute('aria-label', label);
  form.appendChild(input);
}
document.getElementById('root').appendChild(form);
fetch('/api/attributes');
document.getElementById('save-button').onclick = async () => {
  const body = new URLSearchParams(new FormData(form));
  const answer = await fetch(`/admin/product/validate/id/${rec.id}/set/${rec.set}/`,
    {method: 'POST', body});
  if ((await answer.json()).error) { document.title = 'Invalid'; return; }
  setTimeout(() => form.submit(), rec.pause);
};
</script></body></html>"""

# A switch as a shop admin draws it: a checkbox nothing can hit, under its label.
RULE = """<html><head><title>Rule</title><style>
.sw { position: relative; display: block; height: 30px; }
.sw label { position: relative; display: inline-block; width: 60px; height: 24px;
  background: #ccc; }
.sw input { position: absolute; opacity: 0; width: 60px; height: 24px; margin: 0;
  clip: rect(0, 0, 0, 0); overflow: hidden; }
</style></head><body><form action="/admin/rule/save/id/%s" method="post">
<div class="sw"><input type="checkbox" id="T7K3B" name="rule[active]" value="1"
  aria-label="Active"%s><label for="T7K3B"></label></div>
<button type="submit">Save</button></form>
<script>fetch('/api/attributes');</script></body></html>"""

# A button whose script leaves the page well after the network has gone quiet.
LATE = """<html><head><title>Late</title></head><body>
<input name="note" aria-label="Note"><button %s>Archive</button>
<script>fetch('/api/attributes');</script></body></html>"""
LATE_CLICK = "onclick=\"setTimeout(() => { location.href = '/late/done/id/7/'; }, 900)\""

# Two script buttons on one page: only the second sends the form.
BOTH = """<html><head><title>Both</title></head><body>
<button onclick="window.ready = true">Prepare</button>
<button onclick="fetch('/both/save', {method: 'POST',
  body: new URLSearchParams({a: '1'})})">Send</button>
<script>fetch('/api/attributes');</script></body></html>"""

# A Save that sends JSON by fetch (issue #127); an empty title is never sent.
ITEM = """<html><head><title>Item</title></head><body>
<input name="title" aria-label="Title" value="%s"><button id="save" type="button">Save</button>
<script>fetch('/api/attributes');
document.getElementById('save').onclick = async () => {
  const title = document.querySelector('input').value;
  for (let n = 0; title && n < %s; n++) await fetch('/admin/item/save/id/%s', {method: 'PUT',
    headers: {'Content-Type': 'application/json'}, body: JSON.stringify({title})});
};
</script></body></html>"""

# A box and its Save, and a switch that saves itself when it changes.
AUTO = """<html><head><title>Auto</title></head><body>
<form method="post" action="/auto/save/id/%s"><input name="title" aria-label="Title" value="T">
<button type="submit">Save</button></form>
<input type="checkbox" name="on" aria-label="On"
  onchange="fetch('/auto/toggle/id/%s', {method: 'POST', body: new URLSearchParams({on: '1'})})">
</body></html>"""

# A Save whose form is posted 2 s after the click.
SLOW = """<html><head><title>Slow</title></head><body>
<form method="post" action="/slow/save/id/7/"><input name="note" aria-label="Note" value="a">
</form><button type="button"
  onclick="setTimeout(() => document.forms[0].submit(), 2000)">Save</button>
<script>fetch('/api/attributes');</script></body></html>"""

# Two boxes share a name and have generated ids; the third has nothing a replay could use.
TWINS = """<html><body>
<input id="A1B2C3" name="qty" aria-label="First quantity">
<input id="D4E5F6" name="qty" aria-label="Second quantity">
<div><div><div><div><div><input id="G7H8J9"><input id="K1L2M3"></div></div></div></div></div>
</body></html>"""


class _Shop(BaseHTTPRequestHandler):
    products: dict[str, dict[str, str]] = {}
    rules: dict[str, bool] = {}
    saves: list[str] = []
    validations: list[str] = []
    pause = 100  # ms between the answered check and the form POST
    keyed = False  # the form's action ends in a key that is new on every load
    items: dict[str, str] = {}
    put_answer: tuple[int, str] = (200, "{}")
    put_later: list[tuple[int, str]] = []  # the answers to the PUTs after the first
    puts = 1  # PUTs one click on Save sends

    def _send(self, body: str, kind: str = "text/html") -> None:
        data = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802
        parts = self.path.split("/")
        if self.path == "/twins":
            self._send(TWINS)
        elif self.path == "/api/attributes":
            self._send(json.dumps({"attributes": [{"code": "price"}]}), "application/json")
        elif self.path == "/both":
            self._send(BOTH)
        elif self.path.startswith("/admin/item/edit/id/"):
            self._send(ITEM % (self.items[parts[5]], type(self).puts, parts[5]))
        elif self.path.startswith("/auto/"):
            self._send(AUTO % (parts[2], parts[2]))
        elif self.path.startswith("/slow/"):
            self._send(SLOW)
        elif self.path.startswith("/late/"):
            self._send(LATE % (LATE_CLICK if parts[2] == "id" else ""))
        elif self.path.startswith("/admin/rule/edit/id/"):
            self._send(RULE % (parts[5], " checked" * self.rules[parts[5]]))
        elif self.path.startswith("/admin/product/edit/id/") and parts[5] in self.products:
            key = f"/key/{secrets.token_hex(16)}/" if type(self).keyed else ""
            record = {"id": parts[5], "pause": type(self).pause, "key": key}
            record.update(self.products[parts[5]])
            self._send(EDIT % json.dumps(record))
        else:
            self._send("<html><body>Shop</body></html>")

    def do_POST(self) -> None:  # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        fields = {k: v[0] for k, v in parse_qs(body, keep_blank_values=True).items()}
        parts = self.path.split("/")
        if self.path == "/both/save":
            type(self).saves.append("both")
            self._send("{}", "text/json")
            return
        if parts[1] == "auto":
            type(self).saves.append(f"auto {parts[2]}")
            self._send("{}", "text/json")
            return
        if parts[1] == "slow":
            type(self).saves.append("slow")
            self._send("<html><body>Saved</body></html>")
            return
        if parts[3] == "validate":
            type(self).validations.append(parts[5])
            price = fields.get("product[price]", "")
            self._send(json.dumps({"error": not price.replace(".", "").isdigit()}), "text/json")
            return
        if parts[2] == "rule":
            self.rules[parts[5]] = "rule[active]" in fields
            type(self).saves.append(parts[5])
            self.send_response(302)
            self.send_header("Location", f"/admin/rule/edit/id/{parts[5]}/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        record = self.products[parts[5]]
        record["name"], record["price"] = fields["product[name]"], fields["product[price]"]
        type(self).saves.append(parts[5])
        self.send_response(302)
        self.send_header("Location", f"/admin/product/edit/id/{parts[5]}/set/{parts[7]}/back/edit/")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_PUT(self) -> None:  # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        status, answer = type(self).put_answer
        if "put" in self.saves and self.put_later:
            status, answer = type(self).put_later.pop(0)
        if answer == "never ends":
            # The headers and the start of a body that does not finish in time.
            type(self).saves.append("put")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "100")
            self.end_headers()
            self.wfile.write(b'{"err')
            self.wfile.flush()
            time.sleep(6)
            return
        if status == 200 and "error" not in answer:
            self.items[self.path.split("/")[-1]] = json.loads(body)["title"]
        type(self).saves.append("put")
        data = answer.encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def base_url() -> Iterator[str]:
    _Shop.products = {
        "237": {"set": "9", "name": "Sweatshirt", "price": "60.00"},
        "872": {"set": "10", "name": "Yoga Pant", "price": "45.00"},
    }
    _Shop.rules = {"3": False, "4": True, "5": False}
    _Shop.saves, _Shop.validations, _Shop.pause, _Shop.keyed = [], [], 100, False
    _Shop.items, _Shop.put_answer = {"7": "Old", "8": "Other"}, (200, "{}")
    _Shop.put_later, _Shop.puts = [], 1
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Shop)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


@pytest.fixture(autouse=True)
def data_dir(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    path = Path(tempfile.mkdtemp(prefix="s2c"))
    monkeypatch.setenv("XDG_DATA_HOME", str(path))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)  # nothing here uses an LLM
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


def _registry() -> SiteRegistry:
    return SiteRegistry(get_config().db_path)


def _record(base_url: str, data_dir: Path) -> tuple[RecordedWorkflow, str]:
    """A person sets product 237's price and saves; the steps are kept as `set_price`."""
    script = data_dir / "commands.txt"
    # [1] Name, [2] Price, [3] Save. Then: no write action, the workflow's name, save it.
    script.write_text("fill 2 62.10\n3\ny\ndone\nn\nset_price\ny\n")
    url = f"{base_url}/admin/product/edit/id/237/"
    result = CliRunner().invoke(
        app, ["discover", url, "--interactive", "--commands", str(script), "--no-enhance"]
    )
    assert result.exit_code == 0, result.output
    assert _Shop.saves == ["237"] and _Shop.products["237"]["price"] == "62.10", result.output
    files = list(get_config().workflows_dir.glob("*.json"))
    assert len(files) == 1, result.output
    return load_workflow(files[0]), result.output


def _saved_by_hand(
    base_url: str,
    *,
    expect: bool = True,
    may_write: bool = True,
    step_write: bool | None = None,
    record: str = "{id}",
    price: str = "62.10",
) -> str:
    """The workflow as a fixed session saves it, registered without a browser."""
    click = WorkflowStep(
        action="click",
        selector="#save-button",
        may_write=may_write if step_write is None else step_write,
    )
    if expect:
        click.expect = "POST /admin/product/save/id/{id}/set/{}/back/edit"
    workflow = RecordedWorkflow(
        id="wf-set-price",
        site_domain=site_key(base_url),
        action_name="set_price",
        steps=[
            WorkflowStep(
                action="navigate", value=f"{base_url}/admin/product/edit/id/{record}/"
            ),
            WorkflowStep(
                action="fill",
                selector='input[name="product[price]"]',
                value="{price}",
                parameterized=True,
            ),
            click,
        ],
        parameters=[
            ParameterInfo(name="id", location="body", example="237", required=may_write),
            ParameterInfo(name="price", location="body", example=price, required=may_write),
        ][record != "{id}" :],
        may_write=may_write,
    )
    save_workflow(workflow, get_config().workflows_dir)
    action = SiteAction(name="set_price", tier=Tier.WORKFLOW, workflow_id=workflow.id)
    site = workflow.site_domain
    _registry().add_site(SiteEntry(domain=site, base_url=base_url, actions=[action]))
    return site


def _run(site: str, params: dict, **options: bool) -> dict:
    return asyncio.run(Router(_registry()).execute(site, "set_price", params, **options))


def _no_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    def opened(*args: object, **kwargs: object) -> None:
        raise AssertionError("a browser was opened")

    monkeypatch.setattr("site2cli.browser.context.create_browser_context", opened)


# --- 1. selectors ---------------------------------------------------------------


def test_saved_fill_uses_the_name_not_the_per_load_id(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    workflow, out = _record(base_url, data_dir)
    fill, click = workflow.steps[1], workflow.steps[2]
    assert fill.selector == 'input[name="product[price]"]', out
    assert click.selector == "#save-button"  # an id written by hand is still used


def test_selector_that_is_not_unique_falls_back_and_none_refuses_the_step(
    base_url: str, chromium: None
) -> None:
    async def inspect() -> tuple[StepTrace, list[list[str]]]:
        from playwright.async_api import async_playwright

        trace, kinds = StepTrace(), []
        async with async_playwright() as pw:
            browser = await pw.chromium.launch()
            page = await browser.new_page()
            await page.goto(base_url + "/twins")
            for box in ("#A1B2C3", "#G7H8J9"):
                info = await trace.inspect(page.locator(box))
                kinds.append([c["kind"] for c in info["candidates"]])
                trace.add("fill", info=info, value="3", description=box, resolve=True)
            await browser.close()
        return trace, kinds

    trace, kinds = asyncio.run(inspect())
    # Neither the generated id nor the shared name: the label is the first unique one.
    assert kinds == [["label", "path"], []]
    assert [step.selector for step in trace.steps] == ['input[aria-label="First quantity"]']
    assert "no stable selector" in trace.problems[0]


# --- 2. parameters --------------------------------------------------------------


def test_typed_value_and_record_id_are_saved_as_arguments(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    workflow, out = _record(base_url, data_dir)
    assert workflow.steps[0].value == base_url + "/admin/product/edit/id/{id}/"
    assert (workflow.steps[1].value, workflow.steps[1].parameterized) == ("{price}", True)
    assert [(p.name, p.example, p.required) for p in workflow.parameters] == [
        ("id", "237", True),  # required: the steps write
        ("price", "62.10", True),
    ]
    assert "each required" in out
    assert "set_price id=<value> price=<value> --submit" in out.replace("\n", "")
    assert "id=237, price=62.10" in out


def test_unknown_argument_is_rejected_and_the_output_names_what_was_used(
    base_url: str, monkeypatch: pytest.MonkeyPatch, chromium: None
) -> None:
    site = _saved_by_hand(base_url)
    with monkeypatch.context() as patched:
        _no_browser(patched)
        refused = _run(site, {"id": "872", "cost": "51.00"}, confirm_submit=True)
    assert refused["invalid_arguments"] and "Unknown argument(s): cost" in refused["error"]
    assert refused["known_arguments"] == ["id", "price"] and _Shop.validations == []

    result = _run(site, {"id": "872", "price": "51.00"}, confirm_submit=True)
    assert result["arguments"] == {"id": "872", "price": "51.00"}, result
    assert _Shop.products["872"] == {"set": "10", "name": "Yoga Pant", "price": "51.00"}
    assert _Shop.products["237"]["price"] == "60.00"

    assert _Shop.saves == ["872"]


def test_write_needs_every_argument_and_a_read_keeps_the_session_values(
    base_url: str, monkeypatch: pytest.MonkeyPatch, chromium: None
) -> None:
    # On the real admin `set_price id=872 --submit` wrote the recording's 62.10 to 872.
    site = _saved_by_hand(base_url)
    with monkeypatch.context() as patched:
        _no_browser(patched)
        refused = _run(site, {"id": "872"}, confirm_submit=True)
        nothing = _run(site, {}, confirm_submit=True)
    assert refused["invalid_arguments"] and refused["dispatched"] is False
    assert "Missing argument(s): price (for example 62.10, the recording's value)" in (
        refused["error"]
    )
    assert "id (for example 237" in nothing["error"] and "price (for example" in nothing["error"]
    assert _Shop.validations == [] and _Shop.products["872"]["price"] == "45.00"

    # Steps that only read (here: marked so) still fall back on the session's values.
    _saved_by_hand(base_url, may_write=False)
    read = _run(site, {"id": "872"})
    assert read["arguments"] == {"id": "872", "price": "62.10"}, read
    assert "submitted" not in read and "evidence" not in read


def test_slot_without_a_value_is_missing_not_typed_literally(
    base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A workflow edited by hand: slots in the steps, no parameters declared.
    site = _saved_by_hand(base_url)
    path = get_config().workflows_dir / "wf-set-price.json"
    workflow = load_workflow(path)
    workflow.parameters = []
    save_workflow(workflow, get_config().workflows_dir)
    _no_browser(monkeypatch)
    refused = _run(site, {"id": "872"}, confirm_submit=True)
    assert "Missing argument(s): price" in refused["error"] and refused["invalid_arguments"]


# --- 3. no success without the save ---------------------------------------------


def test_replay_waits_for_the_save_the_session_saw(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    workflow, out = _record(base_url, data_dir)
    # The save's own path, the record as an argument, the attribute set as "any".
    assert workflow.steps[2].expect == "POST /admin/product/save/id/{id}/set/{}/back/edit", out
    _Shop.pause = 1500  # the form is posted well after the network went quiet

    result = _run(site_key(base_url), {"id": "872", "price": "51.00"}, confirm_submit=True)

    assert result["results"][2]["saw"] == "POST /admin/product/save/id/872/set/10/back/edit"
    # The keys a captured form action answers with, and what the success rests on.
    assert (result["outcome"], result["submitted"]) == ("success", True), result
    assert "POST /admin/product/save/id/872/set/10/back/edit (302)" in result["evidence"]
    assert "not read back" in result["evidence"]
    # The page the save landed on, not the one the click was made on.
    assert result["final_page"]["url"].endswith("/admin/product/edit/id/872/set/10/back/edit/")
    assert _Shop.saves == ["237", "872"] and _Shop.products["872"]["price"] == "51.00"
    assert _Shop.products["872"]["name"] == "Yoga Pant"  # one field changed, on that record


def test_click_without_its_save_fails_and_is_not_retried(
    base_url: str, monkeypatch: pytest.MonkeyPatch, chromium: None
) -> None:
    site = _saved_by_hand(base_url)
    monkeypatch.setattr(cached_workflow, "SAVE_WAIT_MS", 2000)

    # The page's own check refuses the value, so it never posts the form.
    result = _run(site, {"id": "872", "price": "free"}, confirm_submit=True)

    assert _Shop.validations == ["872"] and _Shop.saves == []
    assert result["outcome"] == "failed" and result["requires_review"] is True, result
    assert result["results"][2]["success"] is False
    assert "POST /admin/product/save/id/872/set/{}/back/edit" in result["error"]
    assert "fallbacks" not in result  # one attempt: no other tier, no second click


def test_expected_save_that_never_comes_fails_whatever_the_step_flag_says(
    base_url: str, monkeypatch: pytest.MonkeyPatch, chromium: None
) -> None:
    # Edited by hand: the workflow may write, the click's own flag was left off.
    site = _saved_by_hand(base_url, step_write=False)
    monkeypatch.setattr(cached_workflow, "SAVE_WAIT_MS", 2000)
    result = _run(site, {"id": "872", "price": "free"}, confirm_submit=True)
    assert _Shop.saves == [] and result["outcome"] == "failed", result
    assert result["requires_review"] is True


def test_per_session_key_in_the_save_path_is_not_expected_literally(
    base_url: str, data_dir: Path, monkeypatch: pytest.MonkeyPatch, chromium: None
) -> None:
    _Shop.keyed = True
    workflow, out = _record(base_url, data_dir)
    assert workflow.steps[2].expect == (
        "POST /admin/product/save/id/{id}/set/{}/back/edit/key/{}/"
    ), out
    monkeypatch.setattr(cached_workflow, "SAVE_WAIT_MS", 3000)
    result = _run(site_key(base_url), {"id": "872", "price": "51.00"}, confirm_submit=True)
    assert result["outcome"] == "success" and _Shop.products["872"]["price"] == "51.00", result


def test_navigation_that_starts_after_the_step_was_reported_is_still_expected(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    script = data_dir / "commands.txt"
    # [1] Note, [2] Archive: the page leaves 0.9 s after the click, while the
    # person goes on typing; nothing is posted.
    typing = "".join(f"fill 1 note{n}\n" for n in range(12))
    script.write_text(f"2\ny\n{typing}done\narchive\ny\n")
    done = CliRunner().invoke(
        app,
        ["discover", f"{base_url}/late/id/7/", "--interactive", "--commands", str(script),
         "--no-enhance"],
    )
    assert done.exit_code == 0, done.output
    workflow = load_workflow(next(get_config().workflows_dir.glob("*.json")))
    click = next(step for step in workflow.steps if step.action == "click")
    assert click.expect == "GET /late/done/id/{id}/", done.output


@pytest.mark.parametrize("answer", ["n", "y"])
def test_post_that_either_of_two_clicks_could_have_sent_is_asked_about_not_guessed(
    base_url: str, data_dir: Path, chromium: None, answer: str
) -> None:
    script = data_dir / "commands.txt"
    # [1] Prepare, [2] Send, both script buttons on one page; no write action;
    # the workflow's name; save it; then: was the POST sent by Send?
    script.write_text(f"1\ny\n2\ny\ndone\nn\nboth\ny\n{answer}\n")
    done = CliRunner().invoke(
        app, ["discover", f"{base_url}/both", "--interactive", "--commands", str(script),
              "--no-enhance"],
    )
    assert done.exit_code == 0 and _Shop.saves == ["both"], done.output
    flat = " ".join(done.output.split())
    assert 'Was it sent by button "Send"' in flat, done.output
    files = list(get_config().workflows_dir.glob("*.json"))
    if answer == "n":
        assert files == [] and "Steps not saved as a workflow" in flat, done.output
        assert "could have been sent by" in flat
    else:
        steps = load_workflow(files[0]).steps
        assert [step.expect for step in steps] == [None, None, "POST /both/save"]


def test_empty_default_and_empty_argument_are_values(
    base_url: str, chromium: None
) -> None:
    # A read keeps a declared default even when it is the empty string.
    site = _saved_by_hand(base_url, expect=False, may_write=False, price="")
    read = _run(site, {"id": "872"})
    assert read.get("arguments") == {"id": "872", "price": ""}, read
    # A write must be given every argument, and "" is one.
    _saved_by_hand(base_url, expect=False)
    wrote = _run(site, {"id": "872", "price": ""}, confirm_submit=True)
    assert wrote.get("arguments") == {"id": "872", "price": ""}, wrote


def test_argument_named_only_in_the_expected_request_is_accepted_and_checked(
    base_url: str, monkeypatch: pytest.MonkeyPatch, chromium: None
) -> None:
    # Edited by hand: the record is fixed in the URL, "{id}" is only in `expect`.
    site = _saved_by_hand(base_url, record="872")
    with monkeypatch.context() as patched:
        _no_browser(patched)
        assert "Missing argument(s): id" in _run(site, {"price": "5.00"}, confirm_submit=True)[
            "error"
        ]
    result = _run(site, {"id": "872", "price": "5.00"}, confirm_submit=True)
    assert result["outcome"] == "success" and _Shop.products["872"]["price"] == "5.00", result
    # The matcher uses it: a save for another record than the one named is not the save.
    monkeypatch.setattr(cached_workflow, "SAVE_WAIT_MS", 2000)
    other = _run(site, {"id": "237", "price": "6.00"}, confirm_submit=True)
    assert other["outcome"] == "failed" and other["requires_review"], other


# --- 4. one write rule ----------------------------------------------------------


def test_workflow_that_may_write_runs_only_with_submit(
    base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = _saved_by_hand(base_url)
    _no_browser(monkeypatch)

    # The MCP server and `serve` call the router exactly like this.
    refused = _run(site, {"id": "872", "price": "51.00"})
    assert refused["confirmation_required"] and "--submit" in refused["error"]
    assert "invalid_arguments" not in refused  # the arguments were fine: a go-ahead is missing
    # Key for key what a captured form action answers without --submit.
    form = EndpointInfo(method="POST", path_pattern="/save", html_form_submit={})
    entry = SiteEntry(domain=site, base_url=base_url)
    as_form = asyncio.run(DirectAPIExecutor().execute(entry, form, {}))
    assert {**refused, "error": ""} == {**as_form, "error": ""}

    # A pipeline step goes through the same router and is refused the same way.
    step = OrchestrationStep(
        step_id="s", domain=site, action="set_price", params={"price": "51.00"}, retries=2
    )
    piped = asyncio.run(
        Orchestrator(Router(_registry())).execute(
            OrchestrationPipeline(id="p", name="p", steps=[step])
        )
    )
    assert not piped.success and "--submit" in piped.step_results[0].error

    cli = CliRunner().invoke(app, ["run", site, "set_price", "price=51.00"])
    assert cli.exit_code == 1 and "--submit" in cli.output
    assert _Shop.validations == [] and _Shop.saves == []


def test_submit_flag_reaches_a_workflow_and_a_read_only_one_needs_none(
    base_url: str, chromium: None
) -> None:
    site = _saved_by_hand(base_url)
    cli = CliRunner().invoke(app, ["run", site, "set_price", "id=872", "price=7.50", "--submit"])
    assert cli.exit_code == 0, cli.output
    assert _Shop.products["872"]["price"] == "7.50"

    # Steps that only read (here: marked so) replay as before, with no flag.
    _saved_by_hand(base_url, may_write=False)
    assert "outcome" not in _run(site, {"id": "237", "price": "1.00"})
    assert _Shop.saves == ["872", "237"]


# --- switches ---------------------------------------------------------------------


def test_switch_is_saved_as_a_state_and_a_replay_does_not_flip_one_already_there(
    base_url: str, data_dir: Path, monkeypatch: pytest.MonkeyPatch, chromium: None
) -> None:
    script = data_dir / "commands.txt"
    # [1] Active (toggled through its label), [2] Save; no write action; name; save it.
    script.write_text("1\ny\n2\ny\ndone\nn\nenable_rule\ny\n")
    url = f"{base_url}/admin/rule/edit/id/3/"
    done = CliRunner().invoke(
        app, ["discover", url, "--interactive", "--commands", str(script), "--no-enhance"]
    )
    assert done.exit_code == 0 and "Clicked its label" in done.output, done.output
    assert _Shop.rules["3"] is True
    workflow = load_workflow(next(get_config().workflows_dir.glob("*.json")))
    switch = workflow.steps[1]
    assert (switch.action, switch.selector, switch.value) == (
        "check", 'input[name="rule[active]"]', "{active}",
    ), done.output
    assert [(p.name, p.param_type, p.example) for p in workflow.parameters] == [
        ("id", "string", "3"),
        ("active", "boolean", "true"),
    ]

    def run(**params: str) -> dict:
        router = Router(_registry())
        return asyncio.run(
            router.execute(site_key(base_url), "enable_rule", params, confirm_submit=True)
        )

    # Rule 4 is already on: its switch is left alone, and Save is not clicked.
    kept = run(id="4", active="true")
    assert kept["results"][1] == {
        "step": 1, "action": "check", "success": True, "checked": True, "changed": False,
    }, kept
    assert _Shop.rules == {"3": True, "4": True, "5": False} and _Shop.saves == ["3"]
    assert (kept["outcome"], kept["submitted"]) == ("success", False), kept
    assert "already had the requested values" in kept["evidence"]
    # Rule 5 is off: toggled, through the label as in the session, and saved.
    assert run(id="5", active="on")["results"][1]["changed"] is True
    assert _Shop.rules["5"] is True
    assert run(id="5", active="false")["results"][1]["changed"] is True
    assert _Shop.rules["5"] is False

    _no_browser(monkeypatch)
    assert "Give true or false for: active" in run(id="4", active="maybe")["error"]


# --- issue #127 leftovers ---------------------------------------------------------


def _two_values(base_url: str) -> str:
    """`set_price` with a second value step: the name is filled before the price."""
    site = _saved_by_hand(base_url)
    workflow = load_workflow(get_config().workflows_dir / "wf-set-price.json")
    name = WorkflowStep(
        action="fill", selector='input[name="product[name]"]', value="{name}", parameterized=True
    )
    workflow.steps.insert(1, name)
    workflow.parameters.append(ParameterInfo(name="name", location="body", required=True))
    save_workflow(workflow, get_config().workflows_dir)
    return site


def test_run_that_changes_no_value_does_not_click_save(base_url: str, chromium: None) -> None:
    site = _two_values(base_url)
    same = _run(site, {"id": "872", "name": "Yoga Pant", "price": "45.00"}, confirm_submit=True)
    # Not even the page's own check before the save was sent.
    assert _Shop.saves == [] and _Shop.validations == [], same
    assert (same["outcome"], same["submitted"]) == ("success", False), same
    assert "already had the requested values" in same["evidence"]
    assert "nothing was sent" in same["evidence"]
    assert [r.get("changed") for r in same["results"][1:3]] == [False, False]
    assert same["results"][3]["skipped"] and same["steps_executed"] == 4


def test_run_that_changes_one_of_two_values_still_saves(base_url: str, chromium: None) -> None:
    site = _two_values(base_url)
    one = _run(site, {"id": "872", "name": "Yoga Pant", "price": "46.00"}, confirm_submit=True)
    assert _Shop.saves == ["872"] and _Shop.products["872"]["price"] == "46.00", one
    assert (one["outcome"], one["submitted"]) == ("success", True), one
    assert [r.get("changed") for r in one["results"][1:3]] == [False, True]


def _rename(base_url: str, data_dir: Path) -> tuple[RecordedWorkflow, str]:
    """A person retitles item 7; its Save PUTs JSON by fetch."""
    script = data_dir / "commands.txt"
    # [1] Title, [2] Save. Then the workflow's name, and: save it.
    script.write_text("fill 1 New\n2\ny\ndone\nrename\ny\n")
    url = f"{base_url}/admin/item/edit/id/7/"
    done = CliRunner().invoke(
        app, ["discover", url, "--interactive", "--commands", str(script), "--no-enhance"]
    )
    assert done.exit_code == 0 and _Shop.items["7"] == "New", done.output
    return load_workflow(next(get_config().workflows_dir.glob("*.json"))), done.output


def _renamed(base_url: str, title: str) -> dict:
    router = Router(_registry())
    params = {"id": "8", "title": title}
    return asyncio.run(router.execute(site_key(base_url), "rename", params, confirm_submit=True))


def test_save_sent_as_json_is_expected_and_awaited(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    workflow, out = _rename(base_url, data_dir)
    assert workflow.steps[-1].expect == "PUT /admin/item/save/id/{id}", out
    assert "A replay fails unless it sees: PUT /admin/item/save/id/{id}" in " ".join(out.split())

    result = _renamed(base_url, "Newer")
    assert (result["outcome"], result["submitted"]) == ("success", True), result
    assert result["results"][-1]["saw"] == "PUT /admin/item/save/id/8"
    assert _Shop.items == {"7": "New", "8": "Newer"}


@pytest.mark.parametrize(
    ("answer", "title", "said"),
    [
        ((422, "{}"), "Newer", "answered with 422"),
        ((200, '{"error": true, "message": "Title taken"}'), "Newer", "Title taken"),
        ((200, "{}"), "", "was not followed"),  # the page sends nothing for an empty title
    ],
)
def test_json_save_that_is_refused_or_never_sent_fails(
    base_url: str,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    chromium: None,
    answer: tuple[int, str],
    title: str,
    said: str,
) -> None:
    workflow, out = _rename(base_url, data_dir)
    assert workflow.steps[-1].expect, out
    _Shop.put_answer = answer
    monkeypatch.setattr(cached_workflow, "SAVE_WAIT_MS", 2000)
    result = _renamed(base_url, title)
    assert result["outcome"] == "failed" and result["requires_review"] is True, result
    assert said in result["error"] and _Shop.items["8"] == "Other"
    assert "PUT /admin/item/save/id/8" in result["error"]


def test_save_that_starts_after_done_is_waited_for(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    script = data_dir / "commands.txt"
    # [1] Note, [2] Save: the form is posted 2 s after the click, `done` comes at
    # once. Then: no write action; the workflow's name; save it.
    script.write_text("2\ny\ndone\nn\nslow_save\ny\n")
    done = CliRunner().invoke(
        app,
        ["discover", f"{base_url}/slow/edit/id/7/", "--interactive", "--commands", str(script),
         "--no-enhance"],
    )
    flat = " ".join(done.output.split())
    assert done.exit_code == 0 and _Shop.saves == ["slow"], done.output
    assert "Register the captured form POST /slow/save/id/7/" in flat, done.output
    assert "waited for the page to become quiet" in flat
    workflow = load_workflow(next(get_config().workflows_dir.glob("*.json")))
    assert workflow.steps[-1].expect == "POST /slow/save/id/{id}/", done.output


def test_done_does_not_wait_when_the_confirmed_click_showed_its_effect(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    _, out = _record(base_url, data_dir)
    assert "waited for the page to become quiet" not in " ".join(out.split())


def test_second_matching_save_of_one_click_that_is_refused_fails(
    base_url: str, data_dir: Path, monkeypatch: pytest.MonkeyPatch, chromium: None
) -> None:
    _rename(base_url, data_dir)
    # One click now sends the save twice: the first is accepted, the second refused.
    _Shop.puts, _Shop.put_later, _Shop.saves = 2, [(422, "{}")], []
    monkeypatch.setattr(cached_workflow, "SAVE_WAIT_MS", 3000)
    result = _renamed(base_url, "Newer")
    assert _Shop.saves == ["put", "put"], result
    assert result["outcome"] == "failed" and result["requires_review"] is True, result
    assert "answered with 422" in result["error"]


def test_json_save_whose_answer_never_finishes_fails_within_the_wait(
    base_url: str, data_dir: Path, monkeypatch: pytest.MonkeyPatch, chromium: None
) -> None:
    _rename(base_url, data_dir)
    _Shop.put_answer = (200, "never ends")
    monkeypatch.setattr(cached_workflow, "SAVE_WAIT_MS", 2000)
    started = time.monotonic()
    result = _renamed(base_url, "Newer")
    assert result["outcome"] == "failed" and result["requires_review"] is True, result
    assert "did not finish" in result["error"] and time.monotonic() - started < 6


def test_skipped_save_followed_by_a_switch_that_saves_itself_is_not_nothing_sent(
    base_url: str, chromium: None
) -> None:
    site = site_key(base_url)
    workflow = RecordedWorkflow(
        id="wf-auto",
        site_domain=site,
        action_name="set_price",
        steps=[
            WorkflowStep(action="navigate", value=f"{base_url}/auto/{{id}}"),
            WorkflowStep(
                action="fill", selector='input[name="title"]', value="{title}", parameterized=True
            ),
            WorkflowStep(
                action="click",
                selector="button",
                may_write=True,
                expect="POST /auto/save/id/{id}",
            ),
            WorkflowStep(
                action="check",
                selector='input[name="on"]',
                value="{on}",
                parameterized=True,
                may_write=True,
                expect="POST /auto/toggle/id/{id}",
            ),
        ],
        parameters=[
            ParameterInfo(name=name, location="body", required=True)
            for name in ("id", "title", "on")
        ],
        may_write=True,
    )
    save_workflow(workflow, get_config().workflows_dir)
    action = SiteAction(name="set_price", tier=Tier.WORKFLOW, workflow_id=workflow.id)
    _registry().add_site(SiteEntry(domain=site, base_url=base_url, actions=[action]))

    result = _run(site, {"id": "5", "title": "T", "on": "true"}, confirm_submit=True)

    assert _Shop.saves == ["auto toggle"], result  # Save skipped, the switch sent its own
    assert (result["outcome"], result["submitted"]) == ("success", True), result
    assert "nothing was sent" not in result["evidence"] and "nothing_sent" not in result
    assert "POST /auto/toggle/id/5 (200)" in result["evidence"]
