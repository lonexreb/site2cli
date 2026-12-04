"""Tier 3: Direct API calls using generated clients."""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import inspect
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from site2cli.auth.manager import AuthManager
from site2cli.config import extra_headers, get_config
from site2cli.content.forms import form_result
from site2cli.content.pages import page_result
from site2cli.content.tables import _PASSWORD_FIELD, table_result
from site2cli.discovery.client_generator import _operation_id_to_method, _sanitize_name
from site2cli.discovery.spec_generator import make_operation_id
from site2cli.graphql import graphql_result, request_body
from site2cli.har import HarRecorder
from site2cli.models import EndpointInfo, SiteEntry, is_html_action
from site2cli.outcome import (
    Outcome,
    classify_exception,
    classify_response,
    failure,
    is_replay_safe,
    parse_rate_limit_headers,
    parse_retry_after,
    shape_failure,
)
from site2cli.registry import site_key
from site2cli.streams import EVENT_STREAM, SSEParser, is_event_stream, parse_data
from site2cli.tiers.pagination import fetch_all_pages


class DirectAPIExecutor:
    """Tier 3 executor: uses generated API clients or direct HTTP calls."""

    def __init__(
        self,
        har: HarRecorder | None = None,
        *,
        clock: Callable[[], float] = time.time,
        sleeper: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._config = get_config()
        self._auth = AuthManager()
        self._har = har
        self._clock = clock  # epoch seconds; only used to read Retry-After dates
        self._sleep = sleeper

    async def execute(
        self,
        site: SiteEntry,
        endpoint: EndpointInfo,
        params: dict,
    ) -> dict:
        """Execute a direct API call.

        Args:
            site: The site entry with base URL and auth info.
            endpoint: The endpoint to call.
            params: Parameters for the call.

        Returns:
            Dict with the API response.
        """
        expects_json = _expects_json(endpoint)

        if is_html_action(endpoint):
            # The answer is in the page's HTML: the generated client would call
            # response.json() on it, so this is always the raw HTTP path (#50, #110).
            result = await self._execute_http(site, endpoint, params)
            if result.get("outcome") == Outcome.SUCCESS.value:
                if endpoint.html_table is not None:
                    result = table_result(result, endpoint.html_table)
                elif endpoint.html_form is not None:
                    # Reads the fields out of the page; never submits (#111).
                    result = form_result(result, endpoint.html_form)
                else:
                    result = page_result(result, endpoint.html_page or {})
            return result

        if endpoint.graphql is not None:
            # The generated client has no method for a GraphQL operation (the spec
            # lists them outside `paths`), so this is always the raw HTTP path (#8).
            return await self._execute_http(site, endpoint, params, True)

        if endpoint.stream is not None:
            # A generated client would wait in response.json() for a body that
            # never ends: a stream is always read here, with bounds (#11).
            return await self._execute_http(site, endpoint, params)

        # Try to use generated client first
        call = self._load_client_call(site, endpoint, params)
        if call is not None:
            client, method, call_params = call
            # From here the request may reach the server: never fall through
            # to raw HTTP, whatever happens. A rate-limit retry stays on this
            # client, so the budget is never restarted by a change of path.
            # The generated method returns the body only; note the response
            # headers as they pass, so rate-limit headers are seen on this path too.
            seen: dict[str, str] = {}
            http = getattr(client, "_client", None)
            if isinstance(http, httpx.Client):
                http.event_hooks["response"].append(
                    lambda response: seen.update(
                        {k: v for k, v in response.headers.items() if k.lower() != "set-cookie"}
                    )
                )

            async def send_with_client() -> dict:
                seen.clear()
                try:
                    data = method(**call_params)
                except Exception as exc:
                    return {**classify_exception(exc), **self._transport("generated_client")}
                extra = {"headers": dict(seen)} if seen else {}
                mismatch = shape_failure(data, _expected_keys(endpoint))
                if mismatch:
                    return {
                        "data": data, **extra, **mismatch, **self._transport("generated_client")
                    }
                return {
                    "outcome": Outcome.SUCCESS.value,
                    "data": data,
                    **extra,
                    **self._transport("generated_client"),
                }

            try:
                return await self._retry_rate_limited(endpoint, send_with_client)
            finally:
                with contextlib.suppress(Exception):
                    client.close()

        return await self._execute_http(site, endpoint, params, expects_json)

    async def execute_all_pages(
        self, site: SiteEntry, endpoint: EndpointInfo, params: dict
    ) -> dict:
        """Execute a paginated GET page by page; see ``fetch_all_pages``.

        A cursor is read from the body, so cursor style runs on either path.
        """
        if endpoint.stream is not None:
            return _invalid_arguments(
                "--all-pages does not apply to an event stream; bound it with"
                " --max-events / --max-seconds instead"
            )
        if (endpoint.pagination or {}).get("style") == "link":
            # The generated client returns the body only, and the next page is
            # named in a response header: always raw HTTP, as for HTML tables.
            expects_json = _expects_json(endpoint)

            async def fetch(page_params: dict) -> dict:
                return await self._execute_http(site, endpoint, page_params, expects_json)
        else:
            async def fetch(page_params: dict) -> dict:
                return await self.execute(site, endpoint, page_params)

        return await fetch_all_pages(
            fetch,
            endpoint,
            params,
            self._config.pagination,
            site.base_url.rstrip("/") + endpoint.path_pattern,
        )

    async def _retry_rate_limited(
        self, endpoint: EndpointInfo, send: Callable[[], Awaitable[dict]]
    ) -> dict:
        """Send, and re-send a rate-limited (HTTP 429) safe request within a budget.

        Only replay-safe requests (``is_replay_safe``) are re-sent. The server's ``Retry-After`` is
        honoured exactly; without a usable one the wait is the reset time of
        the ``X-RateLimit-*`` headers when they say nothing is left, and
        otherwise doubles from ``backoff_seconds``. A wait that does not fit in what is left of
        ``max_wait_seconds`` is not slept: the rate-limited result is returned
        with the parsed wait so the caller can decide.

        The budget belongs to this one call. It is not shared with concurrent
        calls or other processes, and the router never moves a rate-limited
        action to another tier, so nothing restarts it.

        A success whose headers state the limit carries it as ``rate_limit``
        (``limit``, ``remaining``, ``reset_seconds``) for the caller to pace
        itself. Nothing here sleeps before a request: there is no proactive
        throttling.
        """
        limits = self._config.rate_limit
        attempts = 0
        waited = 0.0
        while True:
            attempts += 1
            result = await send()
            info, _ = parse_rate_limit_headers(result.get("headers") or {}, self._clock())
            if result.get("outcome") != Outcome.RATE_LIMITED.value:
                block: dict = {}
                if info and result.get("outcome") == Outcome.SUCCESS.value:
                    block = {k: info[k] for k in ("limit", "remaining", "reset_seconds")}
                if attempts > 1:
                    block.update({"attempts": attempts, "waited_seconds": waited})
                if block:
                    result["rate_limit"] = block
                return result

            seconds, reason = parse_retry_after(result.get("retry_after"), self._clock())
            reset = None
            # With requests left the 429 is some other limit (a burst or abuse
            # rule): the window's reset says nothing about it.
            if seconds is None and info and info["remaining"] in (0, None):
                reset = info["reset_seconds"]
            delay = seconds if seconds is not None else reset
            if delay is None:
                delay = limits.backoff_seconds * 2 ** (attempts - 1)
            if not is_replay_safe(endpoint):
                what = endpoint.method.upper()
                if endpoint.graphql is not None:
                    what = f"GraphQL {endpoint.graphql.get('operation_type')}"
                stopped = f"{what} is not replay-safe; not retried"
            elif attempts >= limits.max_attempts:
                stopped = f"attempt budget used ({limits.max_attempts})"
            elif waited + delay > limits.max_wait_seconds:
                stopped = (
                    f"waiting {delay:g}s more would exceed the"
                    f" {limits.max_wait_seconds:g}s wait budget"
                )
            else:
                await self._sleep(delay)
                waited += delay
                continue
            result["rate_limit"] = {
                "attempts": attempts,
                "waited_seconds": waited,
                "retry_after_seconds": seconds,
                "stopped": stopped,
                **({"retry_after_reason": reason} if reason else {}),
                **(
                    {
                        "reset_seconds": reset,
                        "wait_from": f"{info['family']}-reset ({info['reset_as']})",
                    }
                    if reset is not None and info else {}
                ),
            }
            return result

    def _load_client_call(
        self, site: SiteEntry, endpoint: EndpointInfo, params: dict
    ) -> tuple[Any, Callable[..., Any], dict[str, Any]] | None:
        """Resolve the generated client method and its Python-named arguments.

        Returns None when the client cannot be used. Nothing is dispatched
        here, so the caller may safely use raw HTTP instead.
        """
        client_path = Path(site.client_module_path) if site.client_module_path else None
        if not client_path or not client_path.exists():
            return None

        # Callers pass the discovered (wire) names; generated methods take
        # Python identifiers. An argument discovery did not record is left to
        # raw HTTP, which forwards or rejects it (issue #41).
        py_names = {p.name: _sanitize_name(p.name) for p in endpoint.parameters}
        if not set(params) <= set(py_names):
            return None
        call_params = {py_names[name]: value for name, value in params.items()}
        if len(call_params) != len(params):
            return None

        try:
            spec = importlib.util.spec_from_file_location("generated_client", client_path)
            if not spec or not spec.loader:
                return None
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)

            client_class = next(
                (
                    attr
                    for name, attr in vars(module).items()
                    if isinstance(attr, type) and name.endswith("Client")
                ),
                None,
            )
            if not client_class:
                return None
            # A client generated before issue #42 sends the sanitised names.
            if set(call_params) != set(params) and not getattr(module, "WIRE_NAMES", False):
                return None

            kwargs: dict[str, Any] = {}
            proxy_url = self._config.proxy.get_httpx_proxy()
            if proxy_url:
                # A client generated before proxies were supported rejects
                # this argument; we then use raw HTTP, which honours the proxy,
                # rather than silently connecting directly.
                kwargs["proxy"] = proxy_url
            client = client_class(
                base_url=site.base_url,
                headers=self._headers(site, _expects_json(endpoint)),
                cookies=self._auth.get_httpx_cookies(site.domain),
                **kwargs,
            )
            # Same naming as the generator, so no description is needed.
            name = _operation_id_to_method(make_operation_id(endpoint))
            method = getattr(client, name, None)
            # ponytail: endpoints whose IDs collide get _2, _3... suffixes in the
            # spec and cannot be told apart here, so they use raw HTTP. Upgrade:
            # pass the registry action name (the unique ID) into execute().
            if method is None or hasattr(client, f"{name}_2"):
                client.close()
                return None
            if self._har is not None:
                http = getattr(client, "_client", None)
                if not isinstance(http, httpx.Client):
                    # Cannot observe this client's requests; raw HTTP records
                    # them, which beats a trace that silently misses the call.
                    client.close()
                    return None
                for event, hooks in self._har.event_hooks().items():
                    http.event_hooks[event].extend(hooks)
            # Reject bad arguments now rather than after a request is built.
            inspect.signature(method).bind(**call_params)
            return client, method, call_params
        except Exception:
            return None

    def _headers(self, site: SiteEntry, expects_json: bool) -> dict[str, str]:
        headers = dict(self._auth.get_auth_headers(site.domain, site.auth_type))
        # Headers stored once with `auth header set` (#48), keyed by where the
        # request goes: another port on the same host is another site.
        headers.update(self._auth.get_headers(site_key(site.base_url)))
        headers.update(extra_headers.get())  # --header wins over anything stored
        if expects_json:
            # Endpoints that serve both a page and data pick by Accept; httpx's
            # default "*/*" gets the HTML page.
            headers.setdefault("Accept", "application/json")
        return headers

    async def _execute_http(
        self,
        site: SiteEntry,
        endpoint: EndpointInfo,
        params: dict,
        expects_json: bool = False,
    ) -> dict:
        """Execute a direct HTTP request."""
        url = site.base_url.rstrip("/") + endpoint.path_pattern

        # Separate params by location
        query_params = {}
        body_params = {}
        for p in endpoint.parameters:
            placeholder = f"{{{p.name}}}"
            if p.location == "path" and placeholder in url:
                # A placeholder left in the URL, or a value that adds a path
                # segment, would be a successful request to the wrong page (#71).
                value = str(params[p.name]) if p.name in params else None
                if value is None:
                    return _invalid_arguments(f"Missing required path argument: {p.name}")
                if not value or value in (".", "..") or "/" in value or "\\" in value:
                    return _invalid_arguments(
                        f"Invalid value for path argument {p.name}: {value!r}"
                        " (must be one non-empty path segment)"
                    )
                url = url.replace(placeholder, quote(value, safe=""))
            elif p.name in params:
                if p.location == "query":
                    query_params[p.name] = params[p.name]
                elif p.location == "body":
                    body_params[p.name] = params[p.name]

        # Discovery only sees the arguments one page load used; an argument it
        # did not record must never be dropped silently (issue #41).
        unknown = sorted(set(params) - {p.name for p in endpoint.parameters})
        # A GraphQL server refuses a variable the document does not declare, and
        # a query-string argument would mean nothing to it: reject for both kinds.
        if unknown and endpoint.graphql is None and is_replay_safe(endpoint):
            query_params.update({name: params[name] for name in unknown})
        elif unknown:
            known = ", ".join(sorted(p.name for p in endpoint.parameters)) or "none"
            return _invalid_arguments(f"Unknown argument(s): {', '.join(unknown)}. Known: {known}")

        json_body: dict | None = body_params or None
        if endpoint.graphql is not None:
            json_body = request_body(endpoint, body_params)

        headers = self._headers(site, expects_json)
        if is_html_action(endpoint):
            # An HTML action wants the page itself: ask for HTML as a browser
            # navigation does, rather than httpx's "*/*".
            headers.setdefault("Accept", "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8")
        if endpoint.stream is not None:
            headers.setdefault("Accept", EVENT_STREAM)
        cookies = self._auth.get_httpx_cookies(site.domain)

        client_kwargs: dict = {
            "headers": headers,
            "cookies": cookies,
            "timeout": 30,
        }
        proxy_url = self._config.proxy.get_httpx_proxy()
        if proxy_url:
            client_kwargs["proxy"] = proxy_url
        if self._har is not None:
            client_kwargs["event_hooks"] = self._har.async_event_hooks()

        async with httpx.AsyncClient(**client_kwargs) as client:

            async def send() -> dict:
                if endpoint.stream is not None:
                    result = await self._read_stream(
                        client, endpoint, url, query_params or None, json_body
                    )
                    return {**result, **self._transport("http")}
                try:
                    response = await client.request(
                        endpoint.method,
                        url,
                        params=query_params or None,
                        json=json_body,
                    )
                except httpx.HTTPError as exc:
                    return {**classify_exception(exc), **self._transport("http")}
                if endpoint.graphql is not None:
                    # The recorded shape is that of `data`, not of the envelope.
                    result = classify_response(response, expects_json=expects_json)
                    result = graphql_result(result, endpoint, _expected_keys(endpoint))
                else:
                    result = classify_response(
                        response, expects_json=expects_json, expected_keys=_expected_keys(endpoint)
                    )
                if endpoint.html_page is not None:
                    result = {**result, "url": str(response.url)}  # links resolve against it
                return {**result, **self._transport("http")}

            # A stream that delivered events comes back as a success, so the
            # retry loop only ever re-sends one that was refused with a 429.
            return await self._retry_rate_limited(endpoint, send)

    async def _read_stream(
        self,
        client: httpx.AsyncClient,
        endpoint: EndpointInfo,
        url: str,
        query: dict | None,
        json_body: dict | None,
    ) -> dict:
        """Read a Server-Sent Events response until a bound or the server ends it.

        Returns ``events`` and a ``stream`` report; only a stream the server
        closed is ``complete``. A reply that is not an event stream is classified
        like any other response, never reported as an empty stream.
        """
        limits = self._config.stream
        parser = SSEParser()
        events: list[dict] = []
        size = 0
        stopped = "server closed"
        try:
            async with client.stream(
                endpoint.method,
                url,
                params=query,
                json=json_body,
                # The time bound below must fire before httpx's own read timeout.
                timeout=httpx.Timeout(30, read=max(30.0, limits.max_seconds)),
            ) as response:
                if not response.is_success or not is_event_stream(
                    response.headers.get("content-type")
                ):
                    # Bounded too: a wrong reply may be just as endless.
                    await asyncio.wait_for(response.aread(), limits.max_seconds)
                    return _not_a_stream(response)
                started = time.monotonic()
                chunks = response.aiter_bytes().__aiter__()
                while True:
                    left = limits.max_seconds - (time.monotonic() - started)
                    try:
                        if left <= 0:
                            raise asyncio.TimeoutError
                        chunk = await asyncio.wait_for(chunks.__anext__(), left)
                    except StopAsyncIteration:
                        break
                    except asyncio.TimeoutError:
                        stopped = "time limit"
                        break
                    except httpx.HTTPError as exc:
                        stopped = f"connection lost: {type(exc).__name__}"
                        break
                    size += len(chunk)
                    events += parser.feed(chunk)
                    if len(events) >= limits.max_events:
                        del events[limits.max_events:]
                        stopped = "event limit"
                        break
                seconds = round(time.monotonic() - started, 3)
                if self._har is not None:
                    self._har.stream_read(response, size)
        except asyncio.TimeoutError:
            return failure(
                Outcome.UNEXPECTED_RESPONSE,
                f"Expected an event stream; the reply was not one and did not end"
                f" within {limits.max_seconds:g}s",
            )
        except httpx.HTTPError as exc:
            return classify_exception(exc)

        result = {
            "outcome": Outcome.SUCCESS.value,
            "status_code": response.status_code,
            "headers": {k: v for k, v in response.headers.items() if k.lower() != "set-cookie"},
            "events": [{**event, "data": parse_data(event["data"])} for event in events],
            "stream": {
                "events": len(events),
                "seconds": seconds,
                # An endless stream cut by a bound must never look finished.
                "complete": stopped == "server closed",
                "stopped": stopped,
            },
        }
        # The shape check, per event: the first event discovery recorded keys for.
        shapes = (endpoint.stream or {}).get("shapes") or {}
        for event in result["events"]:
            if event["event"] in shapes:
                mismatch = shape_failure(event["data"], frozenset(shapes[event["event"]]))
                if mismatch:
                    return {**result, **mismatch}
                break
        return result

    def _transport(self, name: str) -> dict:
        """Non-secret description of how the request was sent."""
        return {"transport": name, "via_proxy": bool(self._config.proxy.get_httpx_proxy())}


