"""A site's spec is kept across discoveries and breaking changes are flagged (#10)."""

from __future__ import annotations

import json
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterator

import httpx
import pytest
from typer.testing import CliRunner

from site2cli.cli import _get_registry, app
from site2cli.config import get_config, reset_config
from site2cli.discovery.spec_diff import EndpointChange, diff_endpoints, is_breaking
from site2cli.discovery.trace import save_trace
from site2cli.models import (
    CapturedExchange,
    CapturedRequest,
    CapturedResponse,
    EndpointInfo,
    ParameterInfo,
    SiteEntry,
)
from site2cli.registry import SiteRegistry

# --- classification (pure) ---


@pytest.mark.parametrize(
    ("kind", "detail", "breaking"),
    [
        ("added", "new endpoint", False),
        ("param_added", 'added param "role" (optional)', False),
        ("param_added", 'added param "role" (required)', True),
        ("param_changed", 'param "q" is now required', True),
        ("param_changed", 'param "q" is now optional', False),
        ("param_changed", 'param "page" looked like string this run (stored as integer)', True),
        ("response_changed", "response this run: new keys next", False),
        ("not_seen", "known, not seen this run", False),
    ],
)
def test_is_breaking_classifies_each_kind(kind: str, detail: str, breaking: bool) -> None:
    assert is_breaking(EndpointChange(kind, "GET", "/api/users", detail)) is breaking


def test_a_removed_response_key_is_breaking() -> None:
    change = EndpointChange("response_changed", "GET", "/r", "any wording", removed_keys=("total",))
    assert is_breaking(change)


def test_a_parameter_that_became_required_is_breaking() -> None:
    # The CLI's merge never tightens a parameter, so the "merged" side is built by hand.
    known = [EndpointInfo(method="GET", path_pattern="/a", parameters=[ParameterInfo(name="q")])]
    now = [
        EndpointInfo(
            method="GET", path_pattern="/a", parameters=[ParameterInfo(name="q", required=True)]
        )
    ]
    changes = diff_endpoints(known, now, now)
    assert [(c.detail, is_breaking(c)) for c in changes] == [('param "q" is now required', True)]


# --- through the CLI ---


@pytest.fixture(autouse=True)
def _isolate_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    reset_config()
    yield
    reset_config()


class _Api(BaseHTTPRequestHandler):
    lean = False  # when set, the response loses its "total" key

    def do_GET(self) -> None:  # noqa: N802
        data: dict = {"items": [{"id": 1}]}
        if not _Api.lean:
            data["total"] = 1
        body = json.dumps(data)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def base_url() -> Iterator[str]:
    _Api.lean = False
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Api)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()
    _Api.lean = False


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
        app, ["discover", f"{base_url}/app/", "--replay", str(trace), "--no-enhance"]
    )
    assert result.exit_code == 0, result.output
    return result.output


def _history(base_url: str) -> list[dict]:
    result = CliRunner().invoke(
        app, ["sites", "history", base_url.removeprefix("http://"), "--json"]
    )
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


def test_versions_are_added_only_when_the_spec_changes(base_url: str, tmp_path: Path) -> None:
    first = _discover(base_url, tmp_path, ["/api/users?page=1"])
    assert "Spec history: version 1" in first
    assert [v["version"] for v in _history(base_url)] == [1]

    again = _discover(base_url, tmp_path, ["/api/users?page=1"])
    assert "Spec history" not in again
    assert [v["version"] for v in _history(base_url)] == [1]

    third = _discover(base_url, tmp_path, ["/api/users?page=1", "/api/orders"])
    assert "Spec history: version 2" in third and "Breaking changes" not in third
    versions = _history(base_url)
    assert [(v["version"], v["added"], v["changed"], v["not_seen"]) for v in versions] == [
        (1, 0, 0, 0),
        (2, 1, 0, 0),
    ]
    assert [v["breaking"] for v in versions] == [False, False]
    assert all("spec_json" not in v and v["created_at"] for v in versions)


def test_an_endpoint_not_seen_is_neither_a_version_nor_breaking(
    base_url: str, tmp_path: Path
) -> None:
    _discover(base_url, tmp_path, ["/api/users?page=1", "/api/orders"])
    out = _discover(base_url, tmp_path, ["/api/users?page=1"])
    assert "1 known endpoint not seen this run" in out
    assert "Breaking changes" not in out and "Spec history" not in out
    assert len(_history(base_url)) == 1


