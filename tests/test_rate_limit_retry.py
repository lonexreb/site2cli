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

from site2cli.config import get_config
from site2cli.discovery.client_generator import generate_client_code
from site2cli.har import HarRecorder
from site2cli.models import EndpointInfo, ParameterInfo, SiteAction, SiteEntry, Tier
from site2cli.outcome import parse_rate_limit_headers, parse_retry_after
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
        if srv.paged:  # type: ignore[attr-defined]
            body = json.dumps({"items": [{"id": srv.hits}]}).encode()  # type: ignore[attr-defined]
        self.send_response(429 if limited else 200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if limited and srv.retry_after is not None:  # type: ignore[attr-defined]
            self.send_header("Retry-After", srv.retry_after)  # type: ignore[attr-defined]
        for name, value in srv.extra(srv.hits, limited).items():  # type: ignore[attr-defined]
            self.send_header(name, value)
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
    srv.paged = False  # type: ignore[attr-defined]
    srv.extra = lambda hits, limited: {}  # type: ignore[attr-defined]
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


# --- X-RateLimit-* headers (issue #7, third increment) ---


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        (  # GitHub: reset is a point in time
            {
                "X-RateLimit-Limit": "60",
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": str(int(NOW) + 30),
            },
            ("x-ratelimit", 60, 0, 30.0, "epoch"),
        ),
        (  # same names, reset as seconds from now
            {"x-ratelimit-limit": "100", "x-ratelimit-remaining": "7", "x-ratelimit-reset": "12"},
            ("x-ratelimit", 100, 7, 12.0, "delta"),
        ),
        (
            {"X-RateLimit-Reset": str(int(NOW + 4) * 1000)},  # epoch milliseconds
            ("x-ratelimit", None, None, 4.0, "epoch"),
        ),
        (
            {"RateLimit-Limit": "9, 9;w=60", "RateLimit-Remaining": "5", "RateLimit-Reset": "1.5"},
            ("ratelimit", 9, 5, 1.5, "delta"),
        ),
        (
            {"X-Rate-Limit-Limit": "15", "X-Rate-Limit-Remaining": "4", "X-Rate-Limit-Reset": "2"},
            ("x-rate-limit", 15, 4, 2.0, "delta"),
        ),
        # each part stands alone: garbage and negatives are dropped, the rest is kept
        (
            {"X-RateLimit-Limit": "lots", "X-RateLimit-Remaining": "-1", "X-RateLimit-Reset": "3"},
            ("x-ratelimit", None, None, 3.0, "delta"),
        ),
        (
            {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(NOW) - 5)},  # in the past
            ("x-ratelimit", None, 0, None, "epoch"),
        ),
        ({"X-RateLimit-Remaining": "3"}, ("x-ratelimit", None, 3, None, None)),
        ({}, None),
        ({"Content-Type": "application/json", "Retry-After": "5"}, None),
        ({"X-RateLimit-Limit": "", "X-RateLimit-Reset": "soon"}, None),
        ({"X-RateLimit-Remaining": "nan", "X-RateLimit-Reset": "-30"}, None),
        ({"X-RateLimit-Reset": str(int(NOW) - 5)}, None),
    ],
)
def test_parse_rate_limit_headers(headers, expected):
    parsed, reason = parse_rate_limit_headers(headers, NOW)
    if expected is None:
        assert parsed is None and reason
        return
    assert reason is None
    assert tuple(parsed[k] for k in ("family", "limit", "remaining", "reset_seconds", "reset_as")) \
        == expected


