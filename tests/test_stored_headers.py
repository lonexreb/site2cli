"""Issue #48: a request header configured once per site (`auth header set`)."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterator

import pytest
from typer.testing import CliRunner

from site2cli.auth.manager import AuthManager
from site2cli.cli import app
from site2cli.config import extra_headers, get_config, reset_config
from site2cli.discovery.client_generator import generate_client_code
from site2cli.models import EndpointInfo, SiteAction, SiteEntry, Tier
from site2cli.registry import SiteRegistry, site_key
from site2cli.router import Router
from site2cli.tiers.direct_api import DirectAPIExecutor

SECRET = "admin:s3cret-stored-48"
NAME = "X-Test-Login"
HEADER = f"{NAME}: {SECRET}"


@pytest.fixture(autouse=True)
def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict]:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    reset_config()
    store: dict = {}
    keyring = "site2cli.auth.manager.keyring."
    monkeypatch.setattr(keyring + "set_password", lambda s, k, v: store.__setitem__((s, k), v))
    monkeypatch.setattr(keyring + "get_password", lambda s, k: store.get((s, k)))
    monkeypatch.setattr(keyring + "delete_password", lambda s, k: store.pop((s, k), None))
    yield store
    extra_headers.set({})
    reset_config()


class _Server:
    """A local site. `other` is where its /out redirect and its page's image point."""

    def __init__(self, gated: bool) -> None:
        self.seen: list[tuple[str, str | None]] = []  # (path, X-Test-Login as received)
        self.other = ""
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                got = self.headers.get(NAME)
                outer.seen.append((self.path, got))
                location = None
                if gated and got != SECRET:
                    status, body, ctype = 401, '{"error": "login required"}', "application/json"
                elif self.path == "/out":
                    status, body, ctype, location = 302, "", "text/plain", outer.other + "/landed"
                elif self.path == "/":
                    status, ctype = 200, "text/html"
                    body = (
                        "<html><h1>Gated dashboard</h1>"
                        f"<img src='{outer.other}/pixel'><img src='/out'>"
                        "<script>fetch('/api/items')</script></html>"
                    )
                else:
                    status, body, ctype = 200, '{"rows": [1]}', "application/json"
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                if location:
                    self.send_header("Location", location)
                self.end_headers()
                self.wfile.write(body.encode())

            def log_message(self, *args: object) -> None:
                pass

        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._srv.server_address[1]}"
        threading.Thread(target=self._srv.serve_forever, daemon=True).start()

    def close(self) -> None:
        self._srv.shutdown()
        self._srv.server_close()


@pytest.fixture
def servers() -> Iterator[tuple[_Server, _Server]]:
    """The gated site, and a second app on the same host but another port."""
    site, other = _Server(gated=True), _Server(gated=False)
    site.other = other.url
    yield site, other
    site.close()
    other.close()


def _site(base_url: str, tmp_path: Path, use_client: bool, domain: str = "local.test") -> SiteEntry:
    endpoint = EndpointInfo(
        method="GET",
        path_pattern="/api/items",
        description="items",
        response_content_type="application/json",
    )
    site = SiteEntry(
        domain=domain,
        base_url=base_url,
        actions=[SiteAction(name="items", tier=Tier.API, endpoint=endpoint)],
    )
    if use_client:
        spec = {"info": {"title": "L"}, "paths": {"/api/items": {"get": {"operationId": "items"}}}}
        path = tmp_path / f"client_{domain.replace('.', '_')}.py"
        path.write_text(generate_client_code(spec))
        site.client_module_path = str(path)
    return site


def _register(*sites: SiteEntry) -> None:
    registry = SiteRegistry(get_config().db_path)
    for site in sites:
        registry.add_site(site)
    registry.close()


