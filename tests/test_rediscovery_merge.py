"""Re-running discover on another page of a site must merge, not replace (#46)."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterator

import httpx
import pytest
from typer.testing import CliRunner

from site2cli.cli import _get_registry, app
from site2cli.config import reset_config
from site2cli.discovery.trace import save_trace
from site2cli.models import (
    CapturedExchange,
    CapturedRequest,
    CapturedResponse,
    SiteAction,
    Transport,
)
from site2cli.registry import site_key

GRID = "get_admin_mui_index_render"


@pytest.fixture(autouse=True)
def _isolate_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    reset_config()
    yield
    reset_config()


class _Admin(BaseHTTPRequestHandler):
    """One grid endpoint shared by every page, selected by ``namespace``."""

    def do_GET(self) -> None:  # noqa: N802
        body = json.dumps({"path": self.path, "items": [{"id": 1}]})
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def base_url() -> Iterator[str]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Admin)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def _discover_page(base_url: str, tmp_path: Path, page: str, paths: list[str]) -> None:
    """Discover one page from the requests it really makes to the fixture."""
    exchanges = []
    for path in paths:
        resp = httpx.get(base_url + path)
        exchanges.append(
            CapturedExchange(
                request=CapturedRequest(method="GET", url=base_url + path),
                response=CapturedResponse(
                    status=resp.status_code,
                    body=resp.text,
                    content_type=resp.headers["content-type"],
                ),
            )
        )
    trace = save_trace(exchanges, tmp_path / f"{page}.json")
    result = CliRunner().invoke(
        app, ["discover", f"{base_url}/admin/{page}/", "--replay", str(trace), "--no-enhance"]
    )
    assert result.exit_code == 0, result.output


def _actions() -> dict[str, SiteAction]:
    site = _get_registry().get_site("127.0.0.1")
    assert site is not None
    return {a.name: a for a in site.actions}


def test_second_page_merges_into_the_existing_action(base_url: str, tmp_path: Path) -> None:
    render = "/admin/mui/index/render/"
    _discover_page(
        base_url,
        tmp_path,
        "customer",
        [f"{render}?namespace=customer_listing&search=a", "/api/customers"],
    )
    registry = _get_registry()
    for _ in range(8):
        registry.record_action_result(site_key(base_url), GRID, success=True)
    registry.record_action_result(site_key(base_url), GRID, success=False)
    registry.update_action_transport(site_key(base_url), GRID, Transport.HTTP_VERIFIED)

    _discover_page(
        base_url,
        tmp_path,
        "sales",
        [f"{render}?namespace=sales_order_grid&paging=2", "/api/orders"],
    )

    actions = _actions()
    assert set(actions) == {GRID, "get_api_customers", "get_api_orders"}
    grid = actions[GRID]
    assert (grid.success_count, grid.failure_count) == (8, 1)
    assert grid.transport is Transport.HTTP_VERIFIED
    assert grid.endpoint is not None
    assert [p.name for p in grid.endpoint.parameters] == ["namespace", "search", "paging"]
    assert actions["get_api_orders"].transport is Transport.HTTP_CANDIDATE

    site = registry.get_site("127.0.0.1")
    assert site is not None and site.openapi_spec_path and site.client_module_path
    spec = json.loads(Path(site.openapi_spec_path).read_text())
    assert set(spec["paths"]) == {render, "/api/customers", "/api/orders"}
    assert [p["name"] for p in spec["paths"][render]["get"]["parameters"]] == [
        "namespace",
        "search",
        "paging",
    ]
    for client_path in (site.client_module_path, site.client_module_path[:-3] + ".mjs"):
        client = Path(client_path).read_text()
        for name in actions:
            assert name in client, f"{name} missing from {client_path}"


def test_explicit_browser_requirement_survives_rediscovery(
    base_url: str, tmp_path: Path
) -> None:
    _discover_page(base_url, tmp_path, "customer", ["/api/customers"])
    _get_registry().update_action_transport(
        site_key(base_url), "get_api_customers", Transport.BROWSER_REQUIRED
    )
    _discover_page(base_url, tmp_path, "customer", ["/api/customers"])
    assert _actions()["get_api_customers"].transport is Transport.BROWSER_REQUIRED


def test_another_port_on_the_host_is_not_merged_into(base_url: str, tmp_path: Path) -> None:
    """A bare host resolves to the only site on it; discovery must not merge across ports."""
    _discover_page(base_url, tmp_path, "customer", ["/api/customers"])
    exchange = CapturedExchange(
        request=CapturedRequest(method="GET", url="http://127.0.0.1/api/orders"),
        response=CapturedResponse(
            status=200, body='{"items": []}', content_type="application/json"
        ),
    )
    trace = save_trace([exchange], tmp_path / "plain.json")
    result = CliRunner().invoke(
        app, ["discover", "http://127.0.0.1/", "--replay", str(trace), "--no-enhance"]
    )
    assert result.exit_code == 0, result.output
    registry = _get_registry()
    plain = registry.get_site("127.0.0.1")
    ported = registry.get_site(site_key(base_url))
    assert plain is not None and ported is not None
    assert [a.name for a in plain.actions] == ["get_api_orders"]
    assert [a.name for a in ported.actions] == ["get_api_customers"]