@pytest.mark.asyncio
@both_paths
@pytest.mark.parametrize(
    ("headers", "delay"),
    [
        ({"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(NOW) + 2)}, 2.0),
        ({"RateLimit-Remaining": "0", "RateLimit-Reset": "3"}, 3.0),
        ({"X-Rate-Limit-Reset": "4"}, 4.0),
    ],
    ids=["epoch", "ietf-delta", "reset-only"],
)
async def test_429_without_retry_after_waits_for_the_reset(env, client, headers, delay):
    make, server, sleeps = env
    server.fail_times = 1
    server.extra = lambda hits, limited: headers if limited else {}
    result = await _run(make(client=client))
    assert result["outcome"] == "success"
    assert server.hits == 2
    assert sleeps == [delay]  # the server's reset, not the 1 s blind backoff
    assert result["rate_limit"] == {"attempts": 2, "waited_seconds": delay}


@pytest.mark.asyncio
@both_paths
async def test_reset_beyond_the_budget_is_returned_not_slept(env, client):
    make, server, sleeps = env
    server.fail_times = ALWAYS
    server.extra = lambda hits, limited: {
        "X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(NOW) + 600),
    }
    result = await _run(make(client=client))
    assert result["outcome"] == "rate_limited"
    assert server.hits == 1 and sleeps == []
    info = result["rate_limit"]
    assert info["reset_seconds"] == 600.0 and info["retry_after_seconds"] is None
    assert info["wait_from"] == "x-ratelimit-reset (epoch)"
    assert "wait budget" in info["stopped"]


@pytest.mark.asyncio
async def test_retry_after_wins_and_a_reset_with_requests_left_is_not_used(env):
    make, server, sleeps = env
    server.fail_times, server.retry_after = 1, "2"
    server.extra = lambda hits, limited: {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "4"}
    router = make()
    assert (await _run(router))["outcome"] == "success"
    assert sleeps == [2.0]

    # A 429 with requests left is another limit: the hour-long window reset is not its wait.
    sleeps.clear()
    server.hits, server.retry_after = 0, None
    left = {"X-RateLimit-Remaining": "41", "X-RateLimit-Reset": "3600"}
    server.extra = lambda hits, limited: left
    assert (await _run(router))["outcome"] == "success"
    assert sleeps == [1.0]


@pytest.mark.asyncio
@pytest.mark.parametrize("client", [False, True])
async def test_success_reports_the_limit_so_the_caller_can_pace_itself(env, client):
    make, server, sleeps = env
    server.extra = lambda hits, limited: {
        "X-RateLimit-Limit": "60", "X-RateLimit-Remaining": "59", "X-RateLimit-Reset": "30",
    }
    result = await _run(make(client=client))
    assert result["transport"] == ("generated_client" if client else "http")
    assert result["outcome"] == "success"
    assert result["rate_limit"] == {"limit": 60, "remaining": 59, "reset_seconds": 30.0}
    assert server.hits == 1 and sleeps == []  # reported only: nothing is throttled


@pytest.mark.asyncio
async def test_all_pages_stops_when_no_request_is_left(server, tmp_path, monkeypatch):
    server.paged = True
    server.extra = lambda hits, limited: {
        "X-RateLimit-Limit": "3", "X-RateLimit-Remaining": str(max(3 - hits, 0)),
        "X-RateLimit-Reset": "40",
    }
    endpoint = EndpointInfo(
        method="GET",
        path_pattern="/things",
        parameters=[ParameterInfo(name="page", param_type="integer", example="1")],
        response_content_type="application/json",
        pagination={"style": "page", "param": "page"},
    )
    site = SiteEntry(
        domain="local.test",
        base_url=f"http://127.0.0.1:{server.server_address[1]}",
        actions=[SiteAction(name="act", tier=Tier.API, endpoint=endpoint)],
    )
    sleeps: list[float] = []

    async def sleeper(seconds: float) -> None:
        sleeps.append(seconds)

    executor = DirectAPIExecutor(clock=lambda: NOW, sleeper=sleeper)
    executor._auth = _NoAuth()
    result = await executor.execute_all_pages(site, endpoint, {})

    assert result["outcome"] == "success"
    assert result["data"]["items"] == [{"id": 1}, {"id": 2}, {"id": 3}]
    assert result["pagination"]["complete"] is False
    assert result["pagination"]["stopped"] == (
        "rate limit used up after page 3 (remaining 0, resets in 40s); more pages may remain"
    )
    assert result["rate_limit"]["remaining"] == 0  # the latest page's, not the first's
    assert server.hits == 3 and sleeps == []  # no fourth request into a 429

    # The last page of a finished walk may use the last request: still complete.
    server.hits = 0
    monkeypatch.setattr(get_config().pagination, "max_items", 3)
    server.extra = lambda hits, limited: {"X-RateLimit-Remaining": "5"}
    cut = await executor.execute_all_pages(site, endpoint, {})
    assert cut["pagination"]["stopped"] == "max_items (3) reached"
