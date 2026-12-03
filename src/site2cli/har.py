"""HAR 1.2 export of the HTTP requests a ``run`` makes on the direct-API tier.

Requests are observed through httpx event hooks, so the file is a capture of
what was sent, not a reconstruction. HAR files get shared, so credentials are
redacted unless the caller explicitly asks to keep them.
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from site2cli import __version__
from site2cli.auth.manager import AuthManager
from site2cli.config import extra_headers
from site2cli.registry import site_key

REDACTED = "[redacted]"
_SECRET_NAME = re.compile(
    r"cookie|auth|token|secret|password|passwd|session|csrf|api[-_]?key|form_key", re.I
)
_EXT_KEY = "site2cli_har"


class HarRecorder:
    """Collects httpx exchanges and writes them to one HAR file.

    An existing HAR at ``path`` is appended to, so a task made of several
    ``run`` calls ends up with one trace.
    """

    def __init__(self, path: Path, *, redact: bool = True) -> None:
        self.path = Path(path)
        self._redact = redact
        self._entries: list[dict[str, Any]] = []
        self._previous: list[dict[str, Any]] = []
        # Read now, so an unusable path fails before any request is sent.
        if self.path.exists() and self.path.stat().st_size:
            try:
                self._previous = list(json.loads(self.path.read_text("utf-8"))["log"]["entries"])
            except (ValueError, KeyError, TypeError) as exc:
                raise ValueError(f"{self.path} exists and is not a HAR file") from exc
        self.path.parent.mkdir(parents=True, exist_ok=True)

    @property
    def recorded(self) -> int:
        """Number of requests recorded by this recorder (not counting appended-to ones)."""
        return len(self._entries)

    def event_hooks(self) -> dict[str, list[Any]]:
        """Hooks for a synchronous ``httpx.Client``."""

        def on_response(response: httpx.Response) -> None:
            response.read()
            self._on_response(response)

        return {"request": [self._on_request], "response": [on_response]}

    def async_event_hooks(self) -> dict[str, list[Any]]:
        """Hooks for an ``httpx.AsyncClient``."""

        async def on_request(request: httpx.Request) -> None:
            self._on_request(request)

        async def on_response(response: httpx.Response) -> None:
            await response.aread()
            self._on_response(response)

        return {"request": [on_request], "response": [on_response]}

    def save(self) -> Path:
        har = {
            "log": {
                "version": "1.2",
                "creator": {"name": "site2cli", "version": __version__},
                "entries": self._previous + self._entries,
            }
        }
        self.path.write_text(json.dumps(har, indent=2), encoding="utf-8")
        return self.path

    def _on_request(self, request: httpx.Request) -> None:
        query = [(k, self._value(k, v)) for k, v in request.url.params.multi_items()]
        url = request.url.copy_with(params=query) if query else request.url
        entry: dict[str, Any] = {
            "startedDateTime": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "time": 0,
            "request": {
                "method": request.method,
                "url": str(url),
                "httpVersion": "HTTP/1.1",
                # ponytail: cookies are not parsed into the cookies arrays; the
                # (redacted) Cookie/Set-Cookie headers are the only record.
                "cookies": [],
                "headers": self._headers(request.headers, request.url),
                "queryString": [{"name": k, "value": v} for k, v in query],
                "headersSize": -1,
                "bodySize": 0,
            },
            # Replaced when a response arrives; status 0 marks a request that got none.
            "response": {
                "status": 0,
                "statusText": "",
                "httpVersion": "HTTP/1.1",
                "cookies": [],
                "headers": [],
                "content": {"size": 0, "mimeType": ""},
                "redirectURL": "",
                "headersSize": -1,
                "bodySize": -1,
            },
            "cache": {},
            "timings": {"send": 0, "wait": 0, "receive": 0},
        }
        try:
            body = request.content
        except httpx.RequestNotRead:
            body = b""  # streamed upload: not buffered just to be logged
        if body:
            mime = request.headers.get("content-type", "")
            entry["request"]["bodySize"] = len(body)
            entry["request"]["postData"] = {"mimeType": mime, "text": self._body(body, mime)}
        request.extensions[_EXT_KEY] = (entry, time.perf_counter())
        self._entries.append(entry)

    def _on_response(self, response: httpx.Response) -> None:
        pending = response.request.extensions.get(_EXT_KEY)
        if pending is None:
            return
        entry, started = pending
        elapsed = round((time.perf_counter() - started) * 1000, 3)
        entry["time"] = elapsed
        entry["timings"] = {"send": 0, "wait": elapsed, "receive": 0}
        size = len(response.content)
        entry["response"] = {
            "status": response.status_code,
            "statusText": response.reason_phrase,
            "httpVersion": response.http_version,
            "cookies": [],
            "headers": self._headers(response.headers, response.request.url),
            # Response bodies are not written: only their size and type.
            "content": {
                "size": size,
                "mimeType": response.headers.get("content-type", ""),
            },
            "redirectURL": response.headers.get("location", ""),
            "headersSize": -1,
            "bodySize": size,
        }

    def _value(self, name: str, value: str) -> str:
        return REDACTED if self._redact and _SECRET_NAME.search(name) else value

    def _headers(self, headers: httpx.Headers, url: httpx.URL) -> list[dict[str, str]]:
        # A header given with --header, or stored for this site with
        # `auth header set`, is a credential whatever it is called.
        extra: set[str] = set()
        if self._redact:
            stored = AuthManager().header_names(site_key(str(url)))
            extra = {name.lower() for name in [*extra_headers.get(), *stored]}
        return [
            {"name": k, "value": REDACTED if k.lower() in extra else self._value(k, v)}
            for k, v in headers.multi_items()
        ]

    def _body(self, body: bytes, mime: str) -> str:
        text = body.decode("utf-8", errors="replace")
        if not self._redact or "json" not in mime.lower():
            return text
        # ponytail: only top-level keys of a JSON object are redacted (the only
        # body this tier sends); nested secrets and form bodies would need a walk.
        try:
            data = json.loads(text)
        except ValueError:
            return text
        if not isinstance(data, dict):
            return text
        return json.dumps({k: REDACTED if _SECRET_NAME.search(k) else v for k, v in data.items()})
