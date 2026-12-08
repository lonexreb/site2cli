"""Tests for output filtering."""

from __future__ import annotations

from pathlib import Path
from typing import Iterator

import pytest

from site2cli.config import get_config, reset_config
from site2cli.output_filter import filter_result


@pytest.fixture(autouse=True)
def _isolate_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """`run` opens the registry even with the router patched: keep it out of the real data dir."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    reset_config()
    yield
    reset_config()


def test_grep_filters_keys():
    data = {"user_name": "alice", "user_email": "a@b.com", "id": 1}
    result = filter_result(data, grep="user")
    assert "user_name" in result
    assert "user_email" in result
    assert "id" not in result


def test_grep_regex():
    data = {"get_users": [], "post_users": [], "get_items": []}
    result = filter_result(data, grep="^get")
    assert "get_users" in result
    assert "get_items" in result
    assert "post_users" not in result


def test_limit_truncates_list():
    data = [1, 2, 3, 4, 5]
    result = filter_result(data, limit=3)
    assert result == [1, 2, 3]


def test_limit_on_dict_list_values():
    data = {"items": [1, 2, 3, 4, 5], "name": "test"}
    result = filter_result(data, limit=2)
    assert result["items"] == [1, 2]
    assert result["name"] == "test"


def test_keys_only():
    data = {"name": "alice", "email": "a@b.com", "age": 30}
    result = filter_result(data, keys_only=True)
    assert sorted(result) == ["age", "email", "name"]


def test_no_filters_passthrough():
    data = {"key": "value"}
    result = filter_result(data)
    assert result == {"key": "value"}


def test_combined_grep_and_limit():
    data = {"items": [1, 2, 3], "other": [4, 5, 6]}
    result = filter_result(data, grep="items", limit=2)
    assert "items" in result
    assert "other" not in result
    assert result["items"] == [1, 2]


def test_list_passthrough_with_no_limit():
    data = [1, 2, 3]
    result = filter_result(data)
    assert result == [1, 2, 3]


def _run_cli(monkeypatch, payload: dict, *options: str, exit_code: int = 0) -> dict:
    """`site2cli run` with the router answering `payload`."""
    import json
    import os

    from typer.testing import CliRunner

    from site2cli import cli
    from site2cli.router import Router

    async def fake_execute(self: Router, domain: str, action: str, params: dict) -> dict:
        return payload

    monkeypatch.setattr(Router, "execute", fake_execute)
    result = CliRunner().invoke(cli.app, ["run", "local.test", "act", "--json", *options])
    assert result.exit_code == exit_code, result.output
    assert Path(os.environ["XDG_DATA_HOME"]) in get_config().db_path.parents  # not the user's own
    return json.loads(result.stdout)


def test_run_filters_apply_to_the_sites_answer_not_the_envelope(monkeypatch):
    """Found on a real API: `--grep name` printed `{}` and `--keys-only` listed
    outcome/data/headers/transport, because the filters ran on the result
    envelope instead of the data inside it."""
    payload = {
        "outcome": "success",
        "data": {"name": "pikachu", "base_name": "x", "id": 25, "moves": [1, 2, 3]},
        "headers": {"server-name": "s"},
        "transport": "http",
    }
    grepped = _run_cli(monkeypatch, payload, "--grep", "name")
    assert grepped["data"] == {"name": "pikachu", "base_name": "x"}
    assert grepped["outcome"] == "success" and grepped["headers"] == {"server-name": "s"}

    assert _run_cli(monkeypatch, payload, "--keys-only")["data"] == [
        "name", "base_name", "id", "moves",
    ]
    assert _run_cli(monkeypatch, payload, "--limit", "2")["data"]["moves"] == [1, 2]

    rows = {"outcome": "success", "data": [1, 2, 3, 4]}
    assert _run_cli(monkeypatch, rows, "--limit", "2")["data"] == [1, 2]


def test_run_filters_never_touch_a_failure(monkeypatch):
    """A failure is printed whole: a filter must not hide why nothing was returned."""
    failed = {"outcome": "failed", "error": "Missing required path argument: id"}
    assert _run_cli(monkeypatch, failed, "--grep", "name", exit_code=1) == failed


def test_run_filters_fall_back_to_the_whole_result_without_data(monkeypatch):
    """An answer that is not under "data" (event-stream events) is filtered as before."""
    stream = {"outcome": "success", "events": [1, 2, 3], "stream": {"complete": True}}
    assert _run_cli(monkeypatch, stream, "--limit", "1")["events"] == [1]