def test_values_live_in_the_keyring_and_names_in_the_index(_isolate: dict) -> None:
    auth = AuthManager()
    auth.store_header("localhost:7780", NAME, "old")
    auth.store_header("localhost:7780", NAME.lower(), SECRET)  # same header: replaced
    auth.store_header("localhost:7780", "X-Flag", "on")

    assert auth.header_names("localhost:7780") == ["X-Flag", NAME.lower()]
    assert auth.get_headers("localhost:7780") == {"X-Flag": "on", NAME.lower(): SECRET}
    assert SECRET in _isolate.values()
    assert auth.get_headers("localhost:7770") == {}  # another port is another site
    assert auth.get_headers("localhost") == {}
    for path in (get_config().data_dir).rglob("*"):
        assert not path.is_file() or SECRET.encode() not in path.read_bytes(), path

    assert auth.remove_header("localhost:7780", "x-flag") is True
    assert auth.remove_header("localhost:7780", "x-flag") is False
    auth.clear_auth("localhost:7780")
    assert auth.get_headers("localhost:7780") == {}
    assert not any(":header:" in key for _, key in _isolate)


@pytest.mark.asyncio
@pytest.mark.parametrize("use_client", [False, True])
async def test_direct_api_sends_a_stored_header_to_its_site_only(
    servers: tuple[_Server, _Server], tmp_path: Path, use_client: bool
) -> None:
    gated, other = servers
    site = _site(gated.url, tmp_path, use_client)
    neighbour = _site(other.url, tmp_path, use_client, domain="other.test")
    endpoint = site.actions[0].endpoint
    assert endpoint is not None

    assert (await DirectAPIExecutor().execute(site, endpoint, {}))["outcome"] != "success"

    AuthManager().store_header(site_key(gated.url), NAME, SECRET)
    result = await DirectAPIExecutor().execute(site, endpoint, {})
    assert result["transport"] == ("generated_client" if use_client else "http")
    assert result["outcome"] == "success" and result["data"] == {"rows": [1]}
    assert SECRET not in json.dumps(result, default=str)

    # Same host, different port: a different site, which must not receive it.
    await DirectAPIExecutor().execute(neighbour, endpoint, {})
    assert other.seen == [("/api/items", None)]

    # An explicit --header of the same name wins over the stored one.
    extra_headers.set({NAME: "explicit"})
    await DirectAPIExecutor().execute(site, endpoint, {})
    assert gated.seen[-1] == ("/api/items", "explicit")


@pytest.mark.asyncio
async def test_router_sends_a_stored_header_with_no_cli_flag(
    servers: tuple[_Server, _Server], tmp_path: Path
) -> None:
    """The MCP server calls Router.execute directly: no command, no --header."""
    gated, _ = servers
    _register(_site(gated.url, tmp_path, use_client=False))
    AuthManager().store_header(site_key(gated.url), NAME, SECRET)

    registry = SiteRegistry(get_config().db_path)
    try:
        result = await Router(registry).execute("local.test", "items", {})
    finally:
        registry.close()
    assert result["outcome"] == "success" and result["data"] == {"rows": [1]}
    assert gated.seen[-1] == ("/api/items", SECRET)
    assert SECRET not in json.dumps(result, default=str)


def test_set_once_then_run_without_flags(servers: tuple[_Server, _Server], tmp_path: Path) -> None:
    gated, _ = servers
    _register(_site(gated.url, tmp_path, use_client=False))
    runner = CliRunner()

    denied = runner.invoke(app, ["run", "local.test", "items", "--json"])
    assert denied.exit_code == 1

    stored = runner.invoke(app, ["auth", "header", "set", "local.test", HEADER])
    assert stored.exit_code == 0, stored.output
    assert site_key(gated.url) in stored.output  # says which host and port it is bound to
    assert SECRET not in stored.output

    har = tmp_path / "run.har"
    result = runner.invoke(app, ["run", "local.test", "items", "--json", "--har", str(har)])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["data"] == {"rows": [1]}
    assert SECRET not in result.output
    assert NAME.lower() in har.read_text().lower()
    assert SECRET not in har.read_text()  # redacted by provenance, not by its name

    listed = runner.invoke(app, ["auth", "header", "list", "local.test"])
    assert NAME in listed.output and SECRET not in listed.output

    assert runner.invoke(app, ["auth", "logout", "local.test"]).exit_code == 0
    assert AuthManager().get_headers(site_key(gated.url)) == {}
    assert runner.invoke(app, ["run", "local.test", "items", "--json"]).exit_code == 1


