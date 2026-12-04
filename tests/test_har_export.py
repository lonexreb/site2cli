"""`run --har` writes the direct-API requests of an execution as HAR 1.2 (issue #51)."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterator

import httpx
import pytest
from typer.testing import CliRunner

from site2cli import cli
from site2cli.auth.manager import AuthManager
from site2cli.config import get_config, reset_config
from site2cli.discovery.client_generator import generate_client_code
from site2cli.har import REDACTED, HarRecorder
from site2cli.models import EndpointInfo, ParameterInfo, SiteAction, SiteEntry, Tier
from site2cli.registry import SiteRegistry
from site2cli.tiers.direct_api import DirectAPIExecutor

SECRETS = ("BEARER-SECRET", "APIKEY-SECRET", "COOKIE-SECRET", "SETCOOKIE-SECRET", "PW-SECRET")
RESPONSE_BODY = '{"id": 7, "note": "RESPONSE-BODY-MARKER"}'


class _Api(BaseHTTPRequestHandler):
    hits = 0

    def do_POST(self) -> None:  # noqa: N802
        type(self).hits += 1
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.send_response(201)
        self.send_header("Content-Type", "application/json")
        self.send_header("Set-Cookie", "sid=SETCOOKIE-SECRET; Path=/")
        self.send_header("Content-Length", str(len(RESPONSE_BODY)))
        self.end_headers()
        self.wfile.write(RESPONSE_BODY.encode())

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture(autouse=True)
def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    reset_config()
    monkeypatch.setattr(
        AuthManager,
        "get_auth_headers",
        lambda self, domain, auth_type: {
            "Authorization": "Bearer BEARER-SECRET",
            "X-Shop-Auth-Key": "APIKEY-SECRET",
        },
    )
    monkeypatch.setattr(
        AuthManager, "get_httpx_cookies", lambda self, domain: httpx.Cookies({"s": "COOKIE-SECRET"})
    )
    _Api.hits = 0
    yield
    reset_config()


@pytest.fixture
def base_url() -> Iterator[str]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Api)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def _endpoint() -> EndpointInfo:
    return EndpointInfo(
        method="POST",
        path_pattern="/orders",
        description="orders",
        parameters=[
            ParameterInfo(name="page", location="query"),
            ParameterInfo(name="name", location="body"),
            ParameterInfo(name="password", location="body"),
        ],
    )


def _site(base_url: str, tmp_path: Path, use_client: bool) -> SiteEntry:
    site = SiteEntry(domain="local.test", base_url=base_url)
    if use_client:
        props = {"name": {"type": "string"}, "password": {"type": "string"}}
        operation = {
            "operationId": "orders",
            "parameters": [{"name": "page", "in": "query"}],
            "requestBody": {
                "content": {"application/json": {"schema": {"type": "object", "properties": props}}}
            },
        }
        path = tmp_path / "client.py"
        path.write_text(generate_client_code({"info": {"title": "L"}, "paths": {
            "/orders": {"post": operation}}}))
        site.client_module_path = str(path)
    return site


PARAMS = {"page": "2", "name": "desk", "password": "PW-SECRET"}


@pytest.mark.asyncio
@pytest.mark.parametrize("use_client", [False, True])
async def test_direct_api_run_is_recorded_as_har_without_secrets(
    base_url: str, tmp_path: Path, use_client: bool
) -> None:
    out = tmp_path / "trace" / "network.har"
    recorder = HarRecorder(out)
    result = await DirectAPIExecutor(har=recorder).execute(
        _site(base_url, tmp_path, use_client), _endpoint(), dict(PARAMS)
    )
    recorder.save()

    assert result["transport"] == ("generated_client" if use_client else "http")
    assert result["outcome"] == "success"
    text = out.read_text()
    log = json.loads(text)["log"]
    assert log["version"] == "1.2"
    assert log["creator"]["name"] == "site2cli"
    (entry,) = log["entries"]
    request, response = entry["request"], entry["response"]
    assert request["method"] == "POST"
    assert request["url"] == f"{base_url}/orders?page=2"
    assert request["queryString"] == [{"name": "page", "value": "2"}]
    assert request["postData"]["mimeType"] == "application/json"
    assert json.loads(request["postData"]["text"]) == {"name": "desk", "password": REDACTED}
    assert response["status"] == 201
    assert response["content"] == {"size": len(RESPONSE_BODY), "mimeType": "application/json"}
    assert entry["startedDateTime"] and entry["time"] > 0

    sent = {h["name"].lower(): h["value"] for h in request["headers"]}
    got = {h["name"].lower(): h["value"] for h in response["headers"]}
    assert sent["authorization"] == sent["cookie"] == sent["x-shop-auth-key"] == REDACTED
    assert got["set-cookie"] == REDACTED
    for secret in SECRETS:
        assert secret not in text
    assert "RESPONSE-BODY-MARKER" not in text  # bodies of responses are never written


@pytest.mark.asyncio
async def test_har_keeps_secrets_only_when_asked(base_url: str, tmp_path: Path) -> None:
    recorder = HarRecorder(tmp_path / "n.har", redact=False)
    await DirectAPIExecutor(har=recorder).execute(
        _site(base_url, tmp_path, False), _endpoint(), dict(PARAMS)
    )
    text = recorder.save().read_text()
    for secret in SECRETS:
        assert secret in text


@pytest.mark.asyncio
async def test_request_without_a_response_is_still_recorded(tmp_path: Path) -> None:
    recorder = HarRecorder(tmp_path / "n.har")
    site = SiteEntry(domain="local.test", base_url="http://127.0.0.1:1")
    result = await DirectAPIExecutor(har=recorder).execute(site, _endpoint(), dict(PARAMS))
    assert result["outcome"] != "success"
    (entry,) = json.loads(recorder.save().read_text())["log"]["entries"]
    assert entry["request"]["method"] == "POST"
    assert entry["response"]["status"] == 0


def _register(base_url: str) -> None:
    action = SiteAction(name="orders", tier=Tier.API, endpoint=_endpoint())
    SiteRegistry(get_config().db_path).add_site(
        SiteEntry(domain="local.test", base_url=base_url, actions=[action])
    )


def test_cli_run_har_appends_across_runs_and_reports_the_path(
    base_url: str, tmp_path: Path
) -> None:
    _register(base_url)
    out = tmp_path / "network.har"
    args = ["run", "local.test", "orders", "page=2", "name=desk", "--json", "--har", str(out)]

    first = CliRunner().invoke(cli.app, args)
    second = CliRunner().invoke(cli.app, args)

    assert first.exit_code == 0, first.output
    assert second.exit_code == 0, second.output
    reported = json.loads(second.stdout)
    assert reported["har_path"] == str(out)
    assert reported["har_entries"] == 1
    entries = json.loads(out.read_text())["log"]["entries"]
    assert [e["response"]["status"] for e in entries] == [201, 201]
    assert "COOKIE-SECRET" not in out.read_text()


def test_cli_run_har_refuses_bad_targets_before_sending(base_url: str, tmp_path: Path) -> None:
    _register(base_url)
    not_har = tmp_path / "notes.json"
    not_har.write_text('{"mine": true}')
    args = ["run", "local.test", "orders", "name=desk"]

    clobber = CliRunner().invoke(cli.app, [*args, "--har", str(not_har)])
    in_session = CliRunner().invoke(cli.app, [*args, "--har", str(not_har), "--session", "s"])

    assert clobber.exit_code == 2
    assert in_session.exit_code == 2  # checked here, before the daemon is asked
    assert not_har.read_text() == '{"mine": true}'
    assert _Api.hits == 0


def test_header_given_on_the_command_line_is_redacted_whatever_its_name(
    base_url: str, tmp_path: Path
) -> None:
    from site2cli.config import extra_headers

    _register(base_url)
    out = tmp_path / "network.har"
    try:
        result = CliRunner().invoke(
            cli.app,
            ["run", "local.test", "orders", "--json", "--har", str(out)]
            + ["-H", "X-Door: KNOCK-SECRET"],
        )
    finally:
        extra_headers.set({})  # CliRunner runs in this process
    assert result.exit_code == 0, result.output
    sent = json.loads(out.read_text())["log"]["entries"][0]["request"]["headers"]
    assert {"name": "x-door", "value": REDACTED} in [
        {"name": h["name"].lower(), "value": h["value"]} for h in sent
    ]
    assert "KNOCK-SECRET" not in out.read_text()


@pytest.mark.parametrize("redact", [True, False])
def test_redirect_target_query_is_redacted_in_header_and_redirect_url(
    tmp_path: Path, redact: bool
) -> None:
    recorder = HarRecorder(tmp_path / "r.har", redact=redact)
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            302, headers={"Location": "/home?token=QUERY-SECRET&page=2"}
        )
    )
    with httpx.Client(transport=transport, event_hooks=recorder.event_hooks()) as client:
        client.get("http://local.test/login")
    text = recorder.save().read_text()
    response = json.loads(text)["log"]["entries"][0]["response"]
    assert ("QUERY-SECRET" in text) is (not redact)
    assert "page=2" in response["redirectURL"]
    assert response["redirectURL"] == next(
        h["value"] for h in response["headers"] if h["name"].lower() == "location"
    )


@pytest.mark.asyncio
async def test_flush_waits_for_a_response_that_arrives_while_flushing(tmp_path: Path) -> None:
    import asyncio

    recorder = HarRecorder(tmp_path / "f.har")
    finished: list[str] = []

    async def late() -> None:
        await asyncio.sleep(0.05)
        finished.append("late")

    async def first() -> None:
        await asyncio.sleep(0.05)
        recorder._page_tasks.append(asyncio.ensure_future(late()))

    recorder._page_tasks.append(asyncio.ensure_future(first()))
    await recorder.flush()
    assert finished == ["late"]


def test_har_is_saved_when_the_run_raises(
    base_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from site2cli.router import Router

    async def boom(self: Router, domain: str, action: str, params: dict) -> dict:
        raise RuntimeError("page.goto failed")

    monkeypatch.setattr(Router, "execute", boom)
    _register(base_url)
    out = tmp_path / "network.har"
    result = CliRunner().invoke(cli.app, ["run", "local.test", "orders", "--har", str(out)])
    assert isinstance(result.exception, RuntimeError)
    assert json.loads(out.read_text())["log"]["entries"] == []


def _sent_headers(out: Path) -> dict[str, str]:
    entry = json.loads(out.read_text())["log"]["entries"][0]
    return {h["name"].lower(): h["value"] for h in entry["request"]["headers"]}


def test_standard_headers_given_on_the_command_line_are_recorded(
    base_url: str, tmp_path: Path
) -> None:
    """#115: a Referer is not a credential, but its query string may hold one."""
    from site2cli.config import extra_headers

    _register(base_url)
    out = tmp_path / "network.har"
    given = [
        "Referer: http://site/x?token=REFERER-SECRET&p=1",
        "User-Agent: probe",
        "Accept-Language: nl",
        "X-Door: KNOCK-SECRET",
        "Authorization: Bearer TYPED-SECRET",
        "X-Auth-Token: NAMED-SECRET",
    ]
    try:
        result = CliRunner().invoke(
            cli.app,
            ["run", "local.test", "orders", "--json", "--har", str(out)]
            + [arg for header in given for arg in ("-H", header)],
        )
    finally:
        extra_headers.set({})  # CliRunner runs in this process
    assert result.exit_code == 0, result.output
    sent = _sent_headers(out)
    assert sent["referer"] == "http://site/x?token=%5Bredacted%5D&p=1"
    assert (sent["user-agent"], sent["accept-language"]) == ("probe", "nl")
    assert sent["x-door"] == sent["authorization"] == sent["x-auth-token"] == REDACTED
    for secret in ("REFERER-SECRET", "KNOCK-SECRET", "TYPED-SECRET", "NAMED-SECRET"):
        assert secret not in out.read_text()


def test_stored_header_stays_redacted_even_with_a_standard_name(
    base_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`auth header set` stores credentials: the allow-list is for --header only."""
    from site2cli.config import extra_headers
    from site2cli.registry import site_key

    store: dict[tuple[str, str], str] = {}
    keyring = "site2cli.auth.manager.keyring."
    monkeypatch.setattr(keyring + "set_password", lambda s, k, v: store.__setitem__((s, k), v))
    monkeypatch.setattr(keyring + "get_password", lambda s, k: store.get((s, k)))
    AuthManager().store_header(site_key(base_url), "Referer", "http://site/STORED-REFERER")
    _register(base_url)
    out = tmp_path / "network.har"
    args = ["run", "local.test", "orders", "--json", "--har", str(out)]
    try:
        # Also given now: still the stored name, so still redacted.
        result = CliRunner().invoke(cli.app, [*args, "-H", "Referer: http://site/TYPED-REFERER"])
    finally:
        extra_headers.set({})
    assert result.exit_code == 0, result.output
    assert _sent_headers(out)["referer"] == REDACTED
    assert "REFERER" not in out.read_text()
