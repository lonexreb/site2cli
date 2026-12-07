"""The accessibility tree is read from a real Chromium page and failures are visible (#101)."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import AsyncIterator
from unittest.mock import AsyncMock, MagicMock

import pytest

from site2cli.browser import a11y
from site2cli.browser.a11y import (
    A11yUnavailableError,
    extract_a11y_tree,
    format_a11y_for_llm,
    locator_for_node,
)

PAGE_HTML = """<html><head><title>Fixture</title></head><body>
<h1>Welcome</h1>
<div><div>
  <button id="first" onclick="window.clicked = 'first'">Save</button>
  <button id="second" onclick="window.clicked = 'second'">Save</button>
</div></div>
<a href="#docs">Docs</a>
<label for="name">Name</label><input id="name" type="text">
<label for="email">Email</label><input id="email" type="text" value="old@example.com">
<label><input type="checkbox" checked> Remember me</label>
<div id="banner">We use cookies <button onclick="window.accepted = true">Accept all</button></div>
</body></html>"""


@pytest.fixture
async def page() -> AsyncIterator[object]:
    async_api = pytest.importorskip("playwright.async_api")
    async with async_api.async_playwright() as pw:
        try:
            browser = await pw.chromium.launch()
        except Exception as exc:
            pytest.skip(f"Chromium not available: {type(exc).__name__}")
        page = await browser.new_page()
        await page.set_content(PAGE_HTML)
        yield page
        await browser.close()


@pytest.fixture(autouse=True)
def _fresh_warnings(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setattr(a11y, "_warned", set())
    caplog.set_level(logging.WARNING, logger="site2cli")


def _scripted_llm(monkeypatch: pytest.MonkeyPatch, replies: list[str]) -> MagicMock:
    anthropic = pytest.importorskip("anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    llm = MagicMock()
    llm.messages.create.side_effect = [
        SimpleNamespace(content=[SimpleNamespace(text=text)], usage=None) for text in replies
    ]
    monkeypatch.setattr(anthropic, "Anthropic", lambda **kw: llm)
    return llm


async def test_tree_has_roles_and_names_of_a_real_page(page: object) -> None:
    nodes = await extract_a11y_tree(page)
    found = {(n.role, n.name) for n in nodes}
    assert {
        ("heading", "Welcome"),
        ("button", "Save"),
        ("link", "Docs"),
        ("textbox", "Name"),
        ("textbox", "Email"),
        ("checkbox", "Remember me"),
    } <= found
    email = next(n for n in nodes if (n.role, n.name) == ("textbox", "Email"))
    assert email.value == "old@example.com"
    assert next(n for n in nodes if n.role == "checkbox").checked is True

    text = format_a11y_for_llm(nodes)
    assert '[@0] [button] "Save"' in text
    assert f'[@{email.index}] [textbox] "Email" value=old@example.com' in text
    assert text.count('"Save"') == 2  # a button's own text is not listed again under it


async def test_index_resolves_to_the_element_it_was_read_from(page: object) -> None:
    nodes = await extract_a11y_tree(page)
    saves = [n for n in nodes if (n.role, n.name) == ("button", "Save")]
    assert len(saves) == 2 and saves[0].index != saves[1].index
    # Same role and name: only the node identity tells them apart.
    await (await locator_for_node(page, saves[1])).click(timeout=2000)
    assert await page.evaluate("window.clicked") == "second"
    await (await locator_for_node(page, saves[0])).click(timeout=2000)
    assert await page.evaluate("window.clicked") == "first"


async def test_explorer_clicks_and_fills_by_index(
    page: object, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from site2cli.tiers.browser_explorer import BrowserExplorer

    nodes = await extract_a11y_tree(page)
    second_save = [n for n in nodes if n.name == "Save"][1].index
    email = next(n for n in nodes if (n.role, n.name) == ("textbox", "Email")).index
    llm = _scripted_llm(
        monkeypatch,
        [
            f'{{"action": "click_index", "index": {second_save}}}',
            f'{{"action": "fill_index", "index": {email}, "value": "new@example.com"}}',
            '{"action": "done", "result": {"ok": true}}',
        ],
    )

    result = await BrowserExplorer()._llm_driven_interaction(page, "save the form")

    assert result["outcome"] == "success", result
    assert not [h for h in result["history"] if "error" in h]
    assert await page.evaluate("window.clicked") == "second"
    assert await page.input_value("#email") == "new@example.com"
    assert await page.input_value("#name") == ""
    prompt = llm.messages.create.call_args_list[0].kwargs["messages"][0]["content"]
    assert "Accessibility tree:" in prompt and f'[@{email}] [textbox] "Email"' in prompt
    assert "a11y_unavailable" not in result
    assert "unavailable" not in caplog.text


async def test_stable_wait_and_cookie_banner_read_the_tree(
    page: object, caplog: pytest.LogCaptureFixture
) -> None:
    from site2cli.browser.cookie_banner import _try_a11y_matching
    from site2cli.browser.wait import wait_for_condition

    assert await wait_for_condition(page, "stable", timeout_ms=5000) is True
    result = await _try_a11y_matching(page)
    assert (result.dismissed, result.method) == (True, "a11y")
    assert await page.evaluate("window.accepted") is True
    assert "unavailable" not in caplog.text


async def test_unreadable_tree_is_reported_once_and_in_the_result(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from site2cli.tiers.browser_explorer import BrowserExplorer

    monkeypatch.setattr(
        "site2cli.browser.cookie_banner.dismiss_cookie_banner", AsyncMock(side_effect=OSError)
    )
    monkeypatch.setattr(
        "site2cli.browser.detectors.detect_auth_page", AsyncMock(side_effect=OSError)
    )
    _scripted_llm(monkeypatch, ['{"action": "scroll"}', '{"action": "done", "result": {}}'])
    page = AsyncMock(url="http://local.test/")
    page.context.new_cdp_session.side_effect = RuntimeError("CDP session is Chromium-only")
    page.evaluate.return_value = []
    page.title.return_value = "t"

    with pytest.raises(A11yUnavailableError, match="Chromium-only"):
        await extract_a11y_tree(page)
    result = await BrowserExplorer()._llm_driven_interaction(page, "goal")

    assert result["outcome"] == "success"  # the CSS listing still carries the run
    assert "Chromium-only" in result["a11y_unavailable"]
    warnings = [r for r in caplog.records if "Accessibility tree unavailable" in r.message]
    assert len(warnings) == 1  # two steps, one warning
    assert "browser exploration" in warnings[0].message and "Chromium-only" in warnings[0].message


MULTI_HTML = """<html><body>
<label for="w">Websites</label><select id="w" name="websites[]" multiple>
<option value="1">Main</option><option value="2" selected>Second</option></select>
<span id="gl">Groups</span>
<div id="g" role="listbox" aria-multiselectable="true" aria-labelledby="gl" tabindex="0">
<div role="option" aria-selected="false">General</div>
<div role="option" aria-selected="true">Retail</div></div>
</body></html>"""


async def test_multi_select_and_listbox_are_indexed_with_their_options(page: object) -> None:
    # Issue #127: only the options had an index, so a list without options had no control.
    await page.set_content(MULTI_HTML)
    nodes = await extract_a11y_tree(page, max_depth=50)
    boxes = [n for n in nodes if n.role == "listbox"]
    assert [(n.name, n.index is not None) for n in boxes] == [("Websites", True), ("Groups", True)]
    chosen = {n.name: n.selected for n in nodes if n.role == "option"}
    assert chosen == {"Main": False, "Second": True, "General": False, "Retail": True}
    ids = [await (await locator_for_node(page, box)).evaluate("e => e.id") for box in boxes]
    assert ids == ["w", "g"]


REVEAL_HTML = """<html><body><span onclick="1">Sort</span>
<button onclick="m.style.display = 'block'">Actions</button>
<ul id="m" style="display:none"><li><span id="s" onclick="window.hit = 1">Change status</span></li>
<li><span role="menuitemradio" tabindex="0">Compact</span></li>
<li><span role="tab" tabindex="0">History</span></li>
<li><span>Caption</span></li><li id="d">Delete</li></ul>
<script>d.addEventListener('mousedown', () => {});</script></body></html>"""


async def test_role_less_elements_with_a_click_handler_are_indexed_once_revealed(
    page: object,
) -> None:
    # Issue #133: a menu of bare <span>/<li> items had nothing with an index.
    await page.set_content(REVEAL_HTML)
    seen = a11y.Revealed()
    first = await extract_a11y_tree(page, max_depth=50, revealed=seen)
    assert [n.name for n in first if n.index is not None] == ["Actions"]  # not "Sort"
    await page.click("button")
    nodes = await extract_a11y_tree(page, max_depth=50, revealed=seen)
    indexed = [(n.role, n.name) for n in nodes if n.index is not None]
    assert indexed == [
        ("button", "Actions"), ("clickable", "Change status"), ("menuitemradio", "Compact"),
        ("tab", "History"), ("clickable", "Delete"),
    ]
    item = next(n for n in nodes if n.name == "Change status" and n.index is not None)
    await (await locator_for_node(page, item)).click()
    assert await page.evaluate("window.hit") == 1
    # Without the baseline nothing changes for other callers.
    plain = await extract_a11y_tree(page, max_depth=50)
    assert "clickable" not in {n.role for n in plain}


async def test_ask_nodes_answers_from_the_element_each_node_was_read_from(page: object) -> None:
    # Issue #133: what tells two "Save" buttons apart is on their DOM elements.
    nodes = await extract_a11y_tree(page)
    saves = [n for n in nodes if n.role == "button" and n.name == "Save"]
    gone = a11y.A11yNode(role="button", name="Save", backend_node_id=10**9)
    asked = "function(name) { return name + ':' + this.id; }"
    assert await a11y.ask_nodes(page, [*saves, gone], asked) == ["Save:first", "Save:second", None]
    # With element=True the function returns an element: here each button's neighbour.
    other = "function() { return this.nextElementSibling || this.previousElementSibling; }"
    ids = await a11y.ask_nodes(page, saves, other, element=True)
    assert ids == [saves[1].backend_node_id, saves[0].backend_node_id]
    # The indexes the LLM explorer uses are untouched by listing disabled controls (#133).
    assert [n.index for n in saves] == [0, 1]


STATE_HTML = """<html><body><input type="checkbox" id="a" aria-label="All">
<input type="checkbox" aria-label="Row" checked><input aria-label="Comment" value="hello">
<select aria-label="Status"><option>Pending</option><option selected>Shipped</option></select>
<button aria-expanded="true">Filters</button><button>Plain</button>
<script>a.indeterminate = true;</script></body></html>"""


async def test_tree_carries_the_state_of_controls(page: object) -> None:
    # Issue #133: checked/mixed, value and expanded all come from the one tree read.
    await page.set_content(STATE_HTML)
    nodes = {n.name: n for n in await extract_a11y_tree(page, max_depth=50) if n.name}
    assert (nodes["All"].checked, nodes["All"].mixed) == (False, True)
    assert (nodes["Row"].checked, nodes["Row"].mixed) == (True, False)
    assert nodes["Comment"].value == "hello" and nodes["Status"].value == "Shipped"
    assert (nodes["Filters"].expanded, nodes["Plain"].expanded) == (True, None)
    # The numbering and the text given to the LLM tier are as before.
    assert [n.index for n in nodes.values() if n.role in ("checkbox", "textbox")] == [0, 1, 2]
    assert "expanded" not in format_a11y_for_llm(list(nodes.values()))
