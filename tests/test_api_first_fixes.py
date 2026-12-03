"""Regressions found driving a real admin site API-first (tracking issue #52)."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterator
from unittest.mock import AsyncMock, MagicMock

import pytest

from site2cli.config import reset_config
from site2cli.discovery.client_generator import generate_client_code
from site2cli.models import EndpointInfo, ParameterInfo, SiteEntry
from site2cli.router import Router
from site2cli.tiers.direct_api import DirectAPIExecutor


@pytest.fixture(autouse=True)
def _isolate_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    reset_config()
    yield
    reset_config()


class _Site(BaseHTTPRequestHandler):
    """Serves JSON only to clients that ask for it, like a page/data endpoint."""

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/":
            body, ctype = "<html><script>fetch('/items')</script></html>", "text/html"
        elif "json" in self.headers.get("Accept", "") or self.path == "/items":
            body, ctype = '{"rows": [1]}', "application/json"
        else:
            body, ctype = "<html>grid page</html>", "text/html"
        self.send_response(200)
        self.send_header("Content-Type", ctype)  # HTTP/1.1: casing is preserved
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def base_url() -> Iterator[str]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Site)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


@pytest.mark.asyncio
@pytest.mark.parametrize("use_client", [False, True])
async def test_json_endpoint_is_asked_for_json(
    base_url: str, tmp_path: Path, use_client: bool
) -> None:
    endpoint = EndpointInfo(
        method="GET",
        path_pattern="/grid",
        description="grid",
        response_content_type="application/json",
    )
    site = SiteEntry(domain="local.test", base_url=base_url)
    if use_client:
        spec = {"info": {"title": "L"}, "paths": {"/grid": {"get": {"operationId": "grid"}}}}
        path = tmp_path / "client.py"
        path.write_text(generate_client_code(spec))
        site.client_module_path = str(path)
    result = await DirectAPIExecutor().execute(site, endpoint, {})
    assert result["transport"] == ("generated_client" if use_client else "http")
    assert result["data"] == {"rows": [1]}


def test_run_json_output_is_parseable(monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner

    from site2cli import cli

    payload = {"outcome": "success", "data": {"text": "[red]x[/red] " + "long " * 100}}

    async def fake_execute(self: Router, domain: str, action: str, params: dict) -> dict:
        return payload

    monkeypatch.setattr(Router, "execute", fake_execute)
    result = CliRunner().invoke(cli.app, ["run", "local.test", "act", "--json"])
    assert result.exit_code == 0
    assert json.loads(result.stdout) == payload


@pytest.mark.asyncio
async def test_llm_failure_is_reported_not_swallowed(monkeypatch: pytest.MonkeyPatch) -> None:
    anthropic = pytest.importorskip("anthropic")
    from site2cli.tiers.browser_explorer import BrowserExplorer

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    llm = MagicMock()
    llm.messages.create.side_effect = RuntimeError("401 invalid x-api-key")
    monkeypatch.setattr(anthropic, "Anthropic", lambda **kw: llm)
    monkeypatch.setattr(
        "site2cli.browser.detectors.detect_auth_page", AsyncMock(side_effect=OSError)
    )
    monkeypatch.setattr("site2cli.browser.a11y.extract_a11y_tree", AsyncMock(return_value=[]))
    page = AsyncMock(url="http://local.test/")
    page.evaluate.return_value = []
    page.title.return_value = "t"

    result = await BrowserExplorer()._llm_driven_interaction(page, "goal")

    assert result["outcome"] == "failed"
    assert "401 invalid x-api-key" in result["error"]


@pytest.mark.asyncio
async def test_capture_sees_json_with_capitalised_content_type(base_url: str) -> None:
    try:
        from playwright.async_api import async_playwright

        async with async_playwright() as pw:
            await (await pw.chromium.launch()).close()
    except Exception as exc:  # package or browser binary missing
        pytest.skip(f"Chromium not available: {type(exc).__name__}")
    from site2cli.discovery.capture import TrafficCapture

    exchanges = await TrafficCapture("127.0.0.1").capture_page_traffic(
        base_url + "/", duration_seconds=1
    )
    assert any(e.request.url.endswith("/items") for e in exchanges)


class _Echo(BaseHTTPRequestHandler):
    hits = 0

    def _serve(self) -> None:
        type(self).hits += 1
        body = json.dumps({"path": self.path}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = _serve  # noqa: N815

    def log_message(self, *args: object) -> None:
        pass


@pytest.mark.asyncio
async def test_undiscovered_arguments_are_never_dropped() -> None:
    """Issue #41: a filter discovery never saw was ignored and reported as success."""
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Echo)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        site = SiteEntry(domain="local.test", base_url=f"http://127.0.0.1:{srv.server_address[1]}")
        known = [ParameterInfo(name="namespace")]
        args = {"namespace": "orders", "filters[status]": "complete"}

        get = EndpointInfo(method="GET", path_pattern="/grid", parameters=known)
        result = await DirectAPIExecutor().execute(site, get, args)
        assert result["data"] == {"path": "/grid?namespace=orders&filters%5Bstatus%5D=complete"}

        post = EndpointInfo(method="POST", path_pattern="/grid", parameters=known)
        result = await DirectAPIExecutor().execute(site, post, args)
        assert result["outcome"] == "failed" and result["dispatched"] is False
        assert "filters[status]" in result["error"] and "namespace" in result["error"]
        assert _Echo.hits == 1  # the POST never left the process
    finally:
        srv.shutdown()
        srv.server_close()


