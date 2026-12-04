"""GraphQL operations in captured traffic become one action each (issue #8).

A real local server plays the GraphQL endpoint and records what it receives, so
what `run` sends and how often is observed, not mocked. Its URL does not
contain "graphql": detection reads the request body.
"""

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
from site2cli.graphql import parse_operations
from site2cli.models import (
    CapturedExchange,
    CapturedRequest,
    CapturedResponse,
    SiteAction,
    Transport,
)
from site2cli.registry import site_key
from site2cli.router import Router

GQL = "/api/gql"
GET_USER = "query GetUser($id: Int!, $verbose: Boolean) { user(id: $id) { id name } }"
LIST_ORDERS = "query ListOrders($status: String) { orders(status: $status) { id } }"
ADD_NOTE = "mutation AddNote($input: NoteInput!) { addNote(input: $input) { id } }"
ANONYMOUS = "{ viewer { login } }"

USER = {"operationName": "GetUser", "query": GET_USER, "variables": {"id": 7}}
ORDERS = {"operationName": "ListOrders", "query": LIST_ORDERS, "variables": {"status": "open"}}
NOTE = {
    "operationName": "AddNote",
    "query": ADD_NOTE,
    "variables": {"input": {"text": "hi", "tags": ["a"]}},
}

DATA = {
    "GetUser": {"user": {"id": 7, "name": "Ada"}},
    "ListOrders": {"orders": [{"id": 1}]},
    "AddNote": {"addNote": {"id": 99}},
    None: {"viewer": {"login": "ada"}},
}


class _GraphQL(BaseHTTPRequestHandler):
    """Dispatches on operationName; ``server.replies`` overrides the next answers."""

    def do_POST(self) -> None:  # noqa: N802
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        body = json.loads(raw)
        self.server.received.append(  # type: ignore[attr-defined]
            {"path": self.path, "body": body, "headers": dict(self.headers)}
        )
        if self.path == "/api/search":
            self._send(200, {"hits": []})
        elif isinstance(body, list):
            self._send(200, [{"data": DATA[item.get("operationName")]} for item in body])
        else:
            name = body.get("operationName")
            queued = self.server.replies.get(name)  # type: ignore[attr-defined]
            status, answer = queued.pop(0) if queued else (200, {"data": DATA[name]})
            self._send(status, answer)

    def _send(self, status: int, answer: object) -> None:
        text = json.dumps(answer)
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(text)))
        self.end_headers()
        self.wfile.write(text.encode())

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture(autouse=True)
def _isolate_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    reset_config()
    yield
    reset_config()


@pytest.fixture
def server() -> Iterator[ThreadingHTTPServer]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _GraphQL)
    srv.received = []  # type: ignore[attr-defined]
    srv.replies = {}  # type: ignore[attr-defined]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


def _base(server: ThreadingHTTPServer) -> str:
    return f"http://127.0.0.1:{server.server_address[1]}"


def _discover(
    server: ThreadingHTTPServer, tmp_path: Path, bodies: list[object], path: str = GQL
) -> str:
    """Discover from requests really made to the fixture, then forget them."""
    exchanges = []
    for body in bodies:
        resp = httpx.post(_base(server) + path, json=body)
        exchanges.append(
            CapturedExchange(
                request=CapturedRequest(
                    method="POST",
                    url=_base(server) + path,
                    body=json.dumps(body),
                    content_type="application/json",
                ),
                response=CapturedResponse(
                    status=resp.status_code,
                    body=resp.text,
                    content_type=resp.headers["content-type"],
                ),
            )
        )
    server.received.clear()  # type: ignore[attr-defined]
    trace = save_trace(exchanges, tmp_path / "trace.json")
    result = CliRunner().invoke(
        app, ["discover", _base(server) + "/app", "--replay", str(trace), "--no-enhance"]
    )
    assert result.exit_code == 0, result.output
    return result.output


def _actions(server: ThreadingHTTPServer) -> dict[str, SiteAction]:
    site = _get_registry().get_site(site_key(_base(server)))
    assert site is not None
    return {a.name: a for a in site.actions}


def _run(server: ThreadingHTTPServer, *args: str) -> tuple[int, dict]:
    result = CliRunner().invoke(app, ["run", site_key(_base(server)), *args, "--json"])
    return result.exit_code, json.loads(result.stdout)


class _NoAuth:
    def get_auth_headers(self, *a: object) -> dict:
        return {}

    def get_headers(self, *a: object) -> dict:
        return {}

    def get_httpx_cookies(self, *a: object) -> list:
        return []


