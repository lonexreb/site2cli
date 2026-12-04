"""Shell completion of site and action names from the registry (issue #20)."""

from __future__ import annotations

from pathlib import Path
from typing import Iterator

import pytest
from typer.testing import CliRunner

from site2cli import cli
from site2cli.config import get_config, reset_config
from site2cli.models import SiteAction, SiteEntry
from site2cli.registry import SiteRegistry


@pytest.fixture(autouse=True)
def _isolate_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    reset_config()
    yield
    reset_config()


@pytest.fixture
def registry() -> Iterator[SiteRegistry]:
    reg = SiteRegistry(get_config().db_path)
    for key, actions in {
        "example.com": ["get_posts", "get_users", "list_orders"],
        "example.org": ["search"],
        "localhost:7780": ["reviews"],
    }.items():
        reg.add_site(
            SiteEntry(
                domain=key,
                base_url=f"http://{key}",
                actions=[SiteAction(name=a, description=f"{a} of {key}") for a in actions],
            )
        )
    yield reg
    reg.close()


def _complete(line: str) -> list[str]:
    """What the installed fish completion script is offered for ``line`` (value<TAB>help)."""
    result = CliRunner().invoke(
        cli.app,
        [],
        prog_name="site2cli",
        env={
            "_SITE2CLI_COMPLETE": "complete_fish",
            "_TYPER_COMPLETE_FISH_ACTION": "get-args",
            "_TYPER_COMPLETE_ARGS": line,
        },
    )
    assert result.exit_code == 0, result.output
    assert "Traceback" not in result.output
    return [item.split("\t")[0] for item in result.output.splitlines() if item]


def _complete_bash(words: str, cword: int) -> list[str]:
    result = CliRunner().invoke(
        cli.app,
        [],
        prog_name="site2cli",
        env={"_SITE2CLI_COMPLETE": "complete_bash", "COMP_WORDS": words, "COMP_CWORD": str(cword)},
    )
    assert result.exit_code == 0, result.output
    return [item for item in result.output.splitlines() if item]


def test_bash_splits_a_port_key_at_the_colon(registry: SiteRegistry) -> None:
    """Known limit: ":" is in bash's COMP_WORDBREAKS, so a host:port key arrives in pieces."""
    assert _complete_bash("site2cli run loc", 2) == ["localhost:7780"]
    assert _complete_bash("site2cli run example.com ", 3) == [
        "get_posts",
        "get_users",
        "list_orders",
    ]
    # After the colon bash sends "localhost", ":", "77": nothing is offered, and nothing wrong.
    assert _complete_bash("site2cli run localhost : 77", 4) == []
    assert _complete_bash("site2cli run localhost : 7780 ", 5) == []


def test_completion_flags_are_enabled() -> None:
    # Read the options themselves: rendered --help is coloured in CI, which
    # splits the flag names with escape codes.
    import typer

    options = {opt for p in typer.main.get_command(cli.app).params for opt in p.opts}
    assert {"--install-completion", "--show-completion"} <= options


def test_site_argument_completes_to_registry_keys(registry: SiteRegistry) -> None:
    assert _complete("site2cli run ") == ["example.com", "example.org", "localhost:7780"]
    assert _complete("site2cli run exam") == ["example.com", "example.org"]
    assert _complete("site2cli run local") == ["localhost:7780"]
    assert _complete("site2cli run nope") == []


@pytest.mark.parametrize(
    "prefix",
    [
        "sites show",
        "sites remove",
        "sites transport",
        "auth login",
        "auth logout",
        "auth header set",
        "auth header list",
        "auth header remove",
        "mcp generate",
        "generate tests",
        "mcp serve",
        "health check",
        "health repair",
        "community export",
    ],
)
def test_every_site_taking_command_completes_sites(registry: SiteRegistry, prefix: str) -> None:
    assert _complete(f"site2cli {prefix} example.o") == ["example.org"]


def test_action_argument_completes_for_the_typed_site(registry: SiteRegistry) -> None:
    assert _complete("site2cli run example.com ") == ["get_posts", "get_users", "list_orders"]
    assert _complete("site2cli run example.com get_") == ["get_posts", "get_users"]
    assert _complete("site2cli run example.org ") == ["search"]
    assert _complete("site2cli sites transport example.com li") == ["list_orders"]
    assert _complete("site2cli health repair example.com li") == ["list_orders"]


def test_action_completion_resolves_a_bare_host_like_run_does(registry: SiteRegistry) -> None:
    assert _complete("site2cli run localhost:7780 ") == ["reviews"]
    assert _complete("site2cli run localhost ") == ["reviews"]


def test_ambiguous_bare_host_completes_no_actions(registry: SiteRegistry) -> None:
    registry.add_site(
        SiteEntry(
            domain="localhost:7770",
            base_url="http://localhost:7770",
            actions=[SiteAction(name="orders", description="")],
        )
    )
    assert _complete("site2cli run localhost ") == []


def test_unknown_site_completes_no_actions(registry: SiteRegistry) -> None:
    assert _complete("site2cli run unknown.example ") == []


def test_action_help_is_the_action_description(registry: SiteRegistry) -> None:
    ctx = type("Ctx", (), {"params": {"domain": "example.org"}})()
    assert cli._complete_action(ctx, "") == [("search", "search of example.org")]


def test_missing_registry_completes_nothing_and_creates_nothing() -> None:
    assert _complete("site2cli run ") == []
    assert _complete("site2cli run example.com ") == []
    assert not get_config().db_path.exists()


def test_corrupt_registry_completes_nothing_and_does_not_raise() -> None:
    get_config().db_path.write_bytes(b"this is not a sqlite database" * 200)
    assert cli._complete_site("") == []
    assert _complete("site2cli run ") == []
    assert _complete("site2cli run example.com ") == []
