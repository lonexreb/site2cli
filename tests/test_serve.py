"""`site2cli serve` (issue #9): a local HTTP API over one site's actions.

The served site is a real local HTTP server, so "nothing was dispatched" is an observed
request count. The server under test handles each request on the test's own thread (the
registry's SQLite connection belongs to it) while a worker thread plays the client.
"""

from __future__ import annotations

import http.client
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from typer.testing import CliRunner

from site2cli import cli
from site2cli.models import EndpointInfo, ParameterInfo, SiteAction, SiteEntry, Tier
from site2cli.registry import SiteRegistry
from site2cli.router import Router
from site2cli.serve import ActionServer

UPSTREAM_TOKEN = "upstream-token-12345"
STORED_HEADER = "stored-header-secret"
COOKIE = "cookie-secret-value"


class _Upstream(BaseHTTPRequestHandler):
    def _serve(self) -> None:
        path = self.path.split("?")[0]
        self.server.hits.append(f"{self.command} {self.path}")  # type: ignore[attr-defined]
        payload: dict = {"items": [1, 2]}
        if path == "/echo":  # a "who am I" endpoint that repeats the credentials it was sent
            payload = {"seen": dict(self.headers.items())}
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = _serve  # noqa: N815

    def log_message(self, *args: object) -> None:
        pass


class _Auth:
    def get_auth_headers(self, *a: object) -> dict:
        return {"Authorization": f"Bearer {UPSTREAM_TOKEN}"}

    def get_headers(self, *a: object) -> dict:
        return {"X-Api-Key": STORED_HEADER}

    def get_httpx_cookies(self, *a: object) -> httpx.Cookies:
        return httpx.Cookies({"sid": COOKIE})


class _Browser:
    async def execute_action(self, *a: object) -> dict:
        return {"error": "browser unavailable in tests"}


def _site(base: str) -> SiteEntry:
    def action(name: str, method: str, path: str, example: dict) -> SiteAction:
        ep = EndpointInfo(
            method=method,
            path_pattern=path,
            parameters=[ParameterInfo(name="q")],
            response_content_type="application/json",
            example_response=example,
        )
        return SiteAction(name=name, tier=Tier.API, endpoint=ep)

    return SiteEntry(
        domain="local.test",
        base_url=base,
        actions=[
            action("list_items", "GET", "/items", {"items": [1]}),
            action("whoami", "GET", "/echo", {"seen": {}}),
            action("create_item", "POST", "/items", {"items": [1]}),
        ],
    )


@pytest.fixture
def upstream():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
    srv.hits = []  # type: ignore[attr-defined]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def serve(tmp_path, upstream):
    registry = SiteRegistry(tmp_path / "t.db")
    registry.add_site(_site(f"http://127.0.0.1:{upstream.server_address[1]}"))
    servers: list[ActionServer] = []

    def start(**options: bool) -> ActionServer:
        router = Router(registry)
        router._direct_api._auth = _Auth()
        router._browser = _Browser()
        servers.append(ActionServer(registry, "local.test", router=router, **options))
        return servers[-1]

    yield start
    for srv in servers:
        srv.server_close()
    registry.close()


