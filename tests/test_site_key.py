"""Sites on one host but different ports are different sites (issue #44)."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterator
from unittest.mock import AsyncMock

import pytest
from typer.testing import CliRunner

from site2cli import cli
from site2cli.auth.cookies import CookieManager
from site2cli.auth.manager import AuthManager
from site2cli.config import get_config, reset_config
from site2cli.discovery.trace import save_trace
from site2cli.models import (
    CapturedExchange,
    CapturedRequest,
    CapturedResponse,
    EndpointInfo,
    SiteAction,
    SiteEntry,
)
from site2cli.registry import SiteRegistry, site_key
from site2cli.router import Router


@pytest.fixture(autouse=True)
def _isolate_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    reset_config()
    yield
    reset_config()


def _serve(name: str) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = json.dumps({"app": name, "cookie": self.headers.get("Cookie", "")})
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *args: object) -> None:
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


@pytest.fixture
def two_apps() -> Iterator[tuple[str, str]]:
    """Two apps on the same host, told apart only by port."""
    servers = [_serve("shop"), _serve("admin")]
    yield tuple(f"http://127.0.0.1:{s.server_address[1]}" for s in servers)  # type: ignore
    for s in servers:
        s.shutdown()
        s.server_close()


def _discover(url: str, tmp_path: Path) -> None:
    """Run the real `discover` command offline, from a one-request trace."""
    exchange = CapturedExchange(
        request=CapturedRequest(method="GET", url=f"{url}/api/whoami"),
        response=CapturedResponse(
            status=200, content_type="application/json", body='{"app": "x"}'
        ),
    )
    trace = tmp_path / f"trace-{url.rsplit(':', 1)[1]}.json"
    save_trace([exchange], trace, site_url=url)
    result = CliRunner().invoke(cli.app, ["discover", url, "--replay", str(trace)])
    assert result.exit_code == 0, result.output


def _registry() -> SiteRegistry:
    return SiteRegistry(get_config().db_path)


def _run(domain: str) -> dict:
    result = CliRunner().invoke(cli.app, ["run", domain, "get_api_whoami", "--json"])
    return json.loads(result.stdout)


def test_two_ports_on_one_host_are_two_runnable_sites(
    two_apps: tuple[str, str], tmp_path: Path
) -> None:
    shop, admin = two_apps
    _discover(shop, tmp_path)
    _discover(admin, tmp_path)

    sites = {s.domain: s for s in _registry().list_sites()}
    assert set(sites) == {site_key(shop), site_key(admin)}
    assert sites[site_key(shop)].base_url == shop
    # Each keeps its own spec and client instead of sharing one file.
    assert sites[site_key(shop)].openapi_spec_path != sites[site_key(admin)].openapi_spec_path
    assert sites[site_key(shop)].client_module_path != sites[site_key(admin)].client_module_path

    assert _run(site_key(shop))["data"]["app"] == "shop"
    assert _run(site_key(admin))["data"]["app"] == "admin"
    # The bare host no longer says which app is meant.
    ambiguous = _run("127.0.0.1")
    assert ambiguous["outcome"] == "failed"
    assert sorted(ambiguous["candidates"]) == sorted(sites)


def test_bare_host_resolves_when_unambiguous(two_apps: tuple[str, str], tmp_path: Path) -> None:
    shop, _ = two_apps
    _discover(shop, tmp_path)
    assert _run("127.0.0.1")["data"]["app"] == "shop"
    # Results are recorded against the stored key, not the name that was typed.
    assert _registry().get_site(site_key(shop)).actions[0].success_count == 1


def test_default_port_and_scheme_do_not_change_the_key() -> None:
    assert site_key("https://example.com/path") == "example.com"
    assert site_key("https://example.com:443") == "example.com"
    assert site_key("http://example.com:80") == "example.com"
    assert site_key("http://localhost:7780") == "localhost:7780"
    assert site_key("https://example.com:8443") == "example.com:8443"


def _legacy_site(base_url: str) -> SiteEntry:
    """A row as older versions wrote it: keyed by hostname, port only in base_url."""
    endpoint = EndpointInfo(method="GET", path_pattern="/api/whoami")
    return SiteEntry(
        domain="127.0.0.1",
        base_url=base_url,
        actions=[SiteAction(name="get_api_whoami", endpoint=endpoint)],
    )


def test_legacy_bare_host_row_keeps_working(two_apps: tuple[str, str], tmp_path: Path) -> None:
    shop, admin = two_apps
    _registry().add_site(_legacy_site(shop))

    assert _run("127.0.0.1")["data"]["app"] == "shop"
    # The new spelling finds the old row too, so nothing has to be re-discovered.
    assert _run(site_key(shop))["data"]["app"] == "shop"

    # Re-discovering the same app updates the old row instead of forking it...
    _discover(shop, tmp_path)
    assert [s.domain for s in _registry().list_sites()] == ["127.0.0.1"]
    # ...and a second app on another port gets its own key next to it.
    _discover(admin, tmp_path)
    assert {s.domain for s in _registry().list_sites()} == {"127.0.0.1", site_key(admin)}
    assert _run("127.0.0.1")["data"]["app"] == "shop"
    assert _run(site_key(admin))["data"]["app"] == "admin"


def test_cookies_are_stored_per_host_and_sent_to_a_port_keyed_site(
    two_apps: tuple[str, str], tmp_path: Path
) -> None:
    shop, _ = two_apps
    _discover(shop, tmp_path)
    cookies = CookieManager()
    # Cookies ignore ports, so the port-keyed site and the bare host share a jar.
    cookies.set(site_key(shop), "sid", "abc")
    assert cookies.list("127.0.0.1")[0]["domain"] == "127.0.0.1"
    assert AuthManager().get_cookies(site_key(shop)) == cookies.list("127.0.0.1")

    assert _run(site_key(shop))["data"]["cookie"] == "sid=abc"


@pytest.mark.asyncio
async def test_self_heal_recaptures_from_the_stored_base_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from site2cli.discovery.capture import TrafficCapture
    from site2cli.health.self_heal import SelfHealer

    registry = _registry()
    site = _legacy_site("http://127.0.0.1:7780")
    site.domain = "127.0.0.1:7780"
    registry.add_site(site)
    seen: dict = {}

    async def fake_capture(self: TrafficCapture, url: str, **kwargs: object) -> list:
        seen.update(url=url, target=self.target_domain)
        return []

    monkeypatch.setattr(TrafficCapture, "capture_page_traffic", fake_capture)
    await SelfHealer(registry).diagnose_and_repair("127.0.0.1:7780", "get_api_whoami")

    assert seen == {"url": "http://127.0.0.1:7780", "target": "127.0.0.1"}


@pytest.mark.asyncio
async def test_unknown_site_fallback_keeps_a_given_scheme() -> None:
    router = Router(_registry())
    router._browser.execute_action = AsyncMock(return_value={"outcome": "failed"})

    await router.execute("http://127.0.0.1:7780", "look around", {})
    await router.execute("example.com", "look around", {})

    urls = [call.args[0] for call in router._browser.execute_action.call_args_list]
    assert urls == ["http://127.0.0.1:7780", "https://example.com"]


def _trace(tmp_path: Path, url: str) -> str:
    exchange = CapturedExchange(
        request=CapturedRequest(method="GET", url=url),
        response=CapturedResponse(
            status=200, body='{"items": []}', content_type="application/json"
        ),
    )
    return str(save_trace([exchange], tmp_path / "t.json"))


def test_discover_refuses_to_repoint_a_legacy_row_at_another_port(tmp_path: Path) -> None:
    registry = SiteRegistry(get_config().db_path)
    registry.add_site(SiteEntry(domain="localhost", base_url="http://localhost:7780"))
    registry.close()

    result = CliRunner().invoke(
        cli.app,
        ["discover", "http://localhost/", "--replay", _trace(tmp_path, "http://localhost/api/x")]
        + ["--no-enhance"],
    )

    assert result.exit_code == 1 and "already registered" in result.output
    registry = SiteRegistry(get_config().db_path)
    assert registry.get_site("localhost").base_url == "http://localhost:7780"
    registry.close()


def test_legacy_row_matches_whatever_the_case_of_its_host(tmp_path: Path) -> None:
    registry = SiteRegistry(tmp_path / "r.db")
    registry.add_site(SiteEntry(domain="localhost", base_url="http://LOCALHOST:7780"))
    assert registry.matching_sites("localhost:7780") == ["localhost"]
    registry.close()


def test_ipv6_host_keeps_its_cookies_and_logout_clears_legacy_files() -> None:
    mgr = CookieManager()
    mgr.set("::1", "sid", "v")
    assert mgr.list("::1")[0]["domain"] == "::1"

    legacy = mgr._cookie_dir / "localhost:7780.cookies.json"
    legacy.write_text("[]")
    mgr.clear("localhost:7780")
    assert not legacy.exists()
