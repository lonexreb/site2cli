"""Generate a pytest file for a discovered site's Python client.

The generated file is safe to run as-is: nothing touches the network unless
``SITE2CLI_LIVE=1`` is set, and even then only GET/HEAD/OPTIONS endpoints are
called. It needs only pytest, httpx and the generated client; it does not
import site2cli.
"""

from __future__ import annotations

from pathlib import Path

from site2cli.discovery.client_generator import _operation_id_to_method, _sanitize_name
from site2cli.har import _SECRET_NAME
from site2cli.models import AuthType, EndpointInfo, SiteEntry, is_html_action
from site2cli.outcome import SAFE_METHODS

LIVE_ENV = "SITE2CLI_LIVE"
HEADERS_ENV = "SITE2CLI_TEST_HEADERS"

_HEADER = '''"""Auto-generated tests for the {domain} client (site2cli generate tests).

Safe by default: `pytest {filename}` sends no request. Set {live_env}=1 to run
the tests marked `live`; they call only GET/HEAD/OPTIONS endpoints of
{base_url}. Other methods are never called: their tests only check that the
client method exists and accepts the arguments recorded at discovery.

No credentials are stored here. For a site that needs a login, set
{headers_env} to a JSON object of request headers, e.g.
'{{"Cookie": "..."}}'; without it those tests are skipped.

Register the `live` marker in your pytest config to avoid an unknown-mark warning.
"""

from __future__ import annotations

import importlib.util
import inspect
import json
import os
from pathlib import Path

import pytest

CLIENT_PATH = {client_expr}

_opt_in = pytest.mark.skipif(
    os.environ.get("{live_env}") != "1",
    reason="sends requests to " {base_url!r} ": set {live_env}=1 to run",
)
_needs_auth = pytest.mark.skipif(
    not os.environ.get("{headers_env}"),
    reason="this site needs authentication: set {headers_env} to a JSON object of headers",
)


@pytest.fixture(scope="module")
def client_class() -> type:
    spec = importlib.util.spec_from_file_location("generated_client", CLIENT_PATH)
    assert spec and spec.loader, f"cannot load the generated client at {{CLIENT_PATH}}"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return next(
        attr
        for name, attr in vars(module).items()
        if isinstance(attr, type) and name.endswith("Client")
    )


@pytest.fixture
def client(client_class: type):
    # Live tests are generated for JSON endpoints only; ask for JSON, since some
    # servers answer the same URL with a page otherwise.
    headers = {{"Accept": "application/json"}}
    headers.update(json.loads(os.environ.get("{headers_env}") or "{{}}"))
    with client_class(headers=headers) as instance:
        yield instance


def _assert_shape(data: object, expected: list[str]) -> None:
    """A JSON object must share a top-level field with what discovery recorded.

    The rule site2cli itself applies before trusting a response: an empty
    object, a list, or an endpoint with nothing recorded all pass.
    """
    if expected and isinstance(data, dict) and data:
        assert set(expected) & set(data), (
            f"response has none of the fields seen at discovery {{expected}}; "
            f"got {{sorted(map(str, data))[:10]}}"
        )


def test_client_has_every_discovered_method(client_class: type) -> None:
    missing = [name for name in {methods!r} if not callable(getattr(client_class, name, None))]
    assert not missing, f"client is out of date, re-run discover: {{missing}}"
'''


def _expected_keys(endpoint: EndpointInfo) -> list[str]:
    """Top-level response fields recorded at discovery (as in tiers/direct_api.py)."""
    if isinstance(endpoint.example_response, dict):
        return sorted(endpoint.example_response)
    return sorted((endpoint.response_schema or {}).get("properties") or ())


def _returns_json(endpoint: EndpointInfo) -> bool:
    if is_html_action(endpoint):
        return False
    if endpoint.response_content_type:
        return "json" in endpoint.response_content_type.lower()
    return endpoint.response_schema is not None or endpoint.example_response is not None


def _example_args(endpoint: EndpointInfo) -> tuple[dict[str, str], str | None]:
    """Recorded example arguments by client argument name, and why they are incomplete.

    A value is never invented: a required parameter without a usable example
    yields a skip reason. Examples of secret-looking parameters are not copied
    into the file.
    """
    args: dict[str, str] = {}
    for param in sorted(endpoint.parameters, key=lambda p: p.name):
        # ponytail: name-based secret detection (the HAR exporter's pattern), and
        # header parameters are always withheld. Upgrade: record provenance at discovery.
        secret = param.location == "header" or bool(_SECRET_NAME.search(param.name))
        if param.example is not None and not secret:
            args[_sanitize_name(param.name)] = param.example
        elif param.required:
            why = "its value is not written to this file" if secret else "no example was recorded"
            return {}, f"required parameter {param.name!r}: {why}"
    return args, None


def _test_for(name: str, endpoint: EndpointInfo, needs_auth: bool) -> str:
    method = _operation_id_to_method(name)
    http_method = endpoint.method.upper()
    args, skip_reason = _example_args(endpoint)
    live = http_method in SAFE_METHODS and _returns_json(endpoint)

    lines = ["", ""]
    if skip_reason:
        lines.append(f"@pytest.mark.skip(reason={skip_reason!r})")
    if live:
        lines += ["@pytest.mark.live", "@_opt_in"]
        if needs_auth or endpoint.auth_required:
            lines.append("@_needs_auth")
        lines += [
            f"def test_{method}(client) -> None:",
            f"    # {http_method} {endpoint.path_pattern}",
            f"    data = client.{method}(**{args!r})",
            f"    _assert_shape(data, {_expected_keys(endpoint)!r})",
        ]
    else:
        why = (
            "the client cannot parse this endpoint's non-JSON response"
            if http_method in SAFE_METHODS
            else "this file never sends a write"
        )
        lines += [
            f"def test_{method}_signature(client_class: type) -> None:",
            f"    # {http_method} {endpoint.path_pattern} -- not called: {why}",
            f"    inspect.signature(client_class.{method}).bind(None, **{args!r})",
        ]
    return "\n".join(lines)


def generate_test_code(site: SiteEntry, client_path: Path, output_path: Path) -> str:
    """Generate pytest source for ``site``'s client. Same input gives the same text."""
    # ponytail: GraphQL operations are left out. The generated client has no
    # method for them (they are not REST paths); test them through `site2cli run`
    # until the client gains GraphQL methods. Event-stream endpoints (issue #11)
    # are left out for the same reason: the client has no method for them.
    actions = sorted(
        (
            a
            for a in site.actions
            if a.endpoint and a.endpoint.graphql is None and a.endpoint.stream is None
        ),
        key=lambda a: a.name,
    )
    if output_path.parent.resolve() == client_path.parent.resolve():
        client_expr = f"Path(__file__).parent / {client_path.name!r}"
    else:
        client_expr = f"Path({str(client_path.resolve())!r})"
    code = _HEADER.format(
        domain=site.domain,
        filename=output_path.name,
        base_url=site.base_url,
        client_expr=client_expr,
        live_env=LIVE_ENV,
        headers_env=HEADERS_ENV,
        methods=[_operation_id_to_method(a.name) for a in actions],
    )
    needs_auth = site.auth_type != AuthType.NONE
    for action in actions:
        code += _test_for(action.name, action.endpoint, needs_auth) + "\n"  # type: ignore[arg-type]
    return code


def save_tests(code: str, output_path: Path) -> Path:
    """Save generated test code to a file."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(code)
    return output_path
