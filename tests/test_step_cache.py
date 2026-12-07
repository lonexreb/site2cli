"""Remembering LLM-driven browser steps (issue #16).

Real Chromium against a local server (skipped when Chromium is absent). The
LLM is a scripted fake: each test lists the instructions it "decides" on.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Iterator
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlsplit

import pytest

from site2cli.config import extra_headers, get_config, reset_config
from site2cli.models import (
    EndpointInfo,
    RecordedWorkflow,
    SiteAction,
    SiteEntry,
    Tier,
    WorkflowStep,
)
from site2cli.registry import SiteRegistry, site_key
from site2cli.router import Router
from site2cli.tiers.cached_workflow import WorkflowPlayer, load_workflow
from site2cli.tiers.step_cache import CacheRequest, StepTrace, remember

SEARCH_FORM = (
    "<form action='/search' method='get'>"
    "<input id='%s' name='q' aria-label='Search term'>%s"
    "<button type='submit'>Search</button></form>"
)
DEEP = "<div>" * 6 + "<a href='/search?q=a'>More</a><a href='/search?q=b'>More</a>" + "</div>" * 6
PAGES = {
    "/gate": "<a id='go' href='/pw'>Continue</a>",
    "/pw": SEARCH_FORM % ("q", "<input id='pin' name='pin' type='password'>"),
    "/post": "<form action='/submit' method='post'><input id='note' name='note'>"
    "<button id='send' type='submit'>Send</button></form>",
    "/done": "<p id='status'>saved</p>",
    "/login": "<h1>Sign in</h1><form><input type='password' name='p'></form>",
    "/deep": DEEP,
}


class _Site(BaseHTTPRequestHandler):
    input_id = "q"  # the search box's id; a test renames it to break a selector
    logged_out = False
    gated = False  # the start page itself redirects to the login page
    posts: list[str] = []
    queries: list[str] = []

    def _html(self, body: str) -> None:
        data = f"<html><body>{body}</body></html>".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _redirect(self, to: str) -> None:
        self.send_response(303)
        self.send_header("Location", to)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        url = urlsplit(self.path)
        if url.path == "/" and type(self).gated:
            self._redirect("/login")
        elif url.path == "/":
            self._html(SEARCH_FORM % (type(self).input_id, ""))
        elif url.path == "/search":
            if type(self).logged_out:
                return self._redirect("/login")
            query = parse_qs(url.query).get("q", [""])[0]
            type(self).queries.append(query)
            self._html(f"<h1 id='title'>Results for {query}</h1>")
        else:
            self._html(PAGES.get(url.path, ""))

    def do_POST(self) -> None:  # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        type(self).posts.append(body)
        self._redirect("/login" if type(self).logged_out else "/done")

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def base_url() -> Iterator[str]:
    _Site.input_id, _Site.logged_out, _Site.posts, _Site.queries = "q", False, [], []
    _Site.gated = False
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Site)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    pytest.importorskip("anthropic")

    async def launch() -> None:
        from playwright.async_api import async_playwright

        async with async_playwright() as pw:
            await (await pw.chromium.launch()).close()

    try:
        asyncio.run(launch())
    except Exception as exc:  # package or browser binary missing
        pytest.skip(f"Chromium not available: {type(exc).__name__}")
    path = Path(tempfile.mkdtemp(prefix="s2c"))
    monkeypatch.setenv("XDG_DATA_HOME", str(path))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    reset_config()
    get_config().browser.retry_delay_ms = 10
    yield path
    extra_headers.set({})
    reset_config()
    shutil.rmtree(path, ignore_errors=True)


def _llm(monkeypatch: pytest.MonkeyPatch, *instructions: dict) -> MagicMock:
    """A fake Anthropic client that answers with these instructions, then fails."""
    import anthropic

    replies = [
        SimpleNamespace(
            content=[SimpleNamespace(text=json.dumps(i))],
            usage=SimpleNamespace(input_tokens=10, output_tokens=5),
        )
        for i in instructions
    ]
    llm = MagicMock()
    llm.messages.create.side_effect = [*replies, RuntimeError("the script has no more replies")]
    monkeypatch.setattr(anthropic, "Anthropic", lambda **kw: llm)
    return llm


def _router(base_url: str, start: str = "/") -> tuple[Router, SiteRegistry, str]:
    registry = SiteRegistry(get_config().db_path)
    site = site_key(base_url)
    if registry.get_site(site) is None:
        registry.add_site(
            SiteEntry(domain=site, base_url=base_url + start, actions=[SiteAction(name="act")])
        )
    return Router(registry), registry, site


def _action(registry: SiteRegistry, site: str) -> SiteAction:
    return registry.get_site(site).actions[0]


def _files() -> list[Path]:
    return sorted(get_config().workflows_dir.glob("*.json"))


def _search(selector: str = "#q", value: str = "widget") -> list[dict]:
    return [
        {"action": "fill", "selector": selector, "value": value, "reason": f"type {value}"},
        {"action": "click", "selector": "button[type=submit]"},
        {"action": "done", "result": {"heading": f"Results for {value}"}},
    ]


@pytest.mark.asyncio
async def test_read_run_is_remembered_and_replayed_without_llm(
    base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    router, registry, site = _router(base_url)
    llm = _llm(monkeypatch, *_search())

    first = await router.execute(site, "act", {"q": "widget"})

    assert first["outcome"] == "success" and first["cached_steps"] is False
    assert first["cache"]["status"] == "saved" and first["cache"]["may_write"] is False
    assert llm.messages.create.call_count == 3
    action = _action(registry, site)
    assert action.tier is Tier.WORKFLOW and action.workflow_id == first["cache"]["workflow_id"]
    stored = _files()[0].read_text()
    workflow = load_workflow(_files()[0])
    # The argument is a reference, not the literal; the LLM's free text is not kept.
    assert workflow.steps[0].value == "{q}" and "widget" not in stored
    assert [p.name for p in workflow.parameters] == ["q"]
    assert workflow.expect_path == "/search" and workflow.extract == {"heading": "#title"}

    llm = _llm(monkeypatch)  # any LLM call now raises
    second = await Router(registry).execute(site, "act", {"q": "widget"})
    assert second["outcome"] == "success" and second["cached_steps"] is True
    assert second["result"] == first["result"] == {"heading": "Results for widget"}
    assert second["transport"] == "workflow" and "llm_usage" not in second

    # Another argument is typed on replay.
    third = await Router(registry).execute(site, "act", {"q": "gadget"})
    assert third["result"] == {"heading": "Results for gadget"}
    assert _Site.queries == ["widget", "widget", "gadget"]
    assert llm.messages.create.call_count == 0

    # Other argument names cannot be honoured by the remembered steps: not replayed.
    other = await Router(registry).execute(site, "act", {"term": "x"})
    assert other["tier"] == "browser" and llm.messages.create.call_count == 1
    assert _Site.queries == ["widget", "widget", "gadget"]


@pytest.mark.asyncio
async def test_changed_page_falls_back_to_llm_and_refreshes(
    base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    router, registry, site = _router(base_url)
    _llm(monkeypatch, *_search())
    old_id = (await router.execute(site, "act", {"q": "widget"}))["cache"]["workflow_id"]

    _Site.input_id = "term"  # "#q" is gone
    llm = _llm(monkeypatch, *_search("#term"))
    healed = await Router(registry).execute(site, "act", {"q": "widget"})

    assert healed["outcome"] == "success" and healed["cached_steps"] is False
    assert healed["cache"]["status"] == "refreshed"
    assert "Cached step 0 (fill) failed" in healed["cache"]["reason"]
    assert llm.messages.create.call_count == 3
    new_id = _action(registry, site).workflow_id
    assert new_id != old_id and [p.stem for p in _files()] == [new_id]
    assert registry.get_workflow(old_id) is None

    llm = _llm(monkeypatch)
    again = await Router(registry).execute(site, "act", {"q": "widget"})
    assert again["cached_steps"] is True and again["result"] == healed["result"]
    assert llm.messages.create.call_count == 0


@pytest.mark.asyncio
async def test_steps_that_keep_failing_are_dropped(
    base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    router, registry, site = _router(base_url)
    _llm(monkeypatch, *_search())
    await router.execute(site, "act", {"q": "widget"})
    _Site.input_id = "term"

    for expected in (None, "dropped"):
        _llm(monkeypatch, {"action": "fail", "reason": "cannot find the box"})
        result = await Router(registry).execute(site, "act", {"q": "widget"})
        assert result["outcome"] == "failed" and result["tier"] == "workflow"
        assert result["fallbacks"][0]["tier"] == "browser"
        assert (result.get("cache") or {}).get("status") == expected

    action = _action(registry, site)
    assert action.workflow_id is None and action.tier is Tier.BROWSER and _files() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("secret", ["field", "header"])
async def test_run_that_typed_a_secret_is_not_remembered(
    base_url: str, monkeypatch: pytest.MonkeyPatch, secret: str
) -> None:
    router, registry, site = _router(base_url, "/gate")
    typed = [{"action": "fill", "selector": "#pin", "value": "1234"}]
    if secret == "header":
        extra_headers.set({"X-Key": "HDR-SECRET-1"})
        typed = [{"action": "fill", "selector": "#q", "value": "HDR-SECRET-1"}]
    _llm(
        monkeypatch,
        {"action": "click", "selector": "#go"},
        *typed,
        {"action": "click", "selector": "button[type=submit]"},
        {"action": "done", "result": {}},
    )

    result = await router.execute(site, "act", {})

    assert result["outcome"] == "success" and result["cache"]["status"] == "not_saved"
    assert ("password" if secret == "field" else "--header") in result["cache"]["reason"]
    assert _action(registry, site).workflow_id is None
    assert _files() == [] and registry.list_workflows() == []


@pytest.mark.asyncio
async def test_submitting_run_needs_opt_in_and_is_never_rerun_by_the_llm(
    base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    router, registry, site = _router(base_url, "/post")
    script = [
        {"action": "fill", "selector": "#note", "value": "hello"},
        {"action": "click", "selector": "#send"},
        {"action": "done", "result": {"status": "saved"}},
    ]
    _llm(monkeypatch, *script)
    plain = await router.execute(site, "act", {"note": "hello"})
    assert plain["outcome"] == "success" and plain["cache"]["status"] == "not_saved"
    assert "--cache-steps" in plain["cache"]["reason"]
    assert _files() == [] and _action(registry, site).workflow_id is None

    _llm(monkeypatch, *script)
    opted = await Router(registry).execute(site, "act", {"note": "hello"}, cache_steps=True)
    assert opted["cache"]["status"] == "saved" and opted["cache"]["may_write"] is True
    assert load_workflow(_files()[0]).may_write is True

    llm = _llm(monkeypatch)
    replay = await Router(registry).execute(site, "act", {"note": "again"})
    assert replay["outcome"] == "success" and replay["cached_steps"] is True
    assert replay["may_write"] is True and replay["result"] == {"status": "saved"}
    assert _Site.posts == ["note=hello", "note=hello", "note=again"]

    # It fails after the submit: sent once, and not handed to the LLM to send again.
    _Site.logged_out = True
    failed = await Router(registry).execute(site, "act", {"note": "third"})
    assert failed["outcome"] == "auth_required" and failed["tier"] == "workflow"
    assert "fallbacks" not in failed and failed.get("dispatched") is not False
    assert len(_Site.posts) == 4 and llm.messages.create.call_count == 0


@pytest.mark.asyncio
async def test_replay_ending_on_login_page_is_not_success(
    base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    router, registry, site = _router(base_url)
    _llm(monkeypatch, *_search())
    await router.execute(site, "act", {"q": "widget"})

    _Site.logged_out = True
    _llm(monkeypatch, {"action": "fail", "reason": "this is a login page"})
    result = await Router(registry).execute(site, "act", {"q": "widget"})

    assert result["outcome"] == "auth_required" and result["tier"] == "workflow"
    assert result["cached_steps"] is True and "result" not in result
    # A login wall is not evidence against the steps: they are kept, uncounted.
    assert load_workflow(_files()[0]).consecutive_failures == 0


@pytest.mark.asyncio
async def test_index_steps_are_resolved_to_selectors(
    base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The real accessibility tree: [@0] textbox "Search term", [@1] button "Search".
    router, registry, site = _router(base_url)
    _llm(
        monkeypatch,
        {"action": "fill_index", "index": 0, "value": "widget"},
        {"action": "click_index", "index": 1},
        {"action": "done", "result": {"heading": "Results for widget"}},
    )
    first = await router.execute(site, "act", {"q": "widget"})
    assert first["cache"]["status"] == "saved", first["cache"]

    # The per-page-load tag that located the exact node is never the selector.
    assert "data-site2cli-node" not in _files()[0].read_text()
    steps = load_workflow(_files()[0]).steps
    # name first (issue #138); the button has neither id nor name, so role and
    # accessible name.
    assert [(s.action, s.selector) for s in steps] == [
        ("fill", 'input[name="q"]'),
        ("click", 'role=button[name="Search"]'),
    ]
    llm = _llm(monkeypatch)
    replay = await Router(registry).execute(site, "act", {"q": "gadget"})
    assert replay["result"] == {"heading": "Results for gadget"}
    assert llm.messages.create.call_count == 0


@pytest.mark.asyncio
async def test_index_step_without_stable_selector_is_not_remembered(
    base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Two links named "More", six levels deep, no id: the tree's [@0] is one of them.
    router, registry, site = _router(base_url, "/deep")
    _llm(monkeypatch, {"action": "click_index", "index": 0}, {"action": "done", "result": {}})

    result = await router.execute(site, "act", {})

    assert result["outcome"] == "success" and result["cache"]["status"] == "not_saved"
    assert "no stable selector" in result["cache"]["reason"] and _files() == []


@pytest.mark.asyncio
async def test_argument_that_was_not_typed_is_not_remembered(
    base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    router, registry, site = _router(base_url)
    _llm(
        monkeypatch,
        {"action": "navigate", "value": base_url + "/search?q=shoes"},
        {"action": "done", "result": {"heading": "Results for shoes"}},
    )

    result = await router.execute(site, "act", {"q": "widget"})

    assert result["cache"]["status"] == "not_saved"
    assert "argument 'q' was not typed" in result["cache"]["reason"] and _files() == []


@pytest.mark.asyncio
async def test_step_that_did_not_happen_is_not_recorded(
    base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    router, registry, site = _router(base_url)
    script = _search()
    _llm(
        monkeypatch,
        script[0],
        {"action": "press", "value": "NotAKey"},  # every attempt raises: never sent
        {"action": "wait", "value": "exists:#never", "timeout": "300"},  # times out
        *script[1:],
    )

    result = await router.execute(site, "act", {"q": "widget"})

    assert result["cache"]["status"] == "saved", result["cache"]
    assert [s.action for s in load_workflow(_files()[0]).steps] == ["fill", "click"]


@pytest.mark.asyncio
async def test_login_redirect_before_first_step_does_not_count_against_steps(
    base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    router, registry, site = _router(base_url)
    _llm(monkeypatch, *_search())
    await router.execute(site, "act", {"q": "widget"})

    _Site.gated = True  # the session expired: "/" now redirects to the login page
    _llm(monkeypatch)
    result = await Router(registry).execute(site, "act", {"q": "widget"})

    assert result["outcome"] == "auth_required" and result["tier"] == "workflow"
    assert load_workflow(_files()[0]).consecutive_failures == 0


@pytest.mark.asyncio
async def test_replay_that_raises_is_counted_and_handed_to_the_llm_tier(
    base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    router, registry, site = _router(base_url)
    _llm(monkeypatch, *_search())
    await router.execute(site, "act", {"q": "widget"})

    def broken(**kwargs: object) -> None:
        raise RuntimeError("browser did not start")

    monkeypatch.setattr("site2cli.browser.context.create_browser_context", broken)
    workflow = load_workflow(_files()[0])
    direct = await WorkflowPlayer().replay(workflow, {"q": "widget"}, start_url=base_url)
    assert direct["outcome"] == "failed" and direct["cached_steps"] is True
    assert direct["dispatched"] is False and "browser did not start" in direct["error"]
    # A workflow the user recorded keeps raising, as before.
    with pytest.raises(RuntimeError):
        await WorkflowPlayer().replay(
            workflow.model_copy(update={"auto_cached": False}), {}, start_url=base_url
        )

    again = Router(registry)
    again._browser.execute_action = AsyncMock(return_value={"outcome": "success"})
    result = await again.execute(site, "act", {"q": "widget"})
    assert result["outcome"] == "success" and again._browser.execute_action.await_count == 1
    assert load_workflow(_files()[0]).consecutive_failures == 1


@pytest.mark.asyncio
async def test_post_submit_is_a_write_even_for_an_action_with_a_get_endpoint(
    base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = SiteRegistry(get_config().db_path)
    site = site_key(base_url)
    action = SiteAction(
        name="act",
        tier=Tier.BROWSER,
        endpoint=EndpointInfo(method="GET", path_pattern="/api/notes", description="notes"),
    )
    registry.add_site(SiteEntry(domain=site, base_url=base_url + "/post", actions=[action]))
    _llm(
        monkeypatch,
        {"action": "fill", "selector": "#note", "value": "hello"},
        {"action": "click", "selector": "#send"},
        {"action": "done", "result": {"status": "saved"}},
    )

    result = await Router(registry).execute(site, "act", {"note": "hello"})

    assert result["outcome"] == "success" and result["cache"]["status"] == "not_saved"
    assert "--cache-steps" in result["cache"]["reason"] and _files() == []


def _trace() -> StepTrace:
    trace = StepTrace()
    trace.expect_path = "/done"
    trace.extract = {"status": "#status"}
    return trace


def test_bookkeeping_failures_do_not_change_the_result_or_leave_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = SiteRegistry(get_config().db_path)
    site = SiteEntry(domain="local.test", base_url="http://local.test/")
    request = CacheRequest(site=site, action=SiteAction(name="act", workflow_id="old-one"))
    registry.add_site(site)

    with monkeypatch.context() as patch:
        patch.setattr(registry, "delete_workflow", MagicMock(side_effect=OSError("locked")))
        assert remember(_trace(), request, registry)["status"] == "refreshed"

    for path in _files():
        path.unlink()
        registry.delete_workflow(path.stem)
    with monkeypatch.context() as patch:
        patch.setattr(registry, "set_action_workflow", MagicMock(side_effect=OSError("locked")))
        assert remember(_trace(), request, registry)["status"] == "not_saved"
    assert _files() == [] and registry.list_workflows() == []


@pytest.mark.asyncio
async def test_unmet_wait_fails_the_step_and_empty_result_is_not_remembered() -> None:
    page = AsyncMock(url="http://local.test/done")
    page.wait_for_load_state.side_effect = TimeoutError("still loading")
    with pytest.raises(TimeoutError, match="wait condition not met: load"):
        await WorkflowPlayer()._execute_step(page, WorkflowStep(action="wait", value="load"), {})

    page.evaluate.return_value = {}  # no login signals on the page
    trace = StepTrace()
    await trace.finish(page, {})
    workflow, reason = trace.build(
        CacheRequest(site=SiteEntry(domain="d", base_url="http://d/"), action=SiteAction(name="a"))
    )
    assert workflow is None and "result is not an object of named values" in reason
    assert isinstance(_trace().build(
        CacheRequest(site=SiteEntry(domain="d", base_url="http://d/"), action=SiteAction(name="a"))
    )[0], RecordedWorkflow)


@pytest.mark.asyncio
async def test_navigation_that_raised_makes_the_run_uncacheable(
    base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    router, registry, site = _router(base_url)
    _llm(
        monkeypatch,
        {"action": "navigate", "value": "http://127.0.0.1:1/"},  # refused: where is the page now?
        {"action": "done", "result": {"heading": "x"}},
    )

    result = await router.execute(site, "act", {"q": "widget"})

    assert result["cache"]["status"] == "not_saved"
    assert "navigation did not finish" in result["cache"]["reason"] and _files() == []