class _Record(BaseHTTPRequestHandler):
    seen: list[tuple[str, str, str]] = []

    def _serve(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        type(self).seen.append((self.command, self.path, self.rfile.read(length).decode()))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    do_GET = do_POST = _serve  # noqa: N815

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def recorder() -> Iterator[str]:
    _Record.seen = []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Record)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


@pytest.mark.asyncio
async def test_generated_client_is_used_and_sends_original_names(
    recorder: str, tmp_path: Path
) -> None:
    """Issue #42: no description meant no client; the client sent sanitised names."""
    from site2cli.discovery.spec_generator import generate_openapi_spec
    from site2cli.models import DiscoveredAPI

    grid = EndpointInfo(  # as left by `discover --no-enhance`: no description
        method="GET",
        path_pattern="/mui/index/render",
        parameters=[ParameterInfo(name="paging[pageSize]"), ParameterInfo(name="isAjax")],
    )
    save = EndpointInfo(
        method="POST",
        path_pattern="/orders/{orderId}/note",
        parameters=[
            ParameterInfo(name="orderId", location="path", required=True),
            ParameterInfo(name="formKey", location="body"),
        ],
    )
    spec = generate_openapi_spec(
        DiscoveredAPI(site_url=recorder, base_url=recorder, endpoints=[grid, save])
    )
    client_path = tmp_path / "client.py"
    client_path.write_text(generate_client_code(spec))
    site = SiteEntry(domain="local.test", base_url=recorder, client_module_path=str(client_path))
    executor = DirectAPIExecutor()

    result = await executor.execute(site, grid, {"paging[pageSize]": 5, "isAjax": "true"})
    assert result["transport"] == "generated_client" and result["outcome"] == "success"
    result = await executor.execute(site, save, {"orderId": 7, "formKey": "k"})
    assert result["transport"] == "generated_client" and result["outcome"] == "success"
    # An argument discovery did not record still goes through raw HTTP (#41).
    result = await executor.execute(site, grid, {"isAjax": "true", "filters[x]": "1"})
    assert result["transport"] == "http"

    assert _Record.seen == [
        ("GET", "/mui/index/render?paging%5BpageSize%5D=5&isAjax=true", ""),
        ("POST", "/orders/7/note", '{"formKey":"k"}'),
        ("GET", "/mui/index/render?isAjax=true&filters%5Bx%5D=1", ""),
    ]  # each call sent exactly one request, under the discovered names


@pytest.mark.asyncio
async def test_client_generated_before_wire_names_is_not_given_renamed_arguments(
    recorder: str, tmp_path: Path
) -> None:
    """A client file already on disk would still send `isajax`; use raw HTTP instead."""
    endpoint = EndpointInfo(
        method="GET", path_pattern="/grid", parameters=[ParameterInfo(name="isAjax")]
    )
    old_client = (
        "import httpx\n"
        "class OldClient:\n"
        "    def __init__(self, base_url, headers=None, cookies=None):\n"
        "        self._base_url = base_url\n"
        "        self._client = httpx.Client(headers=headers, cookies=cookies)\n"
        "    def close(self):\n"
        "        self._client.close()\n"
        "    def get_grid(self, isajax=None):\n"
        "        r = self._client.request('GET', self._base_url + '/grid',"
        " params={'isajax': isajax})\n"
        "        return r.json()\n"
    )
    client_path = tmp_path / "client.py"
    client_path.write_text(old_client)
    site = SiteEntry(domain="local.test", base_url=recorder, client_module_path=str(client_path))

    result = await DirectAPIExecutor().execute(site, endpoint, {"isAjax": "true"})

    assert result["transport"] == "http"
    assert _Record.seen == [("GET", "/grid?isAjax=true", "")]
