"""Bounded rate-limit handling on the direct-API tier (issue #7, first deliverable).

A real local server answers 429 a set number of times and then 200, so request
counts are observed. The clock and sleeper are injected: no test sleeps.
"""

from __future__ import annotations

import json
import threading
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from site2cli.discovery.client_generator import generate_client_code
from site2cli.har import HarRecorder
from site2cli.models import EndpointInfo, SiteAction, SiteEntry, Tier
from site2cli.outcome import parse_retry_after
from site2cli.registry import SiteRegistry
from site2cli.router import Router
from site2cli.tiers.direct_api import DirectAPIExecutor

NOW = 1_800_000_000.0  # the injected clock never moves
ALWAYS = 10**6


class _Handler(BaseHTTPRequestHandler):
    def _serve(self) -> None:
        srv = self.server
        srv.hits += 1  # type: ignore[attr-defined]
        limited = srv.hits <= srv.fail_times  # type: ignore[attr-defined]
        body = b"{}" if limited else b'{"items": [1, 2]}'
        self.send_response(429 if limited else 200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if limited and srv.retry_after is not None:  # type: ignore[attr-defined]
            self.send_header("Retry-After", srv.retry_after)  # type: ignore[attr-defined]
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = _serve  # noqa: N815

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.hits = 0  # type: ignore[attr-defined]
    srv.fail_times = 0  # type: ignore[attr-defined]
    srv.retry_after = None  # type: ignore[attr-defined]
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
    def __init__(self) -> None:
        self.calls = 0

    async def execute_action(self, *a: object) -> dict:
        self.calls += 1
        return {"error": "browser unavailable in tests"}


def _site(base: str, tmp_path: Path, method: str, client: bool) -> SiteEntry:
    ep = EndpointInfo(
        method=method,
        path_pattern="/things",
        description="do it",
        response_content_type="application/json",
        example_response={"items": [1]},
    )
    site = SiteEntry(
        domain="local.test",
        base_url=base,
        actions=[SiteAction(name="act", tier=Tier.API, endpoint=ep)],
    )
    if client:
        spec = {
            "info": {"title": "Local API"},
            "servers": [{"url": base}],
            "paths": {"/things": {method.lower(): {"operationId": "do_it"}}},
        }
        client_path = tmp_path / "client.py"
        client_path.write_text(generate_client_code(spec))
        site.client_module_path = str(client_path)
    return site


@pytest.fixture
def env(tmp_path, server):
    registry = SiteRegistry(tmp_path / "t.db")
    base = f"http://127.0.0.1:{server.server_address[1]}"
    sleeps: list[float] = []

    async def sleeper(seconds: float) -> None:
        sleeps.append(seconds)

    def make(method: str = "GET", *, client: bool = False) -> Router:
        registry.add_site(_site(base, tmp_path, method, client))
        router = Router(registry)
        router._direct_api._auth = _NoAuth()
        router._direct_api._clock = lambda: NOW
        router._direct_api._sleep = sleeper
        router._browser = _Browser()
        return router

    yield make, server, sleeps
    registry.close()


async def _run(router: Router) -> dict:
    return await router.execute("local.test", "act", {})


both_paths = pytest.mark.parametrize("client", [False, True])


@pytest.mark.asyncio
@both_paths
@pytest.mark.parametrize(
    ("header", "delay"),
    [("2", 2.0), (formatdate(NOW + 3, usegmt=True), 3.0)],
    ids=["seconds", "http-date"],
)
async def test_server_wait_is_respected_then_the_read_succeeds(env, client, header, delay):
    make, server, sleeps = env
    server.fail_times, server.retry_after = 1, header
    result = await _run(make(client=client))
    assert result["outcome"] == "success" and result["data"] == {"items": [1, 2]}
    assert result["transport"] == ("generated_client" if client else "http")
    assert server.hits == 2
    assert sleeps == [delay]
    assert result["rate_limit"] == {"attempts": 2, "waited_seconds": delay}


@pytest.mark.asyncio
@both_paths
@pytest.mark.parametrize(
    "header",
    [None, "soon", "-5", "nan", formatdate(NOW - 60, usegmt=True)],
    ids=["missing", "garbage", "negative", "nan", "past-date"],
)
async def test_no_usable_wait_backs_off_within_the_attempt_budget(env, client, header):
    make, server, sleeps = env
    server.fail_times, server.retry_after = ALWAYS, header
    router = make(client=client)
    result = await _run(router)
    assert result["outcome"] == "rate_limited"
    assert server.hits == 3  # max_attempts, the first request included
    assert sleeps == [1.0, 2.0]
    info = result["rate_limit"]
    assert info["attempts"] == 3 and info["waited_seconds"] == 3.0
    assert info["retry_after_seconds"] is None
    assert info["retry_after_reason"]  # says why the header was not used
    assert "attempt budget" in info["stopped"]
    assert router._browser.calls == 0  # a rate limit is never dodged in a browser


@pytest.mark.asyncio
@both_paths
async def test_backoff_recovers_when_the_limit_lifts(env, client):
    make, server, sleeps = env
    server.fail_times = 2
    result = await _run(make(client=client))
    assert result["outcome"] == "success"
    assert server.hits == 3 and sleeps == [1.0, 2.0]
    assert result["rate_limit"] == {"attempts": 3, "waited_seconds": 3.0}


@pytest.mark.asyncio
@both_paths
async def test_wait_longer_than_the_budget_is_returned_not_slept(env, client):
    make, server, sleeps = env
    server.fail_times, server.retry_after = ALWAYS, "60"
    router = make(client=client)
    result = await _run(router)
    assert result["outcome"] == "rate_limited"
    assert server.hits == 1 and sleeps == []  # never retried early
    assert result["retry_after"] == "60"
    info = result["rate_limit"]
    assert info["retry_after_seconds"] == 60.0
    assert info["attempts"] == 1 and info["waited_seconds"] == 0.0
    assert "wait budget" in info["stopped"]
    assert router._browser.calls == 0


@pytest.mark.asyncio
@both_paths
async def test_wait_budget_is_cumulative_across_retries(env, client):
    make, server, sleeps = env
    server.fail_times, server.retry_after = ALWAYS, "3"
    result = await _run(make(client=client))
    assert result["outcome"] == "rate_limited"
    assert server.hits == 2 and sleeps == [3.0]  # 3 s + 3 s would pass the 5 s budget
    assert result["rate_limit"]["waited_seconds"] == 3.0
    assert "wait budget" in result["rate_limit"]["stopped"]


@pytest.mark.asyncio
@both_paths
async def test_rate_limited_post_is_never_resent(env, client):
    make, server, sleeps = env
    server.fail_times, server.retry_after = 1, "1"  # a second POST would succeed
    router = make("POST", client=client)
    result = await _run(router)
    assert result["outcome"] == "rate_limited"
    assert server.hits == 1 and sleeps == []
    assert "not replay-safe" in result["rate_limit"]["stopped"]
    assert result["rate_limit"]["retry_after_seconds"] == 1.0
    assert router._browser.calls == 0


@pytest.mark.asyncio
async def test_unlimited_call_reports_no_rate_limit_block(env):
    make, server, sleeps = env
    result = await _run(make())
    assert result["outcome"] == "success" and "rate_limit" not in result
    assert server.hits == 1 and sleeps == []


@pytest.mark.asyncio
@both_paths
async def test_har_shows_every_attempt(server, tmp_path, client):
    server.fail_times, server.retry_after = 1, "1"
    base = f"http://127.0.0.1:{server.server_address[1]}"
    sleeps: list[float] = []

    async def sleeper(seconds: float) -> None:
        sleeps.append(seconds)

    recorder = HarRecorder(tmp_path / "network.har")
    executor = DirectAPIExecutor(har=recorder, clock=lambda: NOW, sleeper=sleeper)
    executor._auth = _NoAuth()
    site = _site(base, tmp_path, "GET", client)
    result = await executor.execute(site, site.actions[0].endpoint, {})
    recorder.save()

    assert result["outcome"] == "success" and sleeps == [1.0]
    entries = json.loads((tmp_path / "network.har").read_text())["log"]["entries"]
    assert [e["response"]["status"] for e in entries] == [429, 200]


@pytest.mark.parametrize(
    ("value", "seconds"),
    [
        ("0", 0.0),
        (" 7 ", 7.0),
        ("1.5", 1.5),
        (formatdate(NOW + 90, usegmt=True), 90.0),
        (None, None),
        ("", None),
        ("-1", None),
        ("inf", None),
        ("tomorrow", None),
        (formatdate(NOW - 1, usegmt=True), None),
    ],
)
def test_parse_retry_after(value, seconds):
    parsed, reason = parse_retry_after(value, NOW)
    assert parsed == seconds
    assert (reason is None) == (seconds is not None)
