"""String path parameters found by comparing one capture's paths (issue #6).

The pure rule first (``infer_path_templates``), then ``discover --replay`` and
``run`` against a real local HTTP server shaped like the GitHub API.
"""

from __future__ import annotations

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterator

import httpx
import pytest
from typer.testing import CliRunner

from site2cli.cli import _get_registry, app
from site2cli.config import reset_config
from site2cli.discovery.analyzer import (
    TrafficAnalyzer,
    _normalize_path,
    infer_path_templates,
    render_template,
)
from site2cli.discovery.table_actions import _parameterise
from site2cli.discovery.trace import save_trace
from site2cli.models import CapturedExchange, CapturedRequest, CapturedResponse
from site2cli.registry import site_key

# "<n>" in a response stands for the n-th segment of the path that returned it.
REPO = {"id": 1, "name": "<3>", "full_name": "<2>/<3>", "owner": {"login": "<2>"}}
USER = {"login": "<2>", "name": "A. Person", "public_repos": 3}
ENVELOPE = {"items": [{"id": 1, "name": "a"}], "total": 1}
USERS = {"items": [{"id": 1, "email": "a@example.com"}], "total": 1}
ORDERS = {"items": [{"id": 1, "status": "paid", "amount": 5}], "total": 1}
PRODUCTS = {"items": [{"id": 1, "sku": "x", "price": 5}], "total": 1}


def _patterns(*samples: tuple[str, object], method: str = "GET") -> list[str]:
    """Pattern per sample, in order; ``samples`` are (path, response or None).

    A path may carry its own method as "POST /path".
    """
    pairs, responses = [], {}
    for spec, response in samples:
        verb, _, path = spec.rpartition(" ")
        key = (verb or method, _normalize_path(path))
        pairs.append(key)
        if response is not None:
            parts = path.split("/")
            text = re.sub(r"<(\d)>", lambda m: parts[int(m[1])], json.dumps(response))
            responses[key] = json.loads(text)
    templates = infer_path_templates(pairs, responses)
    return [render_template(templates[k])[0] if k in templates else k[1] for k in pairs]


# --- the two cases of the issue ------------------------------------------------


def test_github_style_owner_and_repo_from_three_repos() -> None:
    assert _patterns(
        ("/repos/alice/proj", REPO),
        ("/repos/bob/tool", REPO),
        ("/repos/carol/app", REPO),
        ("/repos/alice/proj/languages", {"Python": 10, "Shell": 2}),
        ("/users/alice", USER),
    ) == [
        "/repos/{repo}/{repo_2}",
        "/repos/{repo}/{repo_2}",
        "/repos/{repo}/{repo_2}",
        "/repos/{repo}/{repo_2}/languages",  # alice and proj are known to be data
        "/users/alice",  # one value is not a pattern
    ]


def test_dog_ceo_style_breed_between_literal_segments() -> None:
    """The capture of experiment 13: two breeds, the same suffix and shape."""
    images = {"message": ["https://images.dog.ceo/breeds/<3>-afghan/1.jpg"], "status": "success"}
    assert _patterns(
        ("/api/breeds/list/all", {"message": {"hound": ["afghan"]}, "status": "success"}),
        ("/api/breeds/image/random", {"message": "https://img/1.jpg", "status": "success"}),
        ("/api/breed/hound/images", images),
        ("/api/breed/labrador/images", images),
        ("/api/breed/hound/images/random", {"message": "https://img/2.jpg", "status": "ok"}),
    ) == [
        "/api/breeds/list/all",
        "/api/breeds/image/random",
        "/api/breed/{breed}/images",
        "/api/breed/{breed}/images",
        "/api/breed/{breed}/images/random",
    ]


# --- must not merge ------------------------------------------------------------


def test_sibling_resources_stay_distinct() -> None:
    paths = [("/api/users", USERS), ("/api/orders", ORDERS), ("/api/products", PRODUCTS)]
    assert _patterns(*paths) == ["/api/users", "/api/orders", "/api/products"]


def test_sibling_resources_with_a_common_suffix_stay_distinct() -> None:
    paths = [("/api/users/list", USERS), ("/api/orders/list", ORDERS)]
    assert _patterns(*paths) == ["/api/users/list", "/api/orders/list"]