def _not_a_stream(response: httpx.Response) -> dict:
    """Classify a reply to a stream action that is not an event stream."""
    result = classify_response(response, expects_json=False)
    if result.get("outcome") != Outcome.SUCCESS.value:
        return result
    base = {**result, "data": None}  # do not hand the caller a whole page
    if _PASSWORD_FIELD.search(response.text):
        return {
            **base,
            **failure(Outcome.AUTH_REQUIRED, "Got a login page instead of the event stream"),
        }
    got = response.headers.get("content-type", "no content type")
    return {
        **base,
        **failure(Outcome.UNEXPECTED_RESPONSE, f"Expected an event stream but got {got}"),
    }


def _invalid_arguments(error: str) -> dict:
    """A caller error, rejected before any request was built."""
    return {
        "outcome": Outcome.FAILED.value,
        "error": error,
        "dispatched": False,
        "invalid_arguments": True,
    }


def _expects_json(endpoint: EndpointInfo) -> bool:
    """Whether discovery recorded this endpoint as returning JSON."""
    if endpoint.response_content_type:
        return "json" in endpoint.response_content_type.lower()
    return endpoint.response_schema is not None or endpoint.example_response is not None


def _expected_keys(endpoint: EndpointInfo) -> frozenset[str]:
    """Top-level response fields recorded at discovery, if it saw an object."""
    if isinstance(endpoint.example_response, dict):
        return frozenset(endpoint.example_response)
    return frozenset((endpoint.response_schema or {}).get("properties") or ())