def test_a_changed_parameter_type_is_recorded_as_breaking(base_url: str, tmp_path: Path) -> None:
    _discover(base_url, tmp_path, ["/api/users?page=1"])
    out = _discover(base_url, tmp_path, ["/api/users?page=abc"])
    assert "Breaking changes: 1" in out and "Spec history: version 2" in out

    latest = _history(base_url)[-1]
    assert (latest["version"], latest["breaking"], latest["changed"]) == (2, True, 1)
    assert latest["breaking_changes"] == [
        'GET /api/users: param "page" looked like string this run (stored as integer)'
    ]

    # The merge keeps the stored type, so the same drift shows on every run:
    # it is reported again but must not grow the history.
    repeat = _discover(base_url, tmp_path, ["/api/users?page=abc"])
    assert "Breaking changes: 1" in repeat and "Spec history" not in repeat
    assert len(_history(base_url)) == 2


def test_a_missing_response_key_is_recorded_as_breaking(base_url: str, tmp_path: Path) -> None:
    _discover(base_url, tmp_path, ["/api/users"])
    _Api.lean = True
    out = _discover(base_url, tmp_path, ["/api/users"])
    assert "Breaking changes: 1" in out
    latest = _history(base_url)[-1]
    assert latest["breaking"] is True
    assert latest["breaking_changes"] == ["GET /api/users: response this run: missing keys total"]


def test_history_lists_versions_and_shows_one(base_url: str, tmp_path: Path) -> None:
    host = base_url.removeprefix("http://")
    _discover(base_url, tmp_path, ["/api/users?page=1"])
    _discover(base_url, tmp_path, ["/api/users?page=abc", "/api/orders"])
    runner = CliRunner()

    listing = runner.invoke(app, ["sites", "history", host])
    assert listing.exit_code == 0, listing.output
    assert f"Spec history for {host}" in listing.output
    rows = [line.split() for line in listing.output.splitlines()]
    cells = [[c for c in row if c.isalnum()] for row in rows]
    assert any(c[:1] == ["1"] and c[-4:] == ["0", "0", "0", "no"] for c in cells), listing.output
    assert any(c[:1] == ["2"] and c[-4:] == ["1", "1", "0", "yes"] for c in cells), listing.output
    assert 'v2 ! GET /api/users: param "page" looked like string this run' in listing.output

    one = runner.invoke(app, ["sites", "history", host, "--show", "1"])
    two = runner.invoke(app, ["sites", "history", host, "--show", "2"])
    assert set(json.loads(one.output)["paths"]) == {"/api/users"}
    assert set(json.loads(two.output)["paths"]) == {"/api/users", "/api/orders"}

    missing = runner.invoke(app, ["sites", "history", host, "--show", "9"])
    assert missing.exit_code == 1 and "no spec version 9" in missing.output
    unknown = runner.invoke(app, ["sites", "history", "nowhere.test"])
    assert unknown.exit_code == 1 and "not found" in unknown.output


def test_a_site_discovered_before_history_keeps_its_old_spec(
    base_url: str, tmp_path: Path
) -> None:
    host = base_url.removeprefix("http://")
    _discover(base_url, tmp_path, ["/api/users"])
    registry = _get_registry()
    registry.conn.execute("DELETE FROM spec_versions")  # as left by an older site2cli
    registry.conn.commit()
    registry.close()

    _discover(base_url, tmp_path, ["/api/users", "/api/orders"])
    assert [v["version"] for v in _history(base_url)] == [1, 2]
    old = CliRunner().invoke(app, ["sites", "history", host, "--show", "1"])
    assert set(json.loads(old.output)["paths"]) == {"/api/users"}


def test_removing_a_site_removes_its_history(base_url: str, tmp_path: Path) -> None:
    host = base_url.removeprefix("http://")
    _discover(base_url, tmp_path, ["/api/users"])
    assert CliRunner().invoke(app, ["sites", "remove", host]).exit_code == 0
    registry = _get_registry()
    assert registry.list_spec_versions(host) == []
    registry.close()


# --- registry ---


def test_a_database_without_the_table_keeps_working(tmp_path: Path) -> None:
    db = tmp_path / "old.db"
    registry = SiteRegistry(db)
    registry.add_site(SiteEntry(domain="d", base_url="http://d"))
    registry.close()
    conn = sqlite3.connect(db)  # simulate a database created before spec history
    conn.execute("DROP TABLE spec_versions")
    conn.commit()
    conn.close()

    reopened = SiteRegistry(db)
    assert reopened.get_site("d") is not None
    assert reopened.list_spec_versions("d") == []
    assert reopened.add_spec_version("d", "{}", added=2, breaking=["GET /a: x"]) == 1
    assert reopened.add_spec_version("d", '{"a": 1}') == 2
    assert reopened.add_spec_version("other", "{}") == 1  # numbered per site
    first, second = reopened.list_spec_versions("d")
    assert (first["added"], first["breaking"]) == (2, ["GET /a: x"])
    assert second["spec_json"] == '{"a": 1}'
    reopened.close()