@pytest.mark.parametrize(
    ("paths", "response"),
    [
        (["/api/users", "/api/teams", "/api/roles"], ENVELOPE),
        (["/api/users", "/api/orders", "/api/products"], {"items": [], "total": 0}),
        (["/api/v1/users/list", "/api/v1/teams/list", "/api/v1/roles/list"], ENVELOPE),
        (  # a self link repeats the route name only inside the request's own path
            ["/api/users", "/api/teams", "/api/roles"],
            {"items": [{"id": 1, "href": "http://host/api/<2>/1"}], "self": "/api/<2>"},
        ),
        (["/users/alice", "/users/bob", "/users/carol"], {"plan": "free", "seats": 3}),
        (["/tags/a", "/tags/b", "/tags/c"], {"label": "alphabet", "seats": 3}),  # too short
    ],
    ids=["same-envelope", "empty-lists", "envelope-and-suffix", "self-link", "no-echo", "short"],
)
def test_same_shaped_paths_that_do_not_echo_their_value_stay_distinct(
    paths: list[str], response: object
) -> None:
    """A uniform envelope is not evidence: the response must repeat the path value."""
    assert _patterns(*[(p, response) for p in paths]) == paths


def test_same_envelope_merges_when_each_response_echoes_its_value() -> None:
    tagged = {"items": [{"id": 1, "name": "a"}], "total": 1, "tag": "<3>"}
    paths = ["/api/tags/python", "/api/tags/rust", "/api/tags/golang"]
    assert _patterns(*[(p, tagged) for p in paths]) == ["/api/tags/{tag}"] * 3


def test_a_path_that_does_not_echo_is_left_out_of_the_pattern() -> None:
    assert _patterns(
        ("/users/alice", USER),
        ("/users/bob", USER),
        ("/users/me", {"login": "dave", "name": "D", "public_repos": 1}),
        ("/users/carol", USER),
    ) == ["/users/{user}", "/users/{user}", "/users/me", "/users/{user}"]


def test_a_short_value_counts_when_it_equals_a_response_value() -> None:
    paths = [("/tags/a", USER), ("/tags/b", USER), ("/tags/c", USER)]
    assert _patterns(*paths) == ["/tags/{tag}"] * 3


def test_two_values_are_not_a_pattern() -> None:
    assert _patterns(("/users/alice", USER), ("/users/bob", USER)) == [
        "/users/alice",
        "/users/bob",
    ]
    assert _patterns(("/repos/alice/proj", REPO), ("/repos/bob/tool", REPO)) == [
        "/repos/alice/proj",
        "/repos/bob/tool",
    ]


def test_three_values_with_one_shape_are() -> None:
    paths = [("/users/alice", USER), ("/users/bob", USER), ("/users/carol", USER)]
    assert _patterns(*paths) == ["/users/{user}"] * 3


def test_differing_response_shapes_are_not_merged() -> None:
    paths = [
        ("/breed/hound/images", {"message": ["https://img/<2>/1.jpg"], "status": "success"}),
        ("/breed/poodle/images", {"error": "no such breed: <2>", "code": 404}),
        ("/breed/husky/images", {"redirect": "/login?next=<2>", "reason": "expired"}),
    ]
    assert _patterns(*paths) == [p for p, _ in paths]


def test_an_odd_shaped_path_is_left_out_of_the_pattern() -> None:
    assert _patterns(
        ("/users/alice", USER),
        ("/users/bob", USER),
        ("/users/search", {"items": [], "total": 0}),
        ("/users/carol", USER),
    ) == ["/users/{user}", "/users/{user}", "/users/search", "/users/{user}"]


@pytest.mark.parametrize(
    "response",
    [None, {"login": "<2>"}, ["<2>", "b"], "<2>"],
    ids=["no-json", "one-key", "list-of-strings", "string"],
)
def test_no_comparable_response_means_no_merge(response: object) -> None:
    paths = [(f"/users/{name}", response) for name in ("alice", "bob", "carol", "dave")]
    assert _patterns(*paths) == [p for p, _ in paths]


@pytest.mark.parametrize(
    "paths",
    [
        ["/api/v1/items", "/api/v2/items", "/api/v3/items"],
        ["/docs/en/intro", "/docs/fr/intro", "/docs/de/intro"],
        ["/docs/en_US/intro", "/docs/pt-BR/intro", "/docs/fr_CA/intro"],
        ["/data/users.json", "/data/orders.json", "/data/products.json"],
    ],
    ids=["version", "locale", "locale-region", "file"],
)
def test_route_parts_stay_literal(paths: list[str]) -> None:
    assert _patterns(*[(p, USER) for p in paths]) == paths  # USER echoes segment 2


def test_a_template_keeps_a_literal_segment() -> None:
    paths = ["/alice", "/bob", "/carol"]
    assert _patterns(*[(p, {"login": "<1>", "name": "x"}) for p in paths]) == paths