class _Browser:
    """Stands in for the browser tier and counts how often it is used."""

    def __init__(self) -> None:
        self.calls = 0

    async def execute_action(self, *a: object) -> dict:
        self.calls += 1
        return {"error": "browser unavailable in tests"}


def _router() -> tuple[Router, _Browser, list[float]]:
    sleeps: list[float] = []

    async def sleeper(seconds: float) -> None:
        sleeps.append(seconds)

    router = Router(_get_registry())
    router._direct_api._auth = _NoAuth()
    router._direct_api._sleep = sleeper
    browser = _Browser()
    router._browser = browser
    return router, browser, sleeps


def _sent(server: ThreadingHTTPServer, name: str | None) -> list[dict]:
    received = server.received  # type: ignore[attr-defined]
    return [r["body"] for r in received if r["body"].get("operationName") == name]


@pytest.mark.parametrize(
    ("document", "expected"),
    [
        (GET_USER, [("query", "GetUser")]),
        (ADD_NOTE, [("mutation", "AddNote")]),
        (ANONYMOUS, [("query", None)]),
        ("query ($id: ID = 1) { node(id: $id) { id } }", [("query", None)]),
        (
            'fragment F on User { name }\n# mutation Hidden { x }\n'
            'query A { user(note: "mutation { y }", in: {a: 1}) { ...F } }\n'
            "mutation B { touch }",
            [("query", "A"), ("mutation", "B")],
        ),
        ("subscription OnNote { note { id } }", [("subscription", "OnNote")]),
        ("red shoes", []),
        ("query", []),
        ("mutation of the gene", []),
        ("", []),
    ],
)
def test_parse_operations(document: str, expected: list[tuple[str, str | None]]) -> None:
    assert parse_operations(document) == expected


def test_two_queries_and_a_mutation_become_three_actions(
    server: ThreadingHTTPServer, tmp_path: Path
) -> None:
    _discover(server, tmp_path, [USER, ORDERS, NOTE, {**USER, "variables": {"verbose": True}}])
    actions = _actions(server)
    assert set(actions) == {"graphql_getuser", "graphql_listorders", "graphql_addnote"}

    user = actions["graphql_getuser"].endpoint
    assert user is not None and user.graphql is not None
    assert (user.method, user.path_pattern) == ("POST", GQL)
    assert user.graphql["query"] == GET_USER
    assert user.graphql["operation_type"] == "query"
    assert [(p.name, p.location, p.param_type, p.example) for p in user.parameters] == [
        ("id", "body", "integer", "7"),
        ("verbose", "body", "boolean", "true"),
    ]
    # The response recorded is this operation's `data`, not a merge of all three.
    assert user.example_response == DATA["GetUser"]

    note = actions["graphql_addnote"].endpoint
    assert note is not None and note.graphql is not None
    assert note.graphql["operation_type"] == "mutation"
    # A nested input object is one variable, passed through as a JSON value.
    assert [(p.name, p.param_type) for p in note.parameters] == [("input", "object")]
    assert note.example_response == DATA["AddNote"]

    site = _get_registry().get_site(site_key(_base(server)))
    assert site is not None and site.openapi_spec_path and site.client_module_path
    spec = json.loads(Path(site.openapi_spec_path).read_text())
    assert GQL not in spec["paths"]
    listed = {op["operationId"]: op for op in spec["x-graphql-operations"]}
    assert set(listed) == set(actions)
    assert listed["graphql_addnote"]["operationType"] == "mutation"
    assert listed["graphql_getuser"]["query"] == GET_USER
    assert listed["graphql_getuser"]["variables"]["id"]["type"] == "integer"
    compile(Path(site.client_module_path).read_text(), "client.py", "exec")


def test_a_json_post_with_a_query_field_that_is_not_graphql_stays_rest(
    server: ThreadingHTTPServer, tmp_path: Path
) -> None:
    _discover(server, tmp_path, [{"query": "red shoes", "page": 1}], path="/api/search")
    actions = _actions(server)
    assert set(actions) == {"post_api_search"}
    assert actions["post_api_search"].endpoint.graphql is None  # type: ignore[union-attr]