def test_a_new_response_key_named_like_the_removal_message_is_not_breaking() -> None:
    """The classifier reads removed keys as data, not words in the description."""
    known = [EndpointInfo(method="GET", path_pattern="/r", response_schema=_obj("id"))]
    seen = [
        EndpointInfo(
            method="GET", path_pattern="/r", response_schema=_obj("id", "missing keys")
        )
    ]
    changes = diff_endpoints(known, known, seen)
    assert [c.kind for c in changes] == ["response_changed"]
    assert not any(is_breaking(c) for c in changes)

    gone = [EndpointInfo(method="GET", path_pattern="/r", response_schema=_obj("other"))]
    assert any(is_breaking(c) for c in diff_endpoints(known, known, gone))


# --- retention ---


def _versions(registry: SiteRegistry, domain: str) -> list[int]:
    return [v["version"] for v in registry.list_spec_versions(domain)]


def test_only_the_newest_versions_are_kept_and_numbers_continue(tmp_path: Path) -> None:
    keep = get_config().spec_history.max_versions
    assert keep == 20
    registry = SiteRegistry(tmp_path / "r.db")
    try:
        numbers = [registry.add_spec_version("s", json.dumps({"n": n})) for n in range(keep + 3)]
        assert numbers == list(range(1, keep + 4))  # pruning never renumbers
        assert _versions(registry, "s") == list(range(4, keep + 4))
        assert registry.add_spec_version("s", "{}") == keep + 4
        assert registry.add_spec_version("other", "{}") == 1
    finally:
        registry.close()


def test_the_most_recent_breaking_version_outlives_the_limit(tmp_path: Path) -> None:
    get_config().spec_history.max_versions = 3
    registry = SiteRegistry(tmp_path / "r.db")
    try:
        registry.add_spec_version("s", "{}", breaking=["GET /a: first"])  # 1
        registry.add_spec_version("s", "{}", breaking=["GET /a: second"])  # 2
        for _ in range(4):  # 3..6
            registry.add_spec_version("s", "{}")
        # Version 2 is the latest breaking one; the earlier breaking version 1 goes.
        assert _versions(registry, "s") == [2, 4, 5, 6]
        assert registry.list_spec_versions("s")[0]["breaking"] == ["GET /a: second"]

        registry.add_spec_version("s", "{}", breaking=["GET /a: third"])  # 7
        registry.add_spec_version("s", "{}")  # 8
        assert _versions(registry, "s") == [6, 7, 8]  # 2 is no longer the latest breaking one
    finally:
        registry.close()


def test_existing_over_limit_history_is_pruned_on_the_next_write_for_that_site_only(
    tmp_path: Path,
) -> None:
    config = get_config()
    config.spec_history.max_versions = 1000  # history written by a site2cli without a limit
    registry = SiteRegistry(tmp_path / "r.db")
    try:
        for site in ("a", "b"):
            for _ in range(25):
                registry.add_spec_version(site, "{}")
        config.spec_history.max_versions = 20
        assert registry.add_spec_version("a", "{}") == 26
        assert _versions(registry, "a") == list(range(7, 27))
        assert _versions(registry, "b") == list(range(1, 26))  # untouched until its own write
    finally:
        registry.close()


def test_history_says_when_older_versions_were_pruned(base_url: str, tmp_path: Path) -> None:
    host = base_url.removeprefix("http://")
    _discover(base_url, tmp_path, ["/api/users"])
    runner = CliRunner()
    assert "pruned" not in runner.invoke(app, ["sites", "history", host]).output

    get_config().spec_history.max_versions = 2
    _discover(base_url, tmp_path, ["/api/users", "/api/orders"])
    out = _discover(base_url, tmp_path, ["/api/users", "/api/orders", "/api/items"])
    assert "Spec history: version 3" in out
    assert [v["version"] for v in _history(base_url)] == [2, 3]
    listing = runner.invoke(app, ["sites", "history", host])
    assert "1 older version pruned. Retention limit: 2" in listing.output, listing.output
    # Raising the limit afterwards does not bring versions back: the message
    # states the limit, not how many are stored.
    get_config().spec_history.max_versions = 20
    raised = runner.invoke(app, ["sites", "history", host]).output
    assert "1 older version pruned. Retention limit: 20" in raised and "are kept" not in raised
    gone = runner.invoke(app, ["sites", "history", host, "--show", "1"])
    assert gone.exit_code == 1 and "no spec version 1" in gone.output


def test_two_connections_never_take_the_same_version(tmp_path: Path) -> None:
    first, second = SiteRegistry(tmp_path / "r.db"), SiteRegistry(tmp_path / "r.db")
    try:
        assert [first.add_spec_version("s", "{}"), second.add_spec_version("s", "{}")] == [1, 2]
        assert first.add_spec_version("other", "{}") == 1
    finally:
        first.close()
        second.close()


def _obj(*keys: str) -> dict:
    return {"type": "object", "properties": {k: {"type": "string"} for k in keys}}