def _client(port: int, method: str, path: str, headers: dict, body: bytes | None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, resp.read().decode()
    finally:
        conn.close()


_DEFAULT = object()


def call(
    srv: ActionServer,
    path: str,
    *,
    method: str = "GET",
    token: object = _DEFAULT,
    host: str | None = None,
    body: object = None,
) -> tuple[int, dict, str]:
    """One request to the server under test: (status, headers, body text)."""
    port = srv.server_address[1]
    headers = {"Host": host or f"127.0.0.1:{port}"}
    if token is not None:
        headers["Authorization"] = f"Bearer {srv.token if token is _DEFAULT else token}"
    data = None if body is None else json.dumps(body).encode()
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(_client, port, method, path, headers, data)
        srv.handle_request()
        return future.result()


def test_binds_loopback_only_and_offers_no_bind_option(serve):
    assert serve().server_address[0] == "127.0.0.1"
    command = next(c for c in cli.app.registered_commands if c.callback is cli.serve)
    assert set(command.callback.__annotations__) - {"return"} == {"site", "port", "allow_writes"}


def test_read_action_runs_through_the_router(serve, upstream):
    status, _, text = call(serve(), "/actions/list_items?q=tea")
    assert status == 200
    assert json.loads(text)["data"] == {"items": [1, 2]}
    assert upstream.hits == ["GET /items?q=tea"]


@pytest.mark.parametrize("token", [None, "wrong", ""])
def test_missing_or_wrong_token_is_401_before_any_action(serve, upstream, token):
    srv = serve()
    assert len(srv.token) >= 32
    for path in ("/", "/actions/list_items"):
        assert call(srv, path, token=token)[0] == 401
    assert upstream.hits == []


def test_tokens_differ_between_servers(serve):
    assert serve().token != serve().token


def test_foreign_host_is_rejected_and_no_cors_headers_are_sent(serve, upstream):
    srv = serve()
    port = srv.server_address[1]
    # Right token, but the Host a rebinding page would send (and a wrong port).
    for host in ("evil.example", f"evil.example:{port}", "127.0.0.1", f"localhost:{port + 1}"):
        status, headers, _ = call(srv, "/actions/list_items", host=host)
        assert status == 403, host
        assert not [h for h in headers if h.startswith("access-control")]
    assert upstream.hits == []
    status, headers, _ = call(srv, "/actions/list_items", host=f"localhost:{port}")
    assert status == 200
    assert not [h for h in headers if h.startswith("access-control")]


def test_write_action_is_403_unless_allow_writes(serve, upstream):
    status, _, text = call(serve(), "/actions/create_item", method="POST", body={"q": "x"})
    assert status == 403 and "--allow-writes" in text
    assert upstream.hits == []
    status, _, _ = call(
        serve(allow_writes=True), "/actions/create_item", method="POST", body={"q": "x"}
    )
    assert status == 200
    assert len(upstream.hits) == 1 and upstream.hits[0].startswith("POST /items")


def test_action_without_endpoint_counts_as_a_write(serve, tmp_path):
    srv = serve()
    site = srv.registry.get_site("local.test")
    site.actions.append(SiteAction(name="click_around", tier=Tier.BROWSER))
    srv.registry.add_site(site)
    assert call(srv, "/actions/click_around")[0] == 403


def test_unknown_action_is_404_and_unknown_argument_is_400(serve, upstream):
    srv = serve()
    status, _, text = call(srv, "/actions/nope")
    assert status == 404 and "list_items" in text
    assert call(srv, "/elsewhere")[0] == 404
    status, _, text = call(srv, "/actions/list_items?q=a&admin=1")
    assert status == 400 and "admin" in text
    status, _, _ = call(srv, "/actions/list_items", method="POST", body={"extra": 1})
    assert status == 400
    assert call(srv, "/actions/list_items", method="POST", body=["q"])[0] == 400
    assert upstream.hits == []


def test_responses_never_contain_stored_credentials(serve, upstream):
    srv = serve()
    status, _, text = call(srv, "/actions/whoami")
    assert status == 200
    assert upstream.hits == ["GET /echo"]
    assert "[redacted]" in text  # the upstream did echo them
    for secret in (UPSTREAM_TOKEN, STORED_HEADER, COOKIE):
        assert secret not in text
    listing = call(srv, "/")[2]
    for secret in (UPSTREAM_TOKEN, STORED_HEADER, COOKIE, srv.token):
        assert secret not in listing


def test_index_lists_actions_and_marks_writes(serve):
    status, _, text = call(serve(), "/")
    assert status == 200
    actions = {a["name"]: a for a in json.loads(text)["actions"]}
    assert actions["list_items"]["write"] is False
    assert actions["create_item"]["write"] is True
    assert actions["list_items"]["arguments"]["q"]["in"] == "query"


def test_cli_prints_the_token_once_and_refuses_unknown_sites(serve, monkeypatch):
    srv = serve()
    monkeypatch.setattr(cli, "_get_registry", lambda: srv.registry)
    started: list[ActionServer] = []
    monkeypatch.setattr(ActionServer, "serve_forever", lambda self: started.append(self))
    result = CliRunner().invoke(cli.app, ["serve", "local.test", "--port", "0"])
    assert result.exit_code == 0, result.output
    assert started[0].server_address[0] == "127.0.0.1" and started[0].allow_writes is False
    assert result.output.count(started[0].token) == 1
    assert "1 write action(s) refused" in result.output
    assert CliRunner().invoke(cli.app, ["serve", "nope.test"]).exit_code == 1
