"""Re-discovering a known site says what changed (#13)."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterator

import httpx
import pytest
from typer.testing import CliRunner

from site2cli.cli import _merge_endpoints, app
from site2cli.config import reset_config
from site2cli.discovery.spec_diff import diff_endpoints
from site2cli.discovery.trace import save_trace
from site2cli.models import (
    CapturedExchange,
    CapturedRequest,
    CapturedResponse,
    EndpointInfo,
    ParameterInfo,
)

RENDER = "/admin/mui/index/render/"


def _schema(*keys: str) -> dict:
    return {"type": "object", "properties": {k: {"type": "string"} for k in keys}}


def _diff(known: list[EndpointInfo], seen: list[EndpointInfo]) -> list[tuple[str, str, str, str]]:
    changes = diff_endpoints(known, _merge_endpoints(known, seen), seen)
    return [(c.kind, c.method, c.path, c.detail) for c in changes]


def test_diff_records_each_kind_of_change() -> None:
    known = [
        EndpointInfo(
            method="GET",
            path_pattern="/api/users",
            parameters=[
                ParameterInfo(name="page", param_type="integer", required=True),
                ParameterInfo(name="q", required=True),
            ],
            response_schema=_schema("items", "total"),
        ),
        EndpointInfo(method="DELETE", path_pattern="/api/legacy"),
        EndpointInfo(method="GET", path_pattern="/reports", html_table={"select": ""}),
    ]
    seen = [
        EndpointInfo(
            method="get",
            path_pattern="/api/users",
            parameters=[
                ParameterInfo(name="page", param_type="string", required=True),
                ParameterInfo(name="role", required=True),
            ],
            response_schema=_schema("items", "next"),
        ),
        EndpointInfo(method="POST", path_pattern="/api/v2/search"),
    ]
    assert _diff(known, seen) == [
        ("param_changed", "GET", "/api/users", 'param "page" looked like string this run'
         " (stored as integer)"),
        ("param_changed", "GET", "/api/users", 'param "q" is now optional'),
        ("param_added", "GET", "/api/users", 'added param "role" (optional)'),
        ("response_changed", "GET", "/api/users",
         "response this run: new keys next; missing keys total"),
        ("added", "POST", "/api/v2/search", "new endpoint"),
        # The table action is never in captured traffic, so it is not reported.
        ("not_seen", "DELETE", "/api/legacy", "known, not seen this run"),
    ]


def test_diff_of_an_identical_run_is_empty() -> None:
    known = [
        EndpointInfo(
            method="GET",
            path_pattern="/api/users",
            parameters=[ParameterInfo(name="q")],
            response_schema=_schema("items"),
        )
    ]
    assert _diff(known, [ep.model_copy() for ep in known]) == []


def test_response_keys_are_compared_only_when_both_sides_are_objects() -> None:
    known = [EndpointInfo(method="GET", path_pattern="/a", response_schema=_schema("x"))]
    seen = [EndpointInfo(method="GET", path_pattern="/a", response_schema={"type": "array"})]
    assert _diff(known, seen) == []


# --- through the CLI ---


@pytest.fixture(autouse=True)
def _isolate_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    reset_config()
    yield
    reset_config()


class _Admin(BaseHTTPRequestHandler):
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


def _discover(base_url: str, tmp_path: Path, paths: list[str]) -> str:
    """Discover from the requests a page really makes to the fixture; return the output."""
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
    trace = save_trace(exchanges, tmp_path / "trace.json")
    result = CliRunner().invoke(
        app, ["discover", f"{base_url}/admin/", "--replay", str(trace), "--no-enhance"]
    )
    assert result.exit_code == 0, result.output
    return result.output


def test_rediscovery_prints_what_changed(base_url: str, tmp_path: Path) -> None:
    first = _discover(base_url, tmp_path, [f"{RENDER}?namespace=a", "/api/customers"])
    assert "Re-discovered" not in first

    second = _discover(
        base_url, tmp_path, [f"{RENDER}?namespace=b&filters[status]=open", "/api/orders"]
    )
    host = base_url.removeprefix("http://")
    assert f"Re-discovered {host}: 2 changes, 1 known endpoint not seen this run" in second
    assert "+ GET /api/orders (new endpoint)" in second
    # Rich must not eat the brackets as markup.
    assert f'~ GET {RENDER}: added param "filters[status]" (optional)' in second
    assert "? GET /api/customers (known, not seen this run)" in second


def test_rediscovery_without_changes_says_so(base_url: str, tmp_path: Path) -> None:
    paths = [f"{RENDER}?namespace=a", "/api/customers"]
    _discover(base_url, tmp_path, paths)
    out = _discover(base_url, tmp_path, paths)
    assert "Re-discovered" in out and ": no changes\n" in out
    assert "~ GET" not in out and "+ GET" not in out and "? GET" not in out
