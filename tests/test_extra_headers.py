"""Issue #48: extra request headers for discover, run and scrape."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterator

import pytest
from typer.testing import CliRunner

from site2cli.cli import app
from site2cli.config import extra_headers, get_config, reset_config
from site2cli.discovery.client_generator import generate_client_code
from site2cli.models import EndpointInfo, SiteAction, SiteEntry, Tier
from site2cli.registry import SiteRegistry
from site2cli.tiers.direct_api import DirectAPIExecutor

SECRET = "admin:s3cret-value-48"
HEADER = f"X-Test-Login: {SECRET}"


@pytest.fixture(autouse=True)
def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    reset_config()
    yield
    extra_headers.set({})  # CliRunner runs in this process; do not leak into other tests
    reset_config()


class _Gated(BaseHTTPRequestHandler):
    """Like the benchmark site: nothing works without one request header."""

    def do_GET(self) -> None:  # noqa: N802
        if self.headers.get("X-Test-Login") != SECRET:
            status, body, ctype = 401, '{"error": "login required"}', "application/json"
        elif self.path == "/":
            status, ctype = 200, "text/html"
            body = "<html><h1>Gated dashboard</h1><script>fetch('/api/items')</script></html>"
        else:
            status, body, ctype = 200, '{"rows": [1]}', "application/json"
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def base_url() -> Iterator[str]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Gated)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def _site(base_url: str, tmp_path: Path, use_client: bool) -> tuple[SiteEntry, EndpointInfo]:
    endpoint = EndpointInfo(
        method="GET",
        path_pattern="/api/items",
        description="items",
        response_content_type="application/json",
    )
    site = SiteEntry(
        domain="local.test",
        base_url=base_url,
        actions=[SiteAction(name="items", tier=Tier.API, endpoint=endpoint)],
    )
    if use_client:
        spec = {"info": {"title": "L"}, "paths": {"/api/items": {"get": {"operationId": "items"}}}}
        path = tmp_path / "client.py"
        path.write_text(generate_client_code(spec))
        site.client_module_path = str(path)
    return site, endpoint


@pytest.mark.asyncio
@pytest.mark.parametrize("use_client", [False, True])
async def test_direct_api_sends_extra_headers_on_both_paths(
    base_url: str, tmp_path: Path, use_client: bool
) -> None:
    site, endpoint = _site(base_url, tmp_path, use_client)

    without = await DirectAPIExecutor().execute(site, endpoint, {})
    assert without["outcome"] != "success"

    extra_headers.set({"X-Test-Login": SECRET})
    result = await DirectAPIExecutor().execute(site, endpoint, {})
    assert result["transport"] == ("generated_client" if use_client else "http")
    assert result["outcome"] == "success" and result["data"] == {"rows": [1]}
    assert SECRET not in json.dumps(result, default=str)


def test_run_with_header_succeeds_and_does_not_print_the_value(
    base_url: str, tmp_path: Path
) -> None:
    site, _ = _site(base_url, tmp_path, use_client=False)
    registry = SiteRegistry(get_config().db_path)
    registry.add_site(site)
    registry.close()

    result = CliRunner().invoke(app, ["run", "local.test", "items", "--json", "--header", HEADER])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["data"] == {"rows": [1]}
    assert SECRET not in result.output


def test_scrape_with_header(base_url: str) -> None:
    denied = CliRunner().invoke(app, ["scrape", base_url + "/", "--format", "text"])
    assert "Gated dashboard" not in denied.output

    result = CliRunner().invoke(
        app, ["scrape", base_url + "/", "--format", "text", "--full-page", "-H", HEADER]
    )
    assert result.exit_code == 0, result.output
    assert "Gated dashboard" in result.output
    assert SECRET not in result.output


@pytest.mark.parametrize("bad", [SECRET.replace(":", ""), f"Bad Name: {SECRET}", f": {SECRET}"])
def test_malformed_header_is_rejected_without_echoing_it(bad: str) -> None:
    for command in (["run", "local.test", "items"], ["discover", "http://local.test"],
                    ["scrape", "http://local.test"]):
        result = CliRunner().invoke(app, [*command, "--header", bad])
        assert result.exit_code == 2
        assert "Name: value" in result.output
        assert "s3cret" not in result.output


def test_discover_with_header_keeps_the_value_out_of_everything_saved(
    base_url: str, tmp_path: Path
) -> None:
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            pw.chromium.launch().close()
    except Exception as exc:  # package or browser binary missing
        pytest.skip(f"Chromium not available: {type(exc).__name__}")

    trace = tmp_path / "data" / "trace.json"
    result = CliRunner().invoke(
        app,
        ["discover", base_url + "/", "--no-enhance", "--save-trace", str(trace), "-H", HEADER],
    )
    assert result.exit_code == 0, result.output
    assert SECRET not in result.output
    assert "/api/items" in trace.read_text()
    assert "x-test-login" not in trace.read_text().lower()
    # Trace, spec, generated clients, report and registry all live under the data dir.
    saved = [p for p in (tmp_path / "data").rglob("*") if p.is_file()]
    assert len(saved) > 3
    for path in saved:
        assert SECRET.encode() not in path.read_bytes(), path