def test_run_sends_the_stored_document_and_the_given_variables(
    server: ThreadingHTTPServer, tmp_path: Path
) -> None:
    _discover(server, tmp_path, [USER, NOTE])

    code, result = _run(server, "graphql_getuser", "id=12", "-H", "X-Probe: yes")
    assert code == 0, result
    assert result["outcome"] == "success" and result["transport"] == "http"
    assert result["data"] == DATA["GetUser"]
    (request,) = server.received  # type: ignore[attr-defined]
    assert request["path"] == GQL
    assert request["headers"]["X-Probe"] == "yes"
    # "12" on the command line is sent as the integer discovery saw.
    assert request["body"] == {
        "query": GET_USER,
        "variables": {"id": 12},
        "operationName": "GetUser",
    }
    assert _actions(server)["graphql_getuser"].transport is Transport.HTTP_VERIFIED

    code, result = _run(server, "graphql_addnote", 'input={"text": "x"}')
    assert code == 0, result
    assert _sent(server, "AddNote") == [
        {"query": ADD_NOTE, "variables": {"input": {"text": "x"}}, "operationName": "AddNote"}
    ]


@pytest.mark.parametrize("action", ["graphql_getuser", "graphql_addnote"])
def test_unknown_variable_is_rejected_before_dispatch(
    server: ThreadingHTTPServer, tmp_path: Path, action: str
) -> None:
    _discover(server, tmp_path, [USER, NOTE])
    known = "id" if action == "graphql_getuser" else "input"

    code, result = _run(server, action, "nope=1")

    assert code == 1
    assert result["invalid_arguments"] is True and result["dispatched"] is False
    assert "nope" in result["error"] and f"Known: {known}" in result["error"]
    assert server.received == []  # type: ignore[attr-defined]
    stored = _actions(server)[action]
    assert (stored.success_count, stored.failure_count) == (0, 0)


@pytest.mark.asyncio
async def test_rate_limited_query_is_retried_and_mutation_is_not(
    server: ThreadingHTTPServer, tmp_path: Path
) -> None:
    _discover(server, tmp_path, [USER, NOTE])
    limited = (429, {"errors": [{"message": "slow down"}]})
    server.replies = {"GetUser": [limited], "AddNote": [limited]}  # type: ignore[attr-defined]
    router, browser, sleeps = _router()
    site = site_key(_base(server))

    result = await router.execute(site, "graphql_getuser", {"id": 7})
    assert result["outcome"] == "success" and result["rate_limit"]["attempts"] == 2
    assert len(_sent(server, "GetUser")) == 2 and len(sleeps) == 1

    result = await router.execute(site, "graphql_addnote", {"input": {"text": "x"}})
    assert result["outcome"] == "rate_limited"
    assert result["rate_limit"]["stopped"] == "GraphQL mutation is not replay-safe; not retried"
    assert len(_sent(server, "AddNote")) == 1 and len(sleeps) == 1
    assert browser.calls == 0


UNAUTHENTICATED = {
    "errors": [{"message": "log in first", "extensions": {"code": "UNAUTHENTICATED"}}],
    "data": None,
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply", "outcome"),
    [
        ((500, {"errors": [{"message": "boom"}]}), "failed"),
        ((200, {"errors": [{"message": "boom"}]}), "unexpected_response"),
        ((200, UNAUTHENTICATED), "auth_required"),
    ],
)
async def test_mutation_never_moves_to_another_tier_after_dispatch(
    server: ThreadingHTTPServer, tmp_path: Path, reply: tuple[int, dict], outcome: str
) -> None:
    _discover(server, tmp_path, [USER, NOTE])
    server.replies = {"AddNote": [reply], "GetUser": [reply]}  # type: ignore[attr-defined]
    router, browser, _ = _router()
    site = site_key(_base(server))

    result = await router.execute(site, "graphql_addnote", {"input": {"text": "x"}})
    assert result["outcome"] == outcome
    assert len(_sent(server, "AddNote")) == 1
    assert browser.calls == 0

    # The same answer to a query is a failed read: another tier may try it.
    result = await router.execute(site, "graphql_getuser", {"id": 7})
    assert result["outcome"] == outcome
    assert browser.calls == 1


@pytest.mark.asyncio
async def test_errors_without_data_is_not_a_success(
    server: ThreadingHTTPServer, tmp_path: Path
) -> None:
    _discover(server, tmp_path, [USER])
    errors = [{"message": "user not found", "path": ["user"]}]
    server.replies = {"GetUser": [(200, {"errors": errors})]}  # type: ignore[attr-defined]
    router, _, _ = _router()

    result = await router.execute(site_key(_base(server)), "graphql_getuser", {"id": 404})

    assert result["outcome"] == "unexpected_response" and result["tier"] == "api"
    assert "user not found" in result["error"]
    assert result["graphql_errors"] == errors
    stored = _actions(server)["graphql_getuser"]
    assert stored.success_count == 0 and stored.failure_count >= 1
    assert stored.transport is Transport.HTTP_CANDIDATE  # no HTTP evidence from it


