"""Usage metrics and `site2cli stats` (issue #21).

Runs the router against a real local HTTP server; only the browser tier is faked.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import threading
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from typer.testing import CliRunner

from site2cli import cli
from site2cli.config import get_config, reset_config
from site2cli.discovery.analyzer import TrafficAnalyzer
from site2cli.discovery.capture import TrafficCapture
from site2cli.discovery.trace import save_trace
from site2cli.models import (
    CapturedExchange,
    CapturedRequest,
    CapturedResponse,
    EndpointInfo,
    SiteAction,
    SiteEntry,
    Tier,
)
from site2cli.registry import SiteRegistry
from site2cli.router import Router
from site2cli.tiers.browser_explorer import BrowserExplorer


class _Handler(BaseHTTPRequestHandler):
    def _serve(self) -> None:
        status = 403 if self.path.startswith("/403") else 200
        body = b'{"items": [1, 2]}'
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = _serve  # noqa: N815

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


class _NoAuth:
    def get_auth_headers(self, *a: object) -> dict:
        return {}

    def get_headers(self, *a: object) -> dict:
        return {}

    def get_httpx_cookies(self, *a: object) -> list:
        return []


class _Browser:
    """Stands in for the browser tier: fails, but reports the LLM tokens it spent."""

    async def execute_action(self, *a: object) -> dict:
        return {
            "error": "did not reach the goal",
            "outcome": "failed",
            "llm_usage": {"input_tokens": 1200, "output_tokens": 34},
        }


def _router(registry: SiteRegistry, server, path: str, method: str = "GET") -> Router:
    endpoint = EndpointInfo(
        method=method,
        path_pattern=path,
        response_content_type="application/json",
        example_response={"items": [1]},
    )
    registry.add_site(
        SiteEntry(
            domain="local.test",
            base_url=f"http://127.0.0.1:{server.server_address[1]}",
            actions=[SiteAction(name="act", tier=Tier.API, endpoint=endpoint)],
        )
    )
    router = Router(registry)
    router._direct_api._auth = _NoAuth()
    router._browser = _Browser()
    return router


def _rows(registry: SiteRegistry) -> list[dict]:
    return [dict(r) for r in registry.conn.execute("SELECT * FROM metrics ORDER BY id")]


@pytest.fixture
def registry(tmp_path):
    reg = SiteRegistry(tmp_path / "t.db")
    yield reg
    reg.close()


async def test_successful_api_call_writes_one_row(registry, server):
    result = await _router(registry, server, "/ok").execute("local.test", "act", {})
    assert result["outcome"] == "success"
    (row,) = _rows(registry)
    assert (row["site"], row["action"], row["tier"]) == ("local.test", "act", "api")
    assert row["outcome"] == "success" and row["transport"] == result["transport"]
    assert isinstance(row["latency_ms"], int) and row["latency_ms"] >= 0
    assert (row["input_tokens"], row["output_tokens"]) == (0, 0)
    assert row["ts"]


async def test_fallback_writes_one_row_per_attempt_with_browser_tokens(registry, server):
    result = await _router(registry, server, "/403", "POST").execute("local.test", "act", {})
    assert result["outcome"] == "forbidden"
    api, browser = _rows(registry)
    assert (api["tier"], api["outcome"], api["input_tokens"]) == ("api", "forbidden", 0)
    assert (browser["tier"], browser["outcome"], browser["transport"]) == (
        "browser", "failed", "browser"
    )
    assert (browser["input_tokens"], browser["output_tokens"]) == (1200, 34)


async def test_invalid_argument_call_is_not_an_attempt(registry, server):
    router = _router(registry, server, "/ok", "POST")
    result = await router.execute("local.test", "act", {"surprise": "1"})
    assert result["dispatched"] is False
    assert _rows(registry) == []


async def test_metrics_write_failure_does_not_fail_the_run(registry, server):
    router = _router(registry, server, "/ok")

    def broken(*a: object, **k: object) -> None:
        raise sqlite3.OperationalError("database is locked")

    registry.record_metric = broken  # type: ignore[method-assign]
    result = await router.execute("local.test", "act", {})
    assert result["outcome"] == "success" and result["data"] == {"items": [1, 2]}


async def test_no_argument_values_or_urls_are_stored(registry, server):
    router = _router(registry, server, "/ok")
    await router.execute("local.test", "act", {"q": "s3cret-argument"})
    # An unregistered site: the "action" is the caller's free-text goal.
    await router.execute("http://127.0.0.1:9/private/path?token=s3cret-token", "find s3cret", {})
    rows = _rows(registry)
    assert len(rows) == 2
    assert (rows[1]["site"], rows[1]["action"]) == ("127.0.0.1:9", "(unregistered)")
    stored = json.dumps(rows)
    assert "s3cret" not in stored and "/private" not in stored
    assert "://" not in stored  # no URL of any kind


async def test_browser_tier_reports_summed_token_usage(monkeypatch):
    """The real browser loop sums `usage` over its LLM steps and hands it back."""
    replies = iter(['{"action": "scroll", "value": "10"}', '{"action": "done", "result": {}}'])

    class _Messages:
        def create(self, **kwargs: object) -> object:
            return types.SimpleNamespace(
                content=[types.SimpleNamespace(text=next(replies))],
                usage=types.SimpleNamespace(input_tokens=100, output_tokens=7),
            )

    fake = types.ModuleType("anthropic")
    fake.Anthropic = lambda **kw: types.SimpleNamespace(messages=_Messages())  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "anthropic", fake)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")

    class _Page:
        url = "http://local.test/"

        async def title(self) -> str:
            return "t"

        async def wait_for_load_state(self, *a: object, **k: object) -> None:
            pass

        async def evaluate(self, *a: object) -> list:
            return []

    result = await BrowserExplorer()._llm_driven_interaction(_Page(), "goal")  # type: ignore[arg-type]
    assert result["outcome"] == "success"
    assert result["llm_usage"] == {"input_tokens": 200, "output_tokens": 14}


def test_database_created_before_the_metrics_table_still_works(tmp_path):
    db = tmp_path / "old.db"
    old = SiteRegistry(db)
    old.add_site(SiteEntry(domain="d", base_url="http://d"))
    old.close()
    conn = sqlite3.connect(db)  # simulate a database from before this table existed
    conn.execute("DROP TABLE metrics")
    conn.commit()
    conn.close()

    reopened = SiteRegistry(db)
    assert reopened.get_site("d") is not None
    assert reopened.metrics_summary()["attempts"] == 0
    reopened.record_metric("d", "a", "api", "http", "success", 12)
    assert reopened.metrics_summary("d")["attempts"] == 1
    reopened.close()


@pytest.fixture
def cli_registry(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    reset_config()
    config = get_config()
    config.ensure_dirs()
    reg = SiteRegistry(config.db_path)
    reg.add_site(SiteEntry(domain="shop.test:7780", base_url="http://shop.test:7780"))
    reg.add_site(SiteEntry(domain="other.test", base_url="https://other.test"))
    reg.record_metric("shop.test:7780", "list", "api", "http", "success", 10)
    reg.record_metric("shop.test:7780", "list", "api", "http", "success", 30)
    reg.record_metric("shop.test:7780", "list", "api", "http", "forbidden", 50)
    reg.record_metric("shop.test:7780", "list", "browser", "browser", "success", 900, 500, 20)
    reg.record_metric("other.test", "get", "api", "http", "success", 5)
    # Discover runs that used an LLM: reported apart, never as attempts.
    reg.record_metric("shop.test:7780", "(discover)", "discovery", "", "success", 16000, 900, 80)
    reg.record_metric("other.test", "(discover)", "discovery", "", "failed", 20000, 100, 5)
    reg.close()
    yield
    reset_config()


def test_stats_json_all_sites(cli_registry):
    result = CliRunner().invoke(cli.app, ["stats", "--json"])
    assert result.exit_code == 0
    data = json.loads(result.stdout)
    assert data["site"] is None and data["attempts"] == 5
    assert data["by_tier"] == {"api": 4, "browser": 1}
    assert data["by_outcome"] == {"success": 4, "forbidden": 1}
    assert data["median_latency_ms"] == {"api": 20, "browser": 900}
    assert (data["llm_input_tokens"], data["llm_output_tokens"]) == (500, 20)
    assert (data["successes_without_llm"], data["successes"]) == (3, 4)
    assert data["discovery_llm_runs"] == 2
    assert (data["discovery_llm_input_tokens"], data["discovery_llm_output_tokens"]) == (1000, 85)


def test_stats_json_for_one_site_resolves_a_bare_host(cli_registry):
    result = CliRunner().invoke(cli.app, ["stats", "shop.test", "--json"])
    assert result.exit_code == 0
    data = json.loads(result.stdout)
    assert data["site"] == "shop.test:7780" and data["attempts"] == 4
    assert data["median_latency_ms"]["api"] == 30
    assert (data["successes_without_llm"], data["successes"]) == (2, 3)
    assert (data["llm_input_tokens"], data["llm_output_tokens"]) == (500, 20)
    assert (data["discovery_llm_runs"], data["discovery_llm_input_tokens"]) == (1, 900)


def test_stats_text_output(cli_registry):
    result = CliRunner().invoke(cli.app, ["stats"])
    assert result.exit_code == 0
    assert "Attempts: 5" in result.output
    assert "Successes without an LLM: 3 of 4" in result.output
    assert "LLM tokens in runs: 500 in, 20 out" in result.output
    assert "LLM tokens in discovery: 1000 in, 85 out" in result.output
    assert "discover runs that used an LLM: 2" in result.output
    assert "forbidden" in result.output and "browser" in result.output
    assert "discovery" not in result.output.split("By tier")[1]  # not a tier of attempts

    one = CliRunner().invoke(cli.app, ["stats", "other.test"])
    assert one.exit_code == 0 and "Attempts: 1" in one.output


def test_stats_unknown_site_exits_nonzero(cli_registry):
    result = CliRunner().invoke(cli.app, ["stats", "nope.test"])
    assert result.exit_code == 1 and "not found" in result.output


def test_stats_site_argument_completes_site_keys(cli_registry):
    # Driven through the completion protocol: the argument's class differs
    # between Typer versions, the suggestions do not.
    result = CliRunner().invoke(
        cli.app,
        [],
        prog_name="site2cli",
        env={
            "_SITE2CLI_COMPLETE": "complete_fish",
            "_TYPER_COMPLETE_FISH_ACTION": "get-args",
            "_TYPER_COMPLETE_ARGS": "site2cli stats o",
        },
    )
    assert result.exit_code == 0, result.output
    assert "other.test" in result.output and "shop.test" not in result.output


# --- LLM tokens spent by `discover` ---


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    reset_config()
    yield tmp_path
    reset_config()


def _fake_llm(monkeypatch, reply: str = "[]", fail: bool = False) -> None:
    """An `anthropic` module whose client answers `reply` and reports 300/40 tokens."""

    class _Messages:
        def create(self, **kwargs: object) -> object:
            if fail:
                raise RuntimeError("401 invalid x-api-key")
            return types.SimpleNamespace(
                content=[types.SimpleNamespace(text=reply)],
                usage=types.SimpleNamespace(input_tokens=300, output_tokens=40),
            )

    fake = types.ModuleType("anthropic")
    fake.Anthropic = lambda **kw: types.SimpleNamespace(messages=_Messages())  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "anthropic", fake)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")


def _exchange() -> CapturedExchange:
    return CapturedExchange(
        request=CapturedRequest(method="GET", url="http://shop.test:7780/api/items?page=1"),
        response=CapturedResponse(
            status=200, body='{"items": [1]}', content_type="application/json"
        ),
    )


def _discover(data_dir, *flags: str):
    trace = save_trace([_exchange()], data_dir / "trace.json")
    args = ["discover", "http://shop.test:7780/app", "--replay", str(trace), *flags]
    return CliRunner().invoke(cli.app, args)


def _metric_rows() -> list[dict]:
    reg = cli._get_registry()
    try:
        return _rows(reg)
    finally:
        reg.close()


def test_discover_enhance_pass_writes_one_discovery_row(data_dir, monkeypatch):
    _fake_llm(monkeypatch, '[{"index": 0, "description": "List items"}]')
    result = _discover(data_dir)
    assert result.exit_code == 0, result.output
    assert "List items" in result.output  # the faked LLM reply was really used

    (row,) = _metric_rows()
    assert (row["site"], row["action"]) == ("shop.test:7780", "(discover)")
    assert row["tier"] == "discovery"
    assert (row["outcome"], row["transport"]) == ("success", "")
    assert (row["input_tokens"], row["output_tokens"]) == (300, 40)
    assert isinstance(row["latency_ms"], int) and row["latency_ms"] >= 0

    data = json.loads(CliRunner().invoke(cli.app, ["stats", "shop.test", "--json"]).stdout)
    assert (data["attempts"], data["successes"], data["successes_without_llm"]) == (0, 0, 0)
    assert data["by_tier"] == {} and data["by_outcome"] == {}
    assert (data["llm_input_tokens"], data["llm_output_tokens"]) == (0, 0)
    assert data["discovery_llm_runs"] == 1
    assert (data["discovery_llm_input_tokens"], data["discovery_llm_output_tokens"]) == (300, 40)

    text = CliRunner().invoke(cli.app, ["stats"])
    assert text.exit_code == 0 and "Attempts: 0" in text.output
    assert "LLM tokens in discovery: 300 in, 40 out" in text.output


def test_discover_without_an_llm_writes_no_row(data_dir, monkeypatch):
    _fake_llm(monkeypatch)
    assert _discover(data_dir, "--no-enhance").exit_code == 0
    assert _metric_rows() == []
    # Enhance asked for, but the LLM call failed: no tokens, so nothing to record.
    _fake_llm(monkeypatch, fail=True)
    assert _discover(data_dir).exit_code == 0
    assert _metric_rows() == []
    assert "No runs recorded yet" in CliRunner().invoke(cli.app, ["stats"]).output


def test_discover_action_tokens_are_added_to_the_enhance_pass(data_dir, monkeypatch):
    _fake_llm(monkeypatch)

    async def explore(self: object, url: str, goal: str) -> dict:
        return {"exchanges": [_exchange()], "llm_usage": {"input_tokens": 1000, "output_tokens": 9}}

    monkeypatch.setattr(BrowserExplorer, "explore", explore)
    result = CliRunner().invoke(
        cli.app, ["discover", "http://shop.test:7780/app", "--action", "list the items"]
    )
    assert result.exit_code == 0, result.output
    (row,) = _metric_rows()  # one row per run, not one per LLM user
    assert (row["tier"], row["outcome"]) == ("discovery", "success")
    assert (row["input_tokens"], row["output_tokens"]) == (1300, 49)
    assert "list the items" not in json.dumps(row)  # the goal is free text: not stored


def test_discover_action_that_captures_nothing_records_a_failed_run(data_dir, monkeypatch):
    async def explore(self: object, url: str, goal: str) -> dict:
        return {"exchanges": [], "llm_usage": {"input_tokens": 700, "output_tokens": 3}}

    monkeypatch.setattr(BrowserExplorer, "explore", explore)
    result = CliRunner().invoke(
        cli.app, ["discover", "http://shop.test:7780/app", "--action", "x", "--no-enhance"]
    )
    assert result.exit_code == 1 and "No API traffic captured" in result.output
    (row,) = _metric_rows()
    assert (row["tier"], row["outcome"], row["input_tokens"]) == ("discovery", "failed", 700)


def test_discover_survives_a_metrics_write_failure(data_dir, monkeypatch):
    _fake_llm(monkeypatch)

    def broken(*a: object, **k: object) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(SiteRegistry, "record_metric", broken)
    result = _discover(data_dir)
    assert result.exit_code == 0, result.output
    assert "Discovered 1 capabilities" in result.output


async def test_explore_hands_back_the_tokens_its_llm_loop_spent(monkeypatch):
    async def capture_page_traffic(self: object, url: str, interaction_callback=None, **k):
        await interaction_callback(object())
        return []

    async def loop(self: object, page: object, goal: str) -> dict:
        return {"outcome": "failed", "llm_usage": {"input_tokens": 120, "output_tokens": 6}}

    monkeypatch.setattr(TrafficCapture, "capture_page_traffic", capture_page_traffic)
    monkeypatch.setattr(BrowserExplorer, "_llm_driven_interaction", loop)
    result = await BrowserExplorer().explore("http://local.test/", "goal")
    assert result["llm_usage"] == {"input_tokens": 120, "output_tokens": 6}


async def test_analyzer_leaves_token_usage_as_data(monkeypatch):
    _fake_llm(monkeypatch)
    analyzer = TrafficAnalyzer([_exchange()])
    endpoints = analyzer.extract_endpoints()
    await analyzer.analyze_with_llm(endpoints)
    assert analyzer.llm_usage == {"input_tokens": 300, "output_tokens": 40}
    _fake_llm(monkeypatch, fail=True)
    await analyzer.analyze_with_llm(endpoints)  # set per call, not accumulated
    assert analyzer.llm_usage == {"input_tokens": 0, "output_tokens": 0}
