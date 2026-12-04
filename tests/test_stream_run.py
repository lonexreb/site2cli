"""`run` on a Server-Sent Events endpoint: a bounded read through the direct-API tier (issue #11).

A local server streams events slowly and, on other paths, answers the ways a
real server does instead of streaming. Requests are counted on the server.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterator

import pytest
from typer.testing import CliRunner

from site2cli import cli
from site2cli.config import extra_headers, get_config, reset_config
from site2cli.discovery.client_generator import generate_client_code
from site2cli.discovery.js_client_generator import generate_js_client
from site2cli.discovery.spec_generator import generate_openapi_spec
from site2cli.generators.test_gen import generate_test_code
from site2cli.har import HarRecorder
from site2cli.models import DiscoveredAPI, EndpointInfo, SiteAction, SiteEntry, Tier
from site2cli.registry import SiteRegistry
from site2cli.router import Router
from site2cli.tiers.direct_api import DirectAPIExecutor

STREAM = {"kind": "sse", "events": ["price"], "shapes": {"price": ["symbol", "value"]}}


@pytest.fixture(autouse=True)
def _isolate_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    reset_config()
    yield
    reset_config()


class _Events(BaseHTTPRequestHandler):
    def _reply(self, status: int, content_type: str, body: bytes = b"", **headers: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()

    def _event(self, n: int) -> None:
        data = json.dumps({"symbol": "ACME", "value": n})
        self.wfile.write(f": tick\nevent: price\nid: {n}\ndata: {data}\n\n".encode())
        self.wfile.flush()

    def do_GET(self) -> None:  # noqa: N802
        server = self.server
        server.hits.append(self.path)  # type: ignore[attr-defined]
        server.seen.append(dict(self.headers.items()))  # type: ignore[attr-defined]
        path = self.path.split("?")[0]
        if path == "/login":
            page = b"<html><form><input type='password' name='p'></form></html>"
            return self._reply(200, "text/html", page)
        if path == "/page":
            return self._reply(200, "text/html", b"<html><p>maintenance</p></html>")
        if path == "/denied":
            return self._reply(401, "application/json", b'{"message": "login"}')
        if path == "/busy" and len(server.hits) == 1:  # type: ignore[attr-defined]
            return self._reply(429, "text/plain", b"slow down", Retry_After="0")
        self._reply(200, "text/event-stream", Cache_Control="no-cache")
        try:
            if path == "/closing":  # three events, then the server ends the stream
                for n in range(1, 4):
                    self._event(n)
                return
            if path == "/quiet":  # one event, then silence on an open connection
                self._event(1)
                time.sleep(3)
                return
            if path == "/changed":  # another application's events on the same URL
                self.wfile.write(b'event: price\ndata: {"maintenance": true}\n\n')
                return
            for n in range(1, 400):  # "endless": far beyond any bound used here
                self._event(n)
                time.sleep(0.03)
        except OSError:
            pass  # the client stopped reading, as it should

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def server() -> Iterator[ThreadingHTTPServer]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Events)
    srv.daemon_threads = True
    srv.hits, srv.seen = [], []  # type: ignore[attr-defined]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


def _endpoint(path: str) -> EndpointInfo:
    return EndpointInfo(
        method="GET", path_pattern=path, response_content_type="text/event-stream", stream=STREAM
    )


def _site(server: ThreadingHTTPServer, endpoint: EndpointInfo, tmp_path: Path) -> SiteEntry:
    """A site whose generated client exists, as after a real `discover`."""
    base = f"http://127.0.0.1:{server.server_address[1]}"
    spec = generate_openapi_spec(DiscoveredAPI(site_url=base, base_url=base, endpoints=[endpoint]))
    client = tmp_path / "client.py"
    client.write_text(generate_client_code(spec))
    return SiteEntry(
        domain="local.test",
        base_url=base,
        actions=[SiteAction(name="watch", tier=Tier.API, endpoint=endpoint)],
        client_module_path=str(client),
    )


async def _run(server: ThreadingHTTPServer, tmp_path: Path, path: str, **bounds: float) -> dict:
    for name, value in bounds.items():
        setattr(get_config().stream, name, value)
    endpoint = _endpoint(path)
    started = time.monotonic()
    result = await DirectAPIExecutor().execute(_site(server, endpoint, tmp_path), endpoint, {})
    result["took"] = time.monotonic() - started
    return result


# --- the three ways a read ends ---


@pytest.mark.asyncio
async def test_an_endless_stream_stops_at_the_event_limit_and_is_not_complete(
    server: ThreadingHTTPServer, tmp_path: Path
) -> None:
    result = await _run(server, tmp_path, "/events", max_events=3)

    assert result["outcome"] == "success" and result["transport"] == "http"
    assert result["events"] == [
        {"event": "price", "data": {"symbol": "ACME", "value": n}, "id": str(n)}
        for n in (1, 2, 3)
    ]
    assert result["stream"]["events"] == 3
    assert result["stream"]["complete"] is False
    assert result["stream"]["stopped"] == "event limit"
    assert result["took"] < 5
    assert server.hits == ["/events"]  # delivered events: never re-sent
    assert server.seen[0]["Accept"] == "text/event-stream"


@pytest.mark.parametrize("path, at_least", [("/events", 2), ("/quiet", 1)])
@pytest.mark.asyncio
async def test_time_limit_ends_a_busy_and_a_silent_stream(
    server: ThreadingHTTPServer, tmp_path: Path, path: str, at_least: int
) -> None:
    result = await _run(server, tmp_path, path, max_events=1000, max_seconds=0.5)

    assert result["outcome"] == "success"
    assert result["stream"]["stopped"] == "time limit"
    assert result["stream"]["complete"] is False
    assert len(result["events"]) == result["stream"]["events"] >= at_least
    assert 0.4 <= result["stream"]["seconds"] and result["took"] < 2.5  # /quiet holds on for 3 s


@pytest.mark.asyncio
async def test_only_a_stream_the_server_closed_is_complete(
    server: ThreadingHTTPServer, tmp_path: Path
) -> None:
    result = await _run(server, tmp_path, "/closing")

    assert [e["id"] for e in result["events"]] == ["1", "2", "3"]
    assert result["stream"]["complete"] is True
    assert result["stream"]["stopped"] == "server closed"


# --- a reply that is not a stream is never an empty stream ---


@pytest.mark.parametrize(
    "path, outcome, says",
    [
        ("/login", "auth_required", "login page"),
        ("/page", "unexpected_response", "Expected an event stream but got text/html"),
        ("/denied", "auth_required", "401"),
        ("/changed", "unexpected_response", "none of the fields seen at discovery"),
    ],
)
@pytest.mark.asyncio
async def test_a_non_stream_reply_is_classified(
    server: ThreadingHTTPServer, tmp_path: Path, path: str, outcome: str, says: str
) -> None:
    result = await _run(server, tmp_path, path)

    assert result["outcome"] == outcome
    assert says in result["error"]
    assert "stream" not in result or path == "/changed"
    assert server.hits == [path]


@pytest.mark.asyncio
async def test_a_refused_stream_is_retried_within_the_rate_limit_budget(
    server: ThreadingHTTPServer, tmp_path: Path
) -> None:
    result = await _run(server, tmp_path, "/busy", max_events=2)

    assert result["outcome"] == "success" and len(result["events"]) == 2
    assert result["rate_limit"]["attempts"] == 2
    assert server.hits == ["/busy", "/busy"]


# --- the seams: generated client, tests, pagination, HAR, headers, router, CLI ---


def test_generated_clients_and_tests_skip_a_stream_endpoint(
    server: ThreadingHTTPServer, tmp_path: Path
) -> None:
    """A client method would call ``response.json()`` on a body that never ends."""
    plain = EndpointInfo(
        method="GET", path_pattern="/items", response_content_type="application/json"
    )
    base = f"http://127.0.0.1:{server.server_address[1]}"
    api = DiscoveredAPI(site_url=base, base_url=base, endpoints=[_endpoint("/events"), plain])
    spec = generate_openapi_spec(api)
    site = SiteEntry(
        domain="local.test",
        base_url=base,
        actions=[
            SiteAction(name="get_events", tier=Tier.API, endpoint=_endpoint("/events")),
            SiteAction(name="get_items", tier=Tier.API, endpoint=plain),
        ],
    )

    client = generate_client_code(spec)
    tests = generate_test_code(site, tmp_path / "client.py", tmp_path / "test_client.py")

    assert spec["paths"]["/events"]["get"]["x-stream"] == STREAM  # still listed in the spec
    assert "def get_items(" in client and "def get_events(" not in client
    assert "get_items" in generate_js_client(spec)
    assert "get_events" not in generate_js_client(spec)
    assert "get_items" in tests and "get_events" not in tests
    compile(client, "client.py", "exec")


@pytest.mark.asyncio
async def test_the_generated_client_is_not_used_even_when_it_has_the_method(
    server: ThreadingHTTPServer, tmp_path: Path
) -> None:
    """A client generated before the endpoint was known to be a stream."""
    endpoint = _endpoint("/events")
    site = _site(server, endpoint, tmp_path)
    as_json = endpoint.model_copy(update={"stream": None})
    old_spec = generate_openapi_spec(
        DiscoveredAPI(site_url=site.base_url, base_url=site.base_url, endpoints=[as_json])
    )
    Path(site.client_module_path).write_text(generate_client_code(old_spec))
    get_config().stream.max_events = 2

    result = await DirectAPIExecutor().execute(site, endpoint, {})

    assert result["transport"] == "http" and result["stream"]["events"] == 2


@pytest.mark.asyncio
async def test_all_pages_is_rejected_before_dispatch(
    server: ThreadingHTTPServer, tmp_path: Path
) -> None:
    endpoint = _endpoint("/events").model_copy(
        update={"pagination": {"style": "page", "param": "page"}}
    )
    site = _site(server, endpoint, tmp_path)

    result = await DirectAPIExecutor().execute_all_pages(site, endpoint, {})

    assert result["outcome"] == "failed" and result["dispatched"] is False
    assert result["invalid_arguments"] is True and "event stream" in result["error"]
    assert server.hits == []


@pytest.mark.asyncio
async def test_har_has_one_entry_with_the_bytes_read_and_headers_apply(
    server: ThreadingHTTPServer, tmp_path: Path
) -> None:
    endpoint = _endpoint("/events")
    site = _site(server, endpoint, tmp_path)
    get_config().stream.max_events = 2
    recorder = HarRecorder(tmp_path / "stream.har")
    token = extra_headers.set({"X-Token": "s3cret"})
    try:
        started = time.monotonic()
        result = await DirectAPIExecutor(har=recorder).execute(site, endpoint, {"since": "5"})
    finally:
        extra_headers.reset(token)
    recorder.save()

    assert result["stream"]["events"] == 2
    assert time.monotonic() - started < 5  # the recorder did not buffer the endless body
    assert server.hits == ["/events?since=5"]  # an unrecorded argument is forwarded
    assert server.seen[0]["X-Token"] == "s3cret"
    (entry,) = json.loads((tmp_path / "stream.har").read_text())["log"]["entries"]
    assert entry["response"]["status"] == 200
    assert entry["response"]["content"]["mimeType"] == "text/event-stream"
    assert entry["response"]["bodySize"] == entry["response"]["content"]["size"] > 0
    assert "s3cret" not in json.dumps(entry)


@pytest.mark.asyncio
async def test_router_records_the_run_and_never_tries_another_tier(
    server: ThreadingHTTPServer, tmp_path: Path
) -> None:
    class _Browser:
        calls = 0

        async def execute_action(self, *args: object) -> dict:
            type(self).calls += 1
            return {"outcome": "success"}

    registry = SiteRegistry(tmp_path / "t.db")
    registry.add_site(_site(server, _endpoint("/events"), tmp_path))
    get_config().stream.max_events = 2
    router = Router(registry)
    router._browser = _Browser()  # type: ignore[assignment]

    result = await router.execute("local.test", "watch", {})
    rejected = await router.execute("local.test", "watch", {}, all_pages=True)

    assert result["stream"]["events"] == 2  # the hint survived the registry
    assert rejected["dispatched"] is False
    action = registry.get_site("local.test").actions[0]
    assert (action.success_count, action.failure_count) == (1, 0)
    assert _Browser.calls == 0 and server.hits == ["/events"]
    registry.close()


def test_cli_bounds_and_the_incomplete_note(server: ThreadingHTTPServer, tmp_path: Path) -> None:
    SiteRegistry(get_config().db_path).add_site(_site(server, _endpoint("/events"), tmp_path))
    args = ["run", "local.test", "watch", "--json"]

    by_events = CliRunner().invoke(cli.app, [*args, "--max-events", "2"])
    by_time = CliRunner().invoke(cli.app, [*args, "--max-events", "999", "--max-seconds", "0.4"])
    all_pages = CliRunner().invoke(cli.app, [*args, "--all-pages"])
    in_session = CliRunner().invoke(cli.app, [*args, "--max-events", "2", "--session", "s"])

    assert by_events.exit_code == 0, by_events.output
    assert json.loads(by_events.stdout)["stream"]["stopped"] == "event limit"
    assert len(json.loads(by_events.stdout)["events"]) == 2
    assert "read stopped (event limit)" in by_events.stderr
    assert json.loads(by_time.stdout)["stream"]["stopped"] == "time limit"
    assert json.loads(by_time.stdout)["stream"]["seconds"] < 2  # not the configured 10 s
    assert all_pages.exit_code == 1 and json.loads(all_pages.stdout)["dispatched"] is False
    assert in_session.exit_code == 2
    assert len(server.hits) == 2