def test_partial_data_with_errors_is_a_success_that_keeps_the_errors(
    server: ThreadingHTTPServer, tmp_path: Path
) -> None:
    _discover(server, tmp_path, [USER])
    errors = [{"message": "name is hidden", "path": ["user", "name"]}]
    partial = {"data": {"user": {"id": 7, "name": None}}, "errors": errors}
    server.replies = {"GetUser": [(200, partial)]}  # type: ignore[attr-defined]

    code, result = _run(server, "graphql_getuser", "id=7")

    assert code == 0, result
    assert result["data"] == partial["data"]
    assert result["graphql_errors"] == errors


def test_rediscovery_keeps_operations_separate_and_their_stats(
    server: ThreadingHTTPServer, tmp_path: Path
) -> None:
    _discover(server, tmp_path, [USER, NOTE])
    registry = _get_registry()
    site = site_key(_base(server))
    for _ in range(4):
        registry.record_action_result(site, "graphql_getuser", success=True)
    registry.record_action_result(site, "graphql_addnote", success=False)
    registry.update_action_transport(site, "graphql_getuser", Transport.HTTP_VERIFIED)

    output = _discover(server, tmp_path, [ORDERS, {**USER, "variables": {"verbose": False}}])

    actions = _actions(server)
    assert set(actions) == {"graphql_getuser", "graphql_addnote", "graphql_listorders"}
    user, note = actions["graphql_getuser"], actions["graphql_addnote"]
    assert (user.success_count, user.failure_count) == (4, 0)
    assert user.transport is Transport.HTTP_VERIFIED
    assert (note.success_count, note.failure_count) == (0, 1)
    assert user.endpoint is not None and note.endpoint is not None
    assert user.endpoint.graphql["query"] == GET_USER  # type: ignore[index]
    assert note.endpoint.graphql["query"] == ADD_NOTE  # type: ignore[index]
    assert [p.name for p in user.endpoint.parameters] == ["id", "verbose"]
    assert [p.name for p in note.endpoint.parameters] == ["input"]
    # The diff names operations, not one shared "POST /api/gql".
    flat = " ".join(output.split())
    assert f"+ POST {GQL}#ListOrders (new endpoint)" in flat
    assert f"? POST {GQL}#AddNote (known, not seen this run)" in flat
    assert 'added param "verbose"' in flat

    spec = json.loads(Path(registry.get_site(site).openapi_spec_path).read_text())  # type: ignore[union-attr,arg-type]
    assert {op["operationId"] for op in spec["x-graphql-operations"]} == set(actions)


def test_anonymous_operations_get_stable_names(
    server: ThreadingHTTPServer, tmp_path: Path
) -> None:
    other = "{ viewer { login email } }"
    _discover(server, tmp_path, [{"query": ANONYMOUS}, {"query": other}])
    first = set(_actions(server))
    assert len(first) == 2 and all(name.startswith("graphql_anon_") for name in first)

    # The same documents, laid out differently, on a later run.
    _discover(
        server, tmp_path, [{"query": "{\n  viewer {\n    login\n  }\n}"}, {"query": other + "\n"}]
    )
    assert set(_actions(server)) == first

    name = next(n for n, a in _actions(server).items() if a.endpoint.graphql["query"] == ANONYMOUS)  # type: ignore[union-attr,index]
    code, result = _run(server, name)
    assert code == 0, result
    assert server.received[-1]["body"] == {"query": ANONYMOUS, "variables": {}}  # type: ignore[attr-defined]


def test_a_batched_request_records_each_operation(
    server: ThreadingHTTPServer, tmp_path: Path
) -> None:
    _discover(server, tmp_path, [[USER, ORDERS]])
    actions = _actions(server)
    assert set(actions) == {"graphql_getuser", "graphql_listorders"}
    assert actions["graphql_listorders"].endpoint.example_response == DATA["ListOrders"]  # type: ignore[union-attr]


def test_generated_tests_for_a_graphql_site_do_not_expect_client_methods(
    server: ThreadingHTTPServer, tmp_path: Path
) -> None:
    """The test generator (#19) meets GraphQL (#8): operations have no client method."""
    import subprocess
    import sys

    _discover(server, tmp_path, [USER, NOTE])
    host = site_key(_base(server))
    out = tmp_path / "test_generated.py"
    made = CliRunner().invoke(app, ["generate", "tests", host, "--output", str(out)])
    assert made.exit_code == 0, made.output
    assert "graphql_" not in out.read_text()
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", str(out)], capture_output=True, text=True
    )
    assert run.returncode == 0, run.stdout
