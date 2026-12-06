"""`site2cli serve <site>`: one site's discovered actions as a local HTTP API (issue #9).

``GET /`` lists the actions; ``GET`` or ``POST /actions/<name>`` runs one through the
Router, exactly as ``run`` and the MCP server do, and returns its result as JSON.
Arguments come from the query string and, on POST, a JSON object body.

The server acts with the user's stored credentials, so every request must carry the
bearer token made at startup and a loopback ``Host``; writes need ``allow_writes``.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import secrets
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qsl, unquote, urlsplit

from site2cli.har import REDACTED
from site2cli.models import SiteAction, SiteEntry
from site2cli.outcome import Outcome, is_replay_safe, outcome_of
from site2cli.registry import SiteRegistry, site_key
from site2cli.router import Router, _find_action

# ponytail: loopback only, with no option to bind another address. Serving a team needs
# TLS and per-user tokens first; add a bind option together with those, not before.
HOST = "127.0.0.1"
MAX_BODY = 1_000_000  # bytes of JSON arguments accepted on a POST
_MIN_SECRET = 8  # shorter stored values are not scrubbed: they would mangle ordinary text


def is_write(action: SiteAction) -> bool:
    """An action that cannot be shown to be a read (no endpoint counts as a write)."""
    return action.endpoint is None or not is_replay_safe(action.endpoint)


class ActionServer(HTTPServer):
    """Serves one site's actions on 127.0.0.1.

    ponytail: single-threaded, one request at a time, on the thread that created the
    registry (its SQLite connection is bound to that thread). Concurrent callers queue;
    move to asyncio streams with a per-task registry if that ever matters.
    """

    def __init__(
        self,
        registry: SiteRegistry,
        domain: str,
        *,
        port: int = 0,
        allow_writes: bool = False,
        router: Router | None = None,
    ) -> None:
        super().__init__((HOST, port), _Handler)
        self.registry = registry
        self.domain = domain
        self.allow_writes = allow_writes
        self.router = router or Router(registry)
        self.token = secrets.token_urlsafe(32)
        self.loop = asyncio.new_event_loop()

    def server_close(self) -> None:
        super().server_close()
        self.loop.close()


def _stored_secrets(router: Router, site: SiteEntry) -> list[str]:
    """Every stored credential value the direct-API tier would send for this site."""
    auth = router._direct_api._auth
    values = [
        *auth.get_auth_headers(site.domain, site.auth_type).values(),
        *auth.get_headers(site_key(site.base_url)).values(),
        *(c.value or "" for c in auth.get_httpx_cookies(site.domain).jar),
    ]
    # "Bearer abc" is also scrubbed as the bare "abc".
    values += [v.split()[-1] for v in values if v.split()]
    return sorted({v for v in values if len(v) >= _MIN_SECRET}, key=len, reverse=True)


def _scrub(text: str, stored: list[str]) -> str:
    """Remove stored credential values from a JSON response text.

    ponytail: exact values only. An upstream that echoes a credential transformed
    (base64, URL-encoded, split across fields) is not caught.
    """
    for value in stored:
        text = text.replace(json.dumps(value)[1:-1], REDACTED)
    return text


class _Handler(BaseHTTPRequestHandler):
    server: ActionServer
    timeout = 30  # a stalled client must not hold the only request slot for ever

    def _send(self, status: int, payload: dict, stored: list[str] | None = None) -> None:
        # No Access-Control-* header is ever sent: a web page cannot read a response.
        body = _scrub(json.dumps(payload, default=str), stored or []).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _arguments(self, query: str) -> dict | str:
        """Arguments of this request, or the reason they cannot be read."""
        args: dict = dict(parse_qsl(query, keep_blank_values=True))
        if self.command != "POST":
            return args
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 <= length <= MAX_BODY:
                return f"Body must be at most {MAX_BODY} bytes"
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return "Body must be a JSON object"
        if not isinstance(body, dict):
            return "Body must be a JSON object"
        return {**args, **body}

    def _handle(self) -> None:
        srv = self.server
        port = srv.server_address[1]
        # DNS rebinding: a page on evil.example resolved to 127.0.0.1 still says its own Host.
        if self.headers.get("Host") not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            return self._send(403, {"error": "Host not allowed"})
        given = self.headers.get("Authorization", "").encode()
        if not hmac.compare_digest(given, f"Bearer {srv.token}".encode()):
            return self._send(401, {"error": "Missing or wrong bearer token"})

        url = urlsplit(self.path)
        site = srv.registry.get_site(srv.domain)
        if site is None:
            return self._send(404, {"error": f"'{srv.domain}' is no longer a discovered site"})
        if url.path == "/":
            return self._send(200, {"site": site.domain, "actions": _describe(site)})
        if not url.path.startswith("/actions/"):
            return self._send(404, {"error": "Not found. GET / lists the actions"})
        action = _find_action(site, unquote(url.path[len("/actions/"):]))
        if action is None:
            names = [a.name for a in site.actions]
            return self._send(404, {"error": "Unknown action", "available_actions": names})
        if is_write(action) and not srv.allow_writes:
            return self._send(
                403, {"error": f"'{action.name}' may write; start the server with --allow-writes"}
            )
        args = self._arguments(url.query)
        if isinstance(args, str):
            return self._send(400, {"error": args})
        # The direct-API tier forwards unknown arguments of a read as query parameters (#41).
        # Here the caller is a program, not the user at a prompt, so only discovered names pass.
        # ponytail: an action without an endpoint (workflow or browser only) takes no arguments.
        known = sorted(p.name for p in action.endpoint.parameters) if action.endpoint else []
        unknown = sorted(set(args) - set(known))
        if unknown:
            return self._send(400, {"error": f"Unknown argument(s): {', '.join(unknown)}",
                                    "known_arguments": known})

        stored = _stored_secrets(srv.router, site)
        try:
            result = srv.loop.run_until_complete(
                srv.router.execute(site.domain, action.name, args)
            )
        except Exception as exc:  # the server must answer and keep serving
            return self._send(500, {"error": f"{type(exc).__name__}: {exc}"}, stored)
        # ponytail: 502 for every non-success; the body's "outcome" says which kind.
        status = 200 if outcome_of(result) is Outcome.SUCCESS else 502
        self._send(status, result if isinstance(result, dict) else {"data": result}, stored)

    do_GET = do_POST = _handle  # noqa: N815


def _describe(site: SiteEntry) -> list[dict]:
    """The action list, in the shape the MCP server gives its tools."""
    return [
        {
            "name": a.name,
            "description": a.description,
            "write": is_write(a),
            "arguments": {
                p.name: {"type": p.param_type, "in": p.location, "required": p.required}
                for p in (a.endpoint.parameters if a.endpoint else [])
            },
        }
        for a in site.actions
    ]