def test_different_methods_are_not_merged() -> None:
    paths = [("GET /users/alice", USER), ("POST /users/bob", USER), ("DELETE /users/carol", USER)]
    assert _patterns(*paths) == ["/users/alice", "/users/bob", "/users/carol"]


def test_different_segment_counts_are_not_merged() -> None:
    paths = [("/users/alice", USER), ("/users/bob/profile", USER), ("/users/x/y/carol", USER)]
    assert _patterns(*paths) == [p for p, _ in paths]


def test_a_numeric_id_is_never_folded_into_a_string_parameter() -> None:
    assert _patterns(
        ("/users/12", USER), ("/users/alice", USER), ("/users/bob", USER), ("/users/carol", USER)
    ) == ["/users/{id}", "/users/{user}", "/users/{user}", "/users/{user}"]


# --- mixed, naming, order ------------------------------------------------------


def test_numeric_and_string_parameters_in_one_path() -> None:
    issue = {"number": 1, "title": "t", "state": "open", "repository": "<2>/<3>"}
    assert _patterns(
        ("/repos/alice/proj/issues/1", issue),
        ("/repos/bob/tool/issues/22", issue),
        ("/repos/carol/app/issues/333", issue),
    ) == ["/repos/{repo}/{repo_2}/issues/{id}"] * 3


def test_two_positions_win_over_one_owner_with_many_repos() -> None:
    assert _patterns(
        ("/repos/alice/proj", REPO),
        ("/repos/alice/tool", REPO),
        ("/repos/alice/app", REPO),
        ("/repos/bob/x", REPO),
    ) == ["/repos/{repo}/{repo_2}"] * 4


def test_result_does_not_depend_on_capture_order() -> None:
    paths = [
        ("/repos/alice/proj", REPO),
        ("/users/alice", USER),
        ("/repos/bob/tool", REPO),
        ("/users/bob", USER),
        ("/repos/carol/app", REPO),
        ("/users/carol", USER),
    ]
    forward = dict(zip([p for p, _ in paths], _patterns(*paths)))
    backward = dict(zip([p for p, _ in reversed(paths)], _patterns(*reversed(paths))))
    assert forward == backward
    assert forward["/users/bob"] == "/users/{user}"


def test_parameter_names() -> None:
    assert render_template(("", "categories", None)) == ("/categories/{category}", ["category"])
    assert render_template(("", "repos", None, None)) == (
        "/repos/{repo}/{repo_2}",
        ["repo", "repo_2"],
    )
    assert render_template(("", "breed", None, "images")) == ("/breed/{breed}/images", ["breed"])
    assert render_template(("", "repos", None), taken={"repo"})[1] == ["repo_2"]
    assert render_template(("", "ids", None))[1] == ["id_2"]  # {id} is the numeric one
    assert render_template(("", "items", "{id}", None))[1] == ["param"]
    assert render_template(("", "api", "v2", None))[1] == ["param"]


def test_table_action_parameterisation_is_unchanged() -> None:
    assert _parameterise("/admin/sales/order/view/order_id/230/", set()) == (
        "/admin/sales/order/view/order_id/{order_id}/",
        {"order_id": "230"},
        "/admin/sales/order/view/",
    )
    plain = "/repos/alice/proj"
    assert _parameterise(plain, set()) == (plain, {}, plain)
    assert _normalize_path("/breed/hound/images") == "/breed/hound/images"


# --- analyzer, discover --replay, run ------------------------------------------


class _Hub(BaseHTTPRequestHandler):
    """/repos/<owner>/<repo> and /users/<login> for any name; a list at /repos."""

    def do_GET(self) -> None:  # noqa: N802
        self.server.paths.append(self.path)  # type: ignore[attr-defined]
        parts = self.path.split("?")[0].strip("/").split("/")
        status, body = 404, {"message": "Not Found", "status": "404"}
        if parts[0] == "repos" and len(parts) == 3:
            owner, name = parts[1:]
            status, body = 200, {**REPO, "name": name, "full_name": f"{owner}/{name}"}
        elif parts[0] == "users" and len(parts) == 2:
            status, body = 200, {**USER, "login": parts[1]}
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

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
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Hub)
    srv.paths = []  # type: ignore[attr-defined]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def base_url(server: ThreadingHTTPServer) -> str:
    return f"http://127.0.0.1:{server.server_address[1]}"


def _capture(base_url: str, paths: list[str]) -> list[CapturedExchange]:
    """The exchanges the fixture really answers with."""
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
    return exchanges


def _discover(base_url: str, tmp_path: Path, name: str, paths: list[str]) -> str:
    trace = save_trace(_capture(base_url, paths), tmp_path / f"{name}.json")
    result = CliRunner().invoke(
        app, ["discover", base_url + "/", "--replay", str(trace), "--no-enhance"]
    )
    assert result.exit_code == 0, result.output
    return " ".join(result.output.split())  # Rich wraps long lines


