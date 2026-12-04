"""`site2cli generate tests`: the generated pytest file is run for real (issue #19)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Iterator

import pytest
from typer.testing import CliRunner

from site2cli.cli import app
from site2cli.config import get_config, reset_config
from site2cli.discovery.client_generator import generate_client_code
from site2cli.discovery.spec_generator import generate_openapi_spec, make_unique_operation_ids
from site2cli.generators.test_gen import generate_test_code
from site2cli.models import (
    AuthType,
    DiscoveredAPI,
    EndpointInfo,
    ParameterInfo,
    SiteAction,
    SiteEntry,
    Tier,
)
from site2cli.outcome import shape_failure
from site2cli.registry import SiteRegistry


@pytest.fixture(autouse=True)
def _isolate_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    reset_config()
    yield
    reset_config()


class _Api(BaseHTTPRequestHandler):
    seen: list[tuple[str, str, str | None]] = []
    drifted = False

    def _reply(self) -> None:
        type(self).seen.append((self.command, self.path, self.headers.get("X-Login")))
        if self.path.startswith("/page") or "json" not in self.headers.get("Accept", ""):
            # Like a real grid endpoint: the same URL serves a page unless JSON is asked for.
            body, ctype = "<table><tr><th>a</th></tr></table>", "text/html"
        elif self.drifted:
            body, ctype = '{"ajaxExpired": 1}', "application/json"
        else:
            body, ctype = '{"rows": [1], "total": 1}', "application/json"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body.encode())

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = _reply  # noqa: N815

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def server() -> Iterator[str]:
    _Api.seen, _Api.drifted = [], False
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Api)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


_SHAPE = {"rows": [1], "total": 1}


def _endpoints() -> list[EndpointInfo]:
    def json_ep(method: str, path: str, params: list[ParameterInfo]) -> EndpointInfo:
        return EndpointInfo(
            method=method,
            path_pattern=path,
            parameters=params,
            response_content_type="application/json",
            example_response=_SHAPE,
        )

    no_example_id = ParameterInfo(name="id", location="path", required=True)
    return [
        json_ep(
            "GET",
            "/items",
            [
                ParameterInfo(name="paging[size]", example="20"),
                ParameterInfo(name="api_key", example="SECRET123"),
            ],
        ),
        json_ep(
            "POST",
            "/items",
            [ParameterInfo(name="name", location="body", required=True, example="widget")],
        ),
        json_ep("DELETE", "/items/{id}", [no_example_id]),
        json_ep(
            "GET",
            "/orders/{order_id}",
            [ParameterInfo(name="order_id", location="path", required=True, example="7")],
        ),
        json_ep("GET", "/users/{id}", [no_example_id]),
        EndpointInfo(
            method="GET", path_pattern="/page", html_table={"select": "", "columns": ["a"]}
        ),
    ]


@pytest.fixture
def make_site(tmp_path: Path, server: str) -> Callable[..., tuple[SiteEntry, Path]]:
    """A site built the way `discover` builds it: endpoints -> spec -> client -> actions."""

    def make(auth_type: AuthType = AuthType.NONE) -> tuple[SiteEntry, Path]:
        endpoints = _endpoints()
        api = DiscoveredAPI(site_url="local.test", base_url=server, endpoints=endpoints)
        client_path = tmp_path / "gen" / "local_test_client.py"
        client_path.parent.mkdir(exist_ok=True)
        client_path.write_text(generate_client_code(generate_openapi_spec(api)))
        site = SiteEntry(
            domain="local.test",
            base_url=server,
            auth_type=auth_type,
            client_module_path=str(client_path),
            actions=[
                SiteAction(name=name, tier=Tier.API, endpoint=ep)
                for ep, name in zip(endpoints, make_unique_operation_ids(endpoints))
            ],
        )
        return site, client_path

    return make


def _write(site: SiteEntry, client_path: Path) -> Path:
    out = client_path.with_name("test_local_test_client.py")
    out.write_text(generate_test_code(site, client_path, out))
    return out


def _pytest(path: Path, **env: str) -> subprocess.CompletedProcess[str]:
    """Run the generated file as a user would: its own process, outside this repo's config."""
    clean = {
        k: v for k, v in os.environ.items() if not k.startswith(("SITE2CLI_", "PYTEST_"))
    }
    return subprocess.run(
        [sys.executable, "-m", "pytest", str(path), "-rA", "-p", "no:cacheprovider"],
        cwd=path.parent,
        env={**clean, **env},
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_generated_file_compiles_and_holds_no_secret(make_site) -> None:
    site, client_path = make_site()
    code = generate_test_code(site, client_path, client_path.with_name("t.py"))
    compile(code, "generated_tests.py", "exec")
    assert "SECRET123" not in code and "api_key" not in code
    assert "import site2cli" not in code and "from site2cli" not in code  # runs without site2cli
    assert "'paging_size': '20'" in code  # recorded example, under the client's argument name


def test_generation_is_deterministic_whatever_the_action_order(make_site) -> None:
    site, client_path = make_site()
    out = client_path.with_name("t.py")
    shuffled = site.model_copy(update={"actions": list(reversed(site.actions))})
    assert generate_test_code(site, client_path, out) == generate_test_code(
        shuffled, client_path, out
    )


def test_default_run_sends_no_request(make_site) -> None:
    result = _pytest(_write(*make_site()))
    assert result.returncode == 0, result.stdout + result.stderr
    assert _Api.seen == []
    # Offline checks still ran: method inventory + the POST and table signatures.
    assert "3 passed" in result.stdout and "4 skipped" in result.stdout


def test_opt_in_run_calls_reads_only_and_passes(make_site) -> None:
    result = _pytest(_write(*make_site()), SITE2CLI_LIVE="1")
    assert result.returncode == 0, result.stdout + result.stderr
    assert sorted(_Api.seen) == [
        ("GET", "/items?paging%5Bsize%5D=20", None),
        ("GET", "/orders/7", None),
    ]
    # Skipped with a reason, not invented: DELETE and GET /users/{id} have no example id.
    assert "5 passed" in result.stdout and "2 skipped" in result.stdout
    assert "required parameter 'id': no example was recorded" in result.stdout


def test_a_different_response_shape_fails_the_generated_test(make_site) -> None:
    path = _write(*make_site())
    _Api.drifted = True
    result = _pytest(path, SITE2CLI_LIVE="1")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "2 failed" in result.stdout
    assert "none of the fields seen at discovery" in result.stdout
    assert all(method == "GET" for method, _, _ in _Api.seen)


def test_site_needing_auth_is_skipped_until_headers_come_from_the_environment(make_site) -> None:
    path = _write(*make_site(AuthType.COOKIE))
    result = _pytest(path, SITE2CLI_LIVE="1")
    assert result.returncode == 0, result.stdout + result.stderr
    assert _Api.seen == []
    assert "this site needs authentication" in result.stdout

    result = _pytest(
        path, SITE2CLI_LIVE="1", SITE2CLI_TEST_HEADERS=json.dumps({"X-Login": "from-env"})
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert {login for _, _, login in _Api.seen} == {"from-env"}
    assert "from-env" not in path.read_text()


@pytest.mark.parametrize(
    "data",
    [{"rows": []}, {"ajaxExpired": 1}, {"other": 2}, {}, [1, 2], None, "text"],
)
@pytest.mark.parametrize("expected", [["rows", "total"], []])
def test_generated_shape_rule_matches_the_tools_own(make_site, data, expected) -> None:
    site, client_path = make_site()
    namespace: dict = {"__file__": str(client_path)}
    exec(generate_test_code(site, client_path, client_path.with_name("t.py")), namespace)
    try:
        namespace["_assert_shape"](data, expected)
        passed = True
    except AssertionError:
        passed = False
    assert passed == (shape_failure(data, frozenset(expected)) is None)


def test_cli_writes_next_to_the_client_and_regenerates_identically(make_site) -> None:
    site, client_path = make_site()
    registry = SiteRegistry(get_config().db_path)
    registry.add_site(site)
    registry.close()

    result = CliRunner().invoke(app, ["generate", "tests", "local.test"])
    assert result.exit_code == 0, result.output
    default = client_path.with_name("test_local_test_client.py")
    first = default.read_text()
    compile(first, str(default), "exec")
    assert CliRunner().invoke(app, ["generate", "tests", "local.test"]).exit_code == 0
    assert default.read_text() == first

    elsewhere = client_path.parent.parent / "elsewhere" / "test_api.py"
    result = CliRunner().invoke(app, ["generate", "tests", "local.test", "-o", str(elsewhere)])
    assert result.exit_code == 0, result.output
    # Away from the client, the file still finds it and still sends nothing by default.
    run = _pytest(elsewhere)
    assert run.returncode == 0 and "3 passed" in run.stdout, run.stdout + run.stderr
    assert _Api.seen == []


def test_cli_refuses_a_site_without_a_client(make_site) -> None:
    site, client_path = make_site()
    client_path.unlink()
    registry = SiteRegistry(get_config().db_path)
    registry.add_site(site)
    registry.close()
    result = CliRunner().invoke(app, ["generate", "tests", "local.test"])
    assert result.exit_code == 1
    assert "No generated client" in result.output
