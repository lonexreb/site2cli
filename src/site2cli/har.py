"""HAR 1.2 export of the HTTP requests a ``run`` makes, whichever tier makes them.

Requests are observed through httpx event hooks (direct-API tier) or Playwright
page events (workflow and browser tiers), so the file is a capture of what was
sent, not a reconstruction. HAR files get shared, so credentials are
redacted unless the caller explicitly asks to keep them.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import parse_qsl, urlencode, urlsplit

import httpx

from site2cli import __version__
from site2cli.auth.manager import AuthManager
from site2cli.config import extra_headers
from site2cli.registry import site_key
from site2cli.streams import is_event_stream

REDACTED = "[redacted]"
_SECRET_NAME = re.compile(
    r"cookie|auth|token|secret|password|passwd|session|csrf|api[-_]?key|form_key", re.I
)
_EXT_KEY = "site2cli_har"
_BOUNDARY = re.compile(r'boundary="?([^";]+)', re.I)
# Standard request headers that are not credentials: given with --header they are
# recorded (#115). Stored headers and secret-looking names are redacted regardless.
_NOT_A_CREDENTIAL = frozenset(
    {"referer", "accept", "accept-language", "user-agent", "origin", "content-type"}
)


class HarRecorder:
    """Collects httpx and browser-page exchanges and writes them to one HAR file.

    An existing HAR at ``path`` is appended to, so a task made of several
    ``run`` calls ends up with one trace.
    """

    def __init__(self, path: Path, *, redact: bool = True) -> None:
        self.path = Path(path)
        self._redact = redact
        self._entries: list[dict[str, Any]] = []
        self._previous: list[dict[str, Any]] = []
        self._page_tasks: list[asyncio.Future[None]] = []
        # Field names redacted whatever they are called: a submitted form's
        # password-type inputs, which only the page's markup identifies.
        self.secret_fields: set[str] = set()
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
            if is_event_stream(response.headers.get("content-type")):
                # An event stream may never end: it is not buffered to be
                # logged. Whoever reads it reports the size (stream_read).
                self._on_response(response, size=0)
                return
            await response.aread()
            self._on_response(response)

        return {"request": [on_request], "response": [on_response]}

    def stream_read(self, response: httpx.Response, size: int) -> None:
        """Record how many body bytes were read of a response that was streamed."""
        pending = response.request.extensions.get(_EXT_KEY)
        if pending is not None:
            pending[0]["response"]["bodySize"] = size
            pending[0]["response"]["content"]["size"] = size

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

    def attach_page(self, page: Any) -> None:
        """Record every request a Playwright page makes, in the order it makes them.

        Call :meth:`flush` before the page is closed. Must be called where the
        command's ``--header`` values are in scope: Playwright runs the event
        handlers in its own context, which in the daemon belongs to an earlier
        request.
        ponytail: page-level events only, so a popup the page opens and service
        worker requests are not recorded; context-level events would mix up
        concurrent runs that share one session.
        """
        extra = self._extra_names()
        entries: dict[Any, tuple[dict[str, Any], float]] = {}
        responses: dict[Any, asyncio.Future[None]] = {}

        def on_request(request: Any) -> None:
            if not request.url.startswith(("http://", "https://")):
                return  # data:, blob: and the like never reach the network
            url, query = self._url(request.url)
            try:
                body = request.post_data_buffer or b""
            except Exception:
                body = b""
            # These headers lack Cookie; the full set replaces them on response.
            entry = self._new_entry(
                request.method, url, query, request.headers.items(), body, extra
            )
            entries[request] = (entry, time.perf_counter())

        def on_response(response: Any) -> None:
            if response.request in entries:
                entry, started = entries[response.request]
                task = asyncio.ensure_future(self._page_response(response, entry, started, extra))
                responses[response.request] = task
                self._page_tasks.append(task)

        def on_finished(request: Any) -> None:
            if request in responses:
                self._page_tasks.append(
                    asyncio.ensure_future(
                        self._page_sizes(request, entries[request][0], responses[request])
                    )
                )

        page.on("request", on_request)
        page.on("response", on_response)
        page.on("requestfinished", on_finished)

    async def flush(self) -> None:
        """Wait for page exchanges still being read; call before closing the page."""
        deadline = time.monotonic() + 5
        late: set[asyncio.Future[None]] = set()
        # A response that lands while we wait adds a task; drain those too.
        while self._page_tasks and time.monotonic() < deadline:
            tasks, self._page_tasks = self._page_tasks, []
            _done, pending = await asyncio.wait(
                [*late, *tasks], timeout=max(deadline - time.monotonic(), 0)
            )
            late = set(pending)
        late.update(self._page_tasks)
        self._page_tasks = []
        for task in late:
            task.cancel()  # the entry keeps what was known when the page went away

    async def _page_response(
        self, response: Any, entry: dict[str, Any], started: float, extra: set[str]
    ) -> None:
        elapsed = round((time.perf_counter() - started) * 1000, 3)
        try:
            sent = [(h["name"], h["value"]) for h in await response.request.headers_array()]
            got = [(h["name"], h["value"]) for h in await response.headers_array()]
        except Exception:
            return  # the page closed under us; the request stays recorded without a response
        entry["request"]["headers"] = self._headers(sent, extra, response.request.url)
        names = {k.lower(): v for k, v in got}
        length = names.get("content-length", "")
        size = int(length) if length.isdigit() else 0
        entry["time"] = elapsed
        entry["timings"] = {"send": 0, "wait": elapsed, "receive": 0}
        entry["response"] = {
            "status": response.status,
            "statusText": response.status_text,
            # ponytail: Playwright does not report the protocol version here.
            "httpVersion": "HTTP/1.1",
            "cookies": [],
            "headers": self._headers(got, extra, response.request.url),
            # Response bodies are not written: only their size and type.
            "content": {"size": size, "mimeType": names.get("content-type", "")},
            "redirectURL": self._url(names.get("location", ""))[0],
            "headersSize": -1,
            "bodySize": size if length.isdigit() else -1,
        }

    async def _page_sizes(
        self, request: Any, entry: dict[str, Any], response: asyncio.Future[None]
    ) -> None:
        """Replace the Content-Length guess with what was actually transferred."""
        try:
            sizes = await request.sizes()
            await response
        except Exception:
            return
        if entry["response"]["status"]:
            entry["response"]["bodySize"] = sizes["responseBodySize"]
            entry["response"]["content"]["size"] = sizes["responseBodySize"]

    def _on_request(self, request: httpx.Request) -> None:
        query = [(k, self._value(k, v)) for k, v in request.url.params.multi_items()]
        url = request.url.copy_with(params=query) if query else request.url
        try:
            body = request.content
        except httpx.RequestNotRead:
            body = b""  # streamed upload: not buffered just to be logged
        entry = self._new_entry(
            request.method,
            str(url),
            query,
            request.headers.multi_items(),
            body,
            self._extra_names(),
        )
        request.extensions[_EXT_KEY] = (entry, time.perf_counter())

    def _new_entry(
        self,
        method: str,
        url: str,
        query: list[tuple[str, str]],
        headers: Iterable[tuple[str, str]],
        body: bytes,
        extra: set[str],
    ) -> dict[str, Any]:
        """Append and return the entry for a request that is being sent."""
        headers = list(headers)
        entry: dict[str, Any] = {
            "startedDateTime": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "time": 0,
            "request": {
                "method": method,
                "url": url,
                "httpVersion": "HTTP/1.1",
                # ponytail: cookies are not parsed into the cookies arrays; the
                # (redacted) Cookie/Set-Cookie headers are the only record.
                "cookies": [],
                "headers": self._headers(headers, extra, url),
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
        if body:
            mime = next((v for k, v in headers if k.lower() == "content-type"), "")
            entry["request"]["bodySize"] = len(body)
            entry["request"]["postData"] = {"mimeType": mime, "text": self._body(body, mime)}
            parts: list[tuple[str, str]] | None = None
            empty: list[tuple[int, str]] = []
            text = body.decode("utf-8", errors="replace")
            if "x-www-form-urlencoded" in mime.lower():
                parts = parse_qsl(text, keep_blank_values=True)
            elif "multipart" in mime.lower() and _BOUNDARY.search(mime):
                from site2cli.content.captured_forms import encode_multipart, parse_multipart

                # Text parts are recorded, redacted like urlencoded fields; a body
                # with a file part stays withheld as a whole. A file field left
                # empty (issue #133) is recorded by name only: it has no content.
                # ponytail: `text` is rebuilt from the parts (same boundary and
                # order), so a text part's own headers, if it had any, are not kept.
                parsed = parse_multipart(mime, text)
                if parsed is not None:
                    parts, empty = parsed
                    shown = [(k, self._value(k, v)) for k, v in parts]
                    rebuilt = encode_multipart(shown, empty, _BOUNDARY.search(mime)[1])[0]
                    entry["request"]["postData"]["text"] = rebuilt.decode()
            if parts is not None:
                params: list[dict] = [{"name": k, "value": self._value(k, v)} for k, v in parts]
                for at, name in reversed(empty):
                    params.insert(at, {"name": name, "fileName": ""})
                entry["request"]["postData"]["params"] = params
        self._entries.append(entry)
        return entry

    def _on_response(self, response: httpx.Response, size: int | None = None) -> None:
        pending = response.request.extensions.get(_EXT_KEY)
        if pending is None:
            return
        entry, started = pending
        elapsed = round((time.perf_counter() - started) * 1000, 3)
        entry["time"] = elapsed
        entry["timings"] = {"send": 0, "wait": elapsed, "receive": 0}
        if size is None:
            size = len(response.content)
        entry["response"] = {
            "status": response.status_code,
            "statusText": response.reason_phrase,
            "httpVersion": response.http_version,
            "cookies": [],
            "headers": self._headers(
                response.headers.multi_items(), self._extra_names(), str(response.request.url)
            ),
            # Response bodies are not written: only their size and type.
            "content": {
                "size": size,
                "mimeType": response.headers.get("content-type", ""),
            },
            "redirectURL": self._url(response.headers.get("location", ""))[0],
            "headersSize": -1,
            "bodySize": size,
        }

    def _value(self, name: str, value: str) -> str:
        secret = _SECRET_NAME.search(name) or name in self.secret_fields
        return REDACTED if self._redact and secret else value

    def _url(self, url: str) -> tuple[str, list[tuple[str, str]]]:
        """A URL as a page sent it, rewritten only if a query value is redacted."""
        parts = urlsplit(url)
        raw = parse_qsl(parts.query, keep_blank_values=True)
        query = [(k, self._value(k, v)) for k, v in raw]
        if query != raw:
            url = parts._replace(query=urlencode(query)).geturl()
        return url, query

    def _extra_names(self) -> set[str]:
        # A header given with --header is a credential whatever it is called.
        if not self._redact:
            return set()
        return {name.lower() for name in extra_headers.get()} - _NOT_A_CREDENTIAL

    def _headers(
        self, headers: Iterable[tuple[str, str]], extra: set[str], url: str
    ) -> list[dict[str, str]]:
        if self._redact:
            # So is a header stored for the request's site with `auth header set`.
            stored = AuthManager().header_names(site_key(url))
            extra = extra | {name.lower() for name in stored}
        return [
            {"name": k, "value": REDACTED if k.lower() in extra else self._header_value(k, v)}
            for k, v in headers
        ]

    def _header_value(self, name: str, value: str) -> str:
        # A redirect target, or the page a request came from, can carry a token
        # in its query string.
        if name.lower() in ("location", "referer"):
            return self._url(value)[0]
        return self._value(name, value)

    def _body(self, body: bytes, mime: str) -> str:
        text = body.decode("utf-8", errors="replace")
        if not self._redact:
            return text
        if "x-www-form-urlencoded" in mime.lower():
            # What a login form posts from a page.
            pairs = parse_qsl(text, keep_blank_values=True)
            return urlencode([(k, self._value(k, v)) for k, v in pairs])
        if "multipart" in mime.lower():
            # ponytail: multipart fields are not parsed, so the whole body is
            # withheld rather than risk a password field; parse parts to keep the rest.
            return REDACTED
        if "json" not in mime.lower():
            return text
        # ponytail: only top-level keys of a JSON object are redacted; nested
        # secrets would need a walk.
        try:
            data = json.loads(text)
        except ValueError:
            return text
        if not isinstance(data, dict):
            return text
        return json.dumps({k: REDACTED if _SECRET_NAME.search(k) else v for k, v in data.items()})