@pytest.mark.parametrize(
    ("paths", "body"),
    [
        (["/api/users", "/api/teams", "/api/roles"], ENVELOPE),
        (["/api/users", "/api/orders", "/api/products"], {"items": [], "total": 0}),
        (["/api/v1/users/list", "/api/v1/teams/list", "/api/v1/roles/list"], ENVELOPE),
    ],
    ids=["same-envelope", "empty-lists", "envelope-and-suffix"],
)
def test_uniform_envelope_resources_stay_separate_endpoints(
    paths: list[str], body: object
) -> None:
    exchanges = [
        CapturedExchange(
            request=CapturedRequest(method="GET", url="https://app.example" + path),
            response=CapturedResponse(
                status=200, body=json.dumps(body), content_type="application/json"
            ),
        )
        for path in paths
    ]
    endpoints = TrafficAnalyzer(exchanges).extract_endpoints()
    assert [e.path_pattern for e in endpoints] == paths
    assert all(e.parameters == [] for e in endpoints)


THREE_REPOS = ["/repos/alice/proj", "/repos/bob/tool?per_page=5", "/repos/carol/app"]


def test_analyzer_records_names_and_first_seen_examples(base_url: str) -> None:
    exchanges = _capture(base_url, [*THREE_REPOS, "/users/alice"])
    analyzer = TrafficAnalyzer(exchanges)
    assert {k: len(v) for k, v in analyzer.group_by_endpoint().items()} == {
        "GET /repos/{repo}/{repo_2}": 3,
        "GET /users/alice": 1,
    }
    repo, user = analyzer.extract_endpoints()
    assert [(p.name, p.location, p.required, p.example) for p in repo.parameters] == [
        ("per_page", "query", False, "5"),
        ("repo", "path", True, "alice"),
        ("repo_2", "path", True, "proj"),
    ]
    assert user.path_pattern == "/users/alice" and user.parameters == []


def test_discovered_string_parameter_runs_with_a_value_never_captured(
    server: ThreadingHTTPServer, base_url: str, tmp_path: Path
) -> None:
    _discover(base_url, tmp_path, "repos", THREE_REPOS)
    site = _get_registry().get_site(site_key(base_url))
    assert site is not None
    assert [a.name for a in site.actions] == ["get_repos_repo_repo_2"]
    spec = json.loads(Path(site.openapi_spec_path).read_text())
    assert list(spec["paths"]) == ["/repos/{repo}/{repo_2}"]

    result = CliRunner().invoke(
        app,
        ["run", site_key(base_url), "get_repos_repo_repo_2", "--json", "repo=dave", "repo_2=kit"],
    )
    assert result.exit_code == 0, result.output
    out = json.loads(result.output)
    assert out["outcome"] == "success" and out["data"]["full_name"] == "dave/kit"
    assert server.paths[-1] == "/repos/dave/kit"

    missing = CliRunner().invoke(
        app, ["run", site_key(base_url), "get_repos_repo_repo_2", "--json", "repo=dave"]
    )
    assert missing.exit_code == 1
    assert "Missing required path argument: repo_2" in json.loads(missing.output)["error"]


def test_rediscovery_keeps_literal_actions_and_says_what_supersedes_them(
    base_url: str, tmp_path: Path
) -> None:
    first = _discover(base_url, tmp_path, "one", ["/repos/alice/proj", "/users/alice"])
    assert "supersedes" not in first
    registry = _get_registry()
    for _ in range(4):
        registry.record_action_result(site_key(base_url), "get_repos_alice_proj", success=True)

    second = _discover(base_url, tmp_path, "three", THREE_REPOS)

    assert (
        "GET /repos/{repo}/{repo_2} supersedes literal action(s) get_repos_alice_proj: kept"
        in second
    )
    site = registry.get_site(site_key(base_url))
    assert site is not None
    actions = {a.name: a for a in site.actions}
    assert set(actions) == {"get_repos_alice_proj", "get_users_alice", "get_repos_repo_repo_2"}
    literal = actions["get_repos_alice_proj"]
    assert literal.success_count == 4 and literal.endpoint is not None
    assert literal.endpoint.path_pattern == "/repos/alice/proj"

    third = _discover(base_url, tmp_path, "again", THREE_REPOS)
    assert "supersedes" not in third  # the pattern is known now; nothing new to announce
    site = registry.get_site(site_key(base_url))
    assert site is not None and len(site.actions) == 3