def test_header_remove_and_malformed_input(servers: tuple[_Server, _Server]) -> None:
    gated, _ = servers
    runner = CliRunner()
    bad = runner.invoke(app, ["auth", "header", "set", gated.url, SECRET.replace(":", "")])
    assert bad.exit_code == 2 and "s3cret" not in bad.output

    prompted = runner.invoke(app, ["auth", "header", "set", gated.url], input=HEADER + "\n")
    assert prompted.exit_code == 0 and SECRET not in prompted.output
    assert AuthManager().get_headers(site_key(gated.url)) == {NAME: SECRET}

    assert runner.invoke(app, ["auth", "header", "remove", gated.url, NAME]).exit_code == 0
    assert runner.invoke(app, ["auth", "header", "remove", gated.url, NAME]).exit_code == 1
    assert AuthManager().get_headers(site_key(gated.url)) == {}


def test_scrape_uses_a_stored_header_and_drops_it_on_a_redirect_off_site(
    servers: tuple[_Server, _Server],
) -> None:
    gated, other = servers
    AuthManager().store_header(site_key(gated.url), NAME, SECRET)
    runner = CliRunner()

    result = runner.invoke(app, ["scrape", gated.url + "/", "--format", "text", "--full-page"])
    assert result.exit_code == 0, result.output
    assert "Gated dashboard" in result.output and SECRET not in result.output

    assert runner.invoke(app, ["scrape", gated.url + "/out", "--format", "text"]).exit_code == 0
    assert gated.seen[-1] == ("/out", SECRET)
    assert other.seen == [("/landed", None)]


def test_discover_after_set_once_keeps_the_value_on_its_site_and_out_of_everything_saved(
    servers: tuple[_Server, _Server], tmp_path: Path
) -> None:
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            pw.chromium.launch().close()
    except Exception as exc:  # package or browser binary missing
        pytest.skip(f"Chromium not available: {type(exc).__name__}")

    gated, other = servers
    runner = CliRunner()
    assert runner.invoke(app, ["auth", "header", "set", gated.url, HEADER]).exit_code == 0

    trace = tmp_path / "data" / "trace.json"
    result = runner.invoke(
        app, ["discover", gated.url + "/", "--no-enhance", "--save-trace", str(trace)]
    )
    assert result.exit_code == 0, result.output
    assert SECRET not in result.output
    assert "/api/items" in trace.read_text()
    assert NAME.lower() not in trace.read_text().lower()
    # Trace, spec, generated clients, report, registry and the header index all
    # live under the data dir.
    saved = [p for p in (tmp_path / "data").rglob("*") if p.is_file()]
    assert len(saved) > 3
    for path in saved:
        assert SECRET.encode() not in path.read_bytes(), path

    # The browser sent it to the site, and to nobody else: not to the other
    # host the page loads from, and not along a redirect that leaves the site.
    assert ("/api/items", SECRET) in gated.seen
    assert {path for path, _ in other.seen} >= {"/pixel", "/landed"}
    assert all(got is None for _, got in other.seen), other.seen

    # The discovered action now runs with no flag either.
    registry = SiteRegistry(get_config().db_path)
    action = registry.get_site(site_key(gated.url)).actions[0].name
    registry.close()
    ran = runner.invoke(app, ["run", site_key(gated.url), action, "--json"])
    assert ran.exit_code == 0, ran.output
    assert json.loads(ran.stdout)["data"] == {"rows": [1]}
    assert SECRET not in ran.output
