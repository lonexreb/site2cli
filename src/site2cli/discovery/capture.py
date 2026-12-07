"""CDP-based network traffic capture using Playwright."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Sequence
from urllib.parse import urlparse

from site2cli.config import extra_headers, get_config
from site2cli.models import (
    CapturedExchange,
    CapturedHeader,
    CapturedRequest,
    CapturedResponse,
    CaptureStats,
    DroppedRequest,
    PageVisit,
    WebMCPTool,
    WebSocketInfo,
)
from site2cli.streams import (
    EVENT_STREAM,
    MAX_CAPTURED_EVENTS,
    MAX_FRAME_SHAPES,
    frame_shape,
    is_event_stream,
)

# ponytail: keeps a few examples per drop reason, not every dropped request.
# Raise this (or add a --verbose listing) if three per reason is not enough.
DROPPED_EXAMPLES_PER_REASON = 3
# ponytail: fixed cap on waiting for one response body; make it configurable if
# sites with slower streaming responses need their shape recorded.
BODY_WAIT_SECONDS = 10
# ponytail: the wait for a quiet network polls counters at this interval instead
# of waking on CDP events, so it can overshoot by up to this much. Use an
# asyncio.Event set by the handlers if that ever matters.
QUIET_POLL_MS = 150

# Chromium does not expose WebMCP unless asked to (issue #22). These Blink feature
# names turned it on in every build tried (145, 147, 148, 156); the documented way
# is chrome://flags/#enable-webmcp-testing, which has no stable switch name.
WEBMCP_CHROMIUM_ARGS = ("--enable-blink-features=WebMCP,WebMCPTesting",)
# ponytail: a page's tool list is page-controlled input; keep a bounded number.
MAX_WEBMCP_TOOLS = 100
# ponytail: fixed cap on one page's tool listing, which the page itself may
# implement; make it configurable if real sites list slower than this.
WEBMCP_LIST_SECONDS = 5
# Reads what the page declared and defines nothing: on a browser without WebMCP
# the page must keep seeing a browser without WebMCP. `document.modelContext`
# `.getTools()` is the current draft API (same-origin documents only);
# ponytail: `navigator.modelContextTesting.listTools()` is the removed testing API
# of Chromium <= 148, which is what Playwright 1.58 bundles. Drop it once the
# minimum Playwright ships a Chromium with getTools().
_WEBMCP_TOOLS_JS = """async () => {
  const forms = [...document.querySelectorAll('form[toolname][tooldescription]')].map(f => ({
    name: f.getAttribute('toolname'), description: f.getAttribute('tooldescription'),
    inputSchema: null, annotations: null, source: 'form-attribute'}));
  const current = document.modelContext, legacy = navigator.modelContextTesting;
  let api = null, listed = [];
  if (current && typeof current.getTools === 'function') {
    api = 'document.modelContext';
    listed = await current.getTools();
  } else if (legacy && typeof legacy.listTools === 'function') {
    api = 'navigator.modelContextTesting';
    listed = await legacy.listTools();
  }
  const asObject = v => {
    if (typeof v === 'string') { try { v = JSON.parse(v); } catch (e) { return null; } }
    return v && typeof v === 'object' ? v : null;
  };
  // A Tool is an interface object: read each attribute, it does not serialise.
  const tools = [...listed].map(t => ({
    name: String(t.name), description: String(t.description || ''),
    inputSchema: asObject(t.inputSchema), annotations: asObject(t.annotations), source: api}));
  const names = new Set(tools.map(t => t.name));
  const unlisted = forms.filter(f => f.name && !names.has(f.name));
  return {url: location.href, api, tools: tools.concat(unlisted)};
}"""


class TrafficCapture:
    """Captures network traffic from browser sessions using CDP."""

    def __init__(self, target_domain: str | None = None) -> None:
        self.target_domain = target_domain
        self.exchanges: list[CapturedExchange] = []
        self._pending: dict[str, tuple[CapturedRequest, float]] = {}
        self._config = get_config()
        self.stats = CaptureStats()
        self._in_flight: dict[str, float] = {}  # request id -> when it started
        self._last_start = [time.monotonic()]

    async def wait_quiet(self, page: object, shortest: float, longest: float) -> str:
        """Wait until the network has gone quiet (issue #100), at least ``shortest``
        and at most ``longest`` seconds. Returns why it ended: "quiet" or "max"."""
        wait = self._config.capture_wait
        started = time.monotonic()
        while True:
            now = time.monotonic()
            if (
                now - started >= shortest
                and now - self._last_start[0] >= wait.quiet_seconds
                and all(
                    now - began >= wait.long_request_seconds
                    for began in self._in_flight.values()
                )
            ):
                return "quiet"
            if now - started >= longest:
                return "max"
            await page.wait_for_timeout(
                min(QUIET_POLL_MS, max(1.0, (longest - (now - started)) * 1000))
            )

    def _should_capture(self, url: str) -> bool:
        """Filter to only capture relevant API-like requests."""
        return self._drop_reason(url) is None

    def _record_drop(self, url: str, reason: str, content_type: str | None = None) -> None:
        setattr(self.stats, reason, getattr(self.stats, reason) + 1)
        if sum(d.reason == reason for d in self.stats.dropped) < DROPPED_EXAMPLES_PER_REASON:
            self.stats.dropped.append(
                DroppedRequest(url=url, reason=reason, content_type=content_type)
            )

    def _note_request(self, url: str) -> bool:
        """Count a request; False (and counted as dropped) if the URL filter rejects it."""
        self.stats.seen += 1
        reason = self._drop_reason(url)
        if reason:
            self._record_drop(url, reason)
        return reason is None

    def _note_response(self, url: str, content_type: str | None) -> bool:
        """Count a response as kept or non-API; True if it should be kept."""
        if self._is_api_like(url, content_type):
            self.stats.kept += 1
            return True
        self._record_drop(url, "non_api", content_type)
        return False

    def _drop_reason(self, url: str) -> str | None:
        """Why the URL filter rejects this request: "static", "other_domain" or None."""
        parsed = urlparse(url)

        # Skip static assets
        skip_extensions = {
            ".js", ".css", ".png", ".jpg", ".jpeg", ".gif", ".svg",
            ".ico", ".woff", ".woff2", ".ttf", ".eot", ".map",
        }
        path_lower = parsed.path.lower()
        if any(path_lower.endswith(ext) for ext in skip_extensions):
            return "static"

        # If we have a target domain, filter to it
        if self.target_domain:
            target = self.target_domain.replace("www.", "")
            host = parsed.hostname or ""
            host = host.replace("www.", "")
            if target not in host:
                return "other_domain"

        return None

    def _is_api_like(self, url: str, content_type: str | None) -> bool:
        """Check if a request looks like an API call."""
        if content_type and any(
            t in content_type
            for t in [
                "application/json",
                "application/xml",
                "text/xml",
                "application/ld+json",
                "application/hal+json",
                "application/vnd.",
                EVENT_STREAM,
            ]
        ):
            return True
        parsed = urlparse(url)
        path = parsed.path.lower()
        api_indicators = [
            "/api/", "/v1/", "/v1.", "/v2/", "/v2.", "/v3/", "/v3.",
            "/graphql", "/rest/", "/ajax/", "/data/", "/feed/",
        ]
        return any(ind in path for ind in api_indicators)

    def _note_websocket(self, sockets: dict[str, WebSocketInfo], params: dict) -> None:
        """Record that the page opened a WebSocket (CDP ``Network.webSocketCreated``).

        Only the URL without its query string is kept: no handshake headers.
        A socket opened again (a reconnect, a reloaded page) adds to the same entry.
        """
        url = params.get("url", "")
        if self._drop_reason(url):
            return
        url = url.split("?", 1)[0].split("#", 1)[0]
        info = next((ws for ws in self.stats.websockets if ws.url == url), None)
        if info is None:
            info = WebSocketInfo(url=url)
            self.stats.websockets.append(info)
        sockets[params.get("requestId", "")] = info

    @staticmethod
    def _note_frame(sockets: dict[str, WebSocketInfo], params: dict, direction: str) -> None:
        """Count one WebSocket frame and keep its shape, never its payload."""
        info = sockets.get(params.get("requestId", ""))
        if info is None:
            return
        if direction == "sent":
            info.frames_sent += 1
        else:
            info.frames_received += 1
        frame = params.get("response", {})
        shape = {
            "direction": direction,
            **frame_shape(frame.get("payloadData", ""), frame.get("opcode", 1)),
        }
        if shape not in info.message_shapes and len(info.message_shapes) < MAX_FRAME_SHAPES:
            info.message_shapes.append(shape)

    def _ensure_playwright(self):
        try:
            from playwright.async_api import async_playwright
            return async_playwright
        except ImportError:
            raise ImportError(
                "Playwright is required for browser capture. "
                "Install it with: pip install site2cli[browser]"
            )

    async def capture_page_traffic(
        self,
        url: str,
        interaction_callback: callable | None = None,
        duration_seconds: int = 30,
        *,
        profile: str | None = None,
        inject_cookies_for: str | None = None,
        more_urls: Sequence[str] = (),
        fixed_wait: float | None = None,
        webmcp: bool = False,
    ) -> list[CapturedExchange]:
        """Launch browser, navigate to URL, capture traffic.

        Args:
            url: The URL to navigate to.
            interaction_callback: Optional async function(page) to interact with the page.
            duration_seconds: Longest wait for traffic if no callback; the wait ends
                earlier once the network has gone quiet (``config.capture_wait``).
            fixed_wait: Wait exactly this many seconds per page instead.
            profile: Browser profile name to use.
            inject_cookies_for: Domain to inject stored cookies for.
            more_urls: Further pages to load, one after another, in the same
                browser context (same cookies, login and extra headers).
            webmcp: Launch Chromium with its experimental WebMCP support on, so
                pages that feature-detect it register their tools. This changes
                what the page sees; without it tools are only read if the
                browser exposes them anyway.

        Returns:
            List of captured request/response exchanges.
        """
        config = self._config
        self._ensure_playwright()
        from site2cli.browser.context import create_browser_context

        cookie_domain = inject_cookies_for or self.target_domain
        async with create_browser_context(
            profile=profile or config.browser.profile,
            inject_cookies_for=cookie_domain,
            chromium_args=WEBMCP_CHROMIUM_ARGS if webmcp else (),
        ) as (browser, context, page):

            # Set up CDP network interception
            client = await context.new_cdp_session(page)
            await client.send("Network.enable")

            request_data: dict[str, dict] = {}
            # --header values may be secrets: keep them out of the capture, and
            # so out of the trace, spec and client built from it.
            hidden = {name.lower() for name in extra_headers.get()}
            # Same for headers stored with `auth header set`, per destination.
            from site2cli.auth.manager import AuthManager
            from site2cli.registry import site_key

            stored = {
                site: {name.lower() for name in names}
                for site, names in AuthManager().header_index().items()
            }

            # Every request the page makes, kept or not, for the quiet wait
            # (issue #100): request id -> when it started. WebSockets never
            # appear here; event streams are removed once recognised.
            in_flight: dict[str, float] = {}
            last_start = [time.monotonic()]
            self._in_flight, self._last_start = in_flight, last_start  # for wait_quiet

            def on_request_will_be_sent(params: dict) -> None:
                req = params.get("request", {})
                url = req.get("url", "")
                if not url.startswith("data:"):
                    in_flight[params.get("requestId", "")] = last_start[0] = time.monotonic()
                if not self._note_request(url):
                    return
                request_id = params.get("requestId", "")
                secret = hidden | stored.get(site_key(url), set())
                headers = [
                    CapturedHeader(name=k, value=v)
                    for k, v in req.get("headers", {}).items()
                    if k.lower() not in secret
                ]
                body = params.get("request", {}).get("postData")
                ct = req.get("headers", {}).get("Content-Type") or req.get(
                    "headers", {}
                ).get("content-type")
                request_data[request_id] = {
                    "request": CapturedRequest(
                        method=req.get("method", "GET"),
                        url=url,
                        headers=headers,
                        body=body,
                        content_type=ct,
                        timestamp=params.get("timestamp", time.time()),
                    ),
                    "start_time": time.time(),
                    "loaded": asyncio.Event(),  # set when the body has arrived
                }

            def on_loading_done(params: dict) -> None:
                in_flight.pop(params.get("requestId", ""), None)
                info = request_data.get(params.get("requestId", ""))
                if info:
                    info["loaded"].set()

            async def on_response_received(params: dict) -> None:
                request_id = params.get("requestId", "")
                if is_event_stream(params.get("response", {}).get("mimeType", "")):
                    in_flight.pop(request_id, None)  # never ends: not "still loading"
                if request_id not in request_data:
                    return
                response = params.get("response", {})
                # Header names keep the server's casing over HTTP/1.1
                # ("Content-Type"); only HTTP/2 lower-cases them.
                resp_ct = next(
                    (v for k, v in response.get("headers", {}).items()
                     if k.lower() == "content-type"),
                    response.get("mimeType", ""),
                )

                # Only capture API-like responses
                req_info = request_data[request_id]
                if not self._note_response(req_info["request"].url, resp_ct):
                    return

                if is_event_stream(resp_ct):
                    # An event stream never finishes loading (issue #11): do not
                    # wait for a body. Its events are added as they arrive.
                    # ponytail: only an EventSource reports events to CDP; a
                    # stream read with fetch() is recorded with no events.
                    # Network.streamResourceContent would cover that.
                    self.stats.streams += 1
                    stream = CapturedResponse(
                        status=response.get("status", 0),
                        headers=[
                            CapturedHeader(name=k, value=v)
                            for k, v in response.get("headers", {}).items()
                        ],
                        content_type=resp_ct,
                        sse_events=[],
                    )
                    streams[request_id] = stream
                    self.exchanges.append(
                        CapturedExchange(
                            request=req_info["request"],
                            response=stream,
                            duration_ms=(time.time() - req_info["start_time"]) * 1000,
                        )
                    )
                    return

                # responseReceived fires when the headers arrive. A large body
                # is not there yet, so wait for the load to finish before asking
                # for it (issue #91); a body that never finishes is given up on.
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(req_info["loaded"].wait(), timeout=BODY_WAIT_SECONDS)
                body = None
                try:
                    result = await client.send(
                        "Network.getResponseBody", {"requestId": request_id}
                    )
                    body = result.get("body")
                except Exception:
                    pass
                if not body:
                    self.stats.no_body += 1

                resp_headers = [
                    CapturedHeader(name=k, value=v)
                    for k, v in response.get("headers", {}).items()
                ]
                captured_resp = CapturedResponse(
                    status=response.get("status", 0),
                    headers=resp_headers,
                    body=body,
                    content_type=resp_ct,
                )
                duration = (time.time() - req_info["start_time"]) * 1000
                self.exchanges.append(
                    CapturedExchange(
                        request=req_info["request"],
                        response=captured_resp,
                        duration_ms=duration,
                    )
                )

            streams: dict[str, CapturedResponse] = {}

            def on_sse_message(params: dict) -> None:
                stream = streams.get(params.get("requestId", ""))
                if stream is not None and len(stream.sse_events or []) < MAX_CAPTURED_EVENTS:
                    stream.sse_events.append(
                        {
                            "event": params.get("eventName") or "message",
                            "data": params.get("data", ""),
                            "id": params.get("eventId", ""),
                        }
                    )

            sockets: dict[str, WebSocketInfo] = {}
            client.on("Network.eventSourceMessageReceived", on_sse_message)
            client.on("Network.webSocketCreated", lambda p: self._note_websocket(sockets, p))
            client.on(
                "Network.webSocketFrameReceived",
                lambda p: self._note_frame(sockets, p, "received"),
            )
            client.on(
                "Network.webSocketFrameSent", lambda p: self._note_frame(sockets, p, "sent")
            )
            client.on("Network.requestWillBeSent", on_request_will_be_sent)
            reading: list[asyncio.Future[None]] = []
            client.on(
                "Network.responseReceived",
                lambda p: reading.append(asyncio.ensure_future(on_response_received(p))),
            )
            client.on("Network.loadingFinished", on_loading_done)
            client.on("Network.loadingFailed", on_loading_done)

            # Plain GET navigations only: nothing is clicked or submitted here.
            for page_url in [url, *more_urls]:
                seen_before, kept_before = self.stats.seen, self.stats.kept

                # Navigate (fall back to domcontentloaded if networkidle times out)
                try:
                    await page.goto(
                        page_url, wait_until="networkidle", timeout=config.browser.timeout_ms
                    )
                except Exception:
                    await page.goto(
                        page_url,
                        wait_until="domcontentloaded",
                        timeout=config.browser.timeout_ms,
                    )
                    await page.wait_for_timeout(3000)

                # Dismiss cookie banners before interaction
                try:
                    from site2cli.browser.cookie_banner import dismiss_cookie_banner

                    await dismiss_cookie_banner(page)
                except Exception:
                    pass

                visit = PageVisit(url=page_url, final_url=page.url)

                # Detect auth pages and log warning
                try:
                    from site2cli.browser.detectors import detect_auth_page

                    auth_result = await detect_auth_page(page)
                    if auth_result.detected:
                        visit.auth_page = auth_result.kind
                        import logging

                        logging.getLogger("site2cli").warning(
                            "Auth page detected (%s). Some traffic may still be captured.",
                            auth_result.kind,
                        )
                except Exception:
                    pass

                if not self.stats.pages:
                    self.stats.final_url = visit.final_url
                    self.stats.auth_page = visit.auth_page

                if interaction_callback:
                    await interaction_callback(page)
                else:
                    # Wait for dynamic content and API calls: until the network
                    # has gone quiet, within a minimum and a maximum (issue #100).
                    wait = config.capture_wait
                    longest = min(duration_seconds, config.browser.timeout_ms / 1000)
                    shortest = min(wait.min_seconds, longest)
                    if fixed_wait is not None:
                        shortest = longest = fixed_wait
                    started = time.monotonic()
                    visit.wait_stopped = await self.wait_quiet(page, shortest, longest)
                    if fixed_wait is not None:
                        visit.wait_stopped = "fixed"
                    visit.waited_seconds = round(time.monotonic() - started, 2)

                await self._note_webmcp_tools(page)

                # ponytail: a response that arrives after the next navigation starts
                # is counted for the next page. Tag requests by CDP frame/loader id
                # if per-page numbers ever need to be exact.
                visit.seen = self.stats.seen - seen_before
                visit.kept = self.stats.kept - kept_before
                self.stats.pages.append(visit)

            # Responses still being read when the wait ended would be lost.
            if reading:
                await asyncio.wait(reading, timeout=BODY_WAIT_SECONDS)

            # Auto-probe: if no API exchanges captured, discover and fetch
            # API-like links from the page (handles static doc homepages)
            if not self.exchanges:
                await self._auto_probe_links(page)

        return self.exchanges

    async def _note_webmcp_tools(self, page) -> None:
        """Record the WebMCP tools the loaded page declares (issue #22).

        Read-only: nothing is injected before the page loads and no tool is
        called. Tools are recorded, never registered as actions.
        """
        try:
            # The listing function may be the page's own: one that never settles
            # or throws must not hold up or abort the capture.
            found = await asyncio.wait_for(
                page.evaluate(_WEBMCP_TOOLS_JS), timeout=WEBMCP_LIST_SECONDS
            )
        except Exception:
            # Timed out, threw, or the page went away: its tools are unknown,
            # which is not the same as "declares none".
            self.stats.webmcp_unread += 1
            return
        self.stats.webmcp_api = self.stats.webmcp_api or found.get("api")
        # The document that answered, which need not be the URL navigated to.
        where = found["url"].split("?", 1)[0].split("#", 1)[0]
        # A page loaded again replaces its own earlier snapshot.
        self.stats.webmcp_tools = [t for t in self.stats.webmcp_tools if t.page != where]
        if where not in self.stats.webmcp_pages:
            self.stats.webmcp_pages.append(where)
        room = MAX_WEBMCP_TOOLS - len(self.stats.webmcp_tools)
        for tool in found.get("tools", [])[: max(room, 0)]:
            self.stats.webmcp_tools.append(
                WebMCPTool(
                    name=tool["name"],
                    description=tool["description"],
                    input_schema=tool["inputSchema"],
                    annotations=tool["annotations"],
                    page=where,
                    source=tool["source"],
                )
            )

    async def _auto_probe_links(self, page) -> None:
        """Discover API-like links on the page and fetch them to capture traffic.

        When a homepage is static documentation (no XHR on load), this finds
        links that point to API endpoints and navigates to them.
        """
        try:
            links = await page.evaluate("""() => {
                const anchors = document.querySelectorAll('a[href]');
                const seen = new Set();
                const results = [];
                for (const a of anchors) {
                    const href = a.href;
                    if (!href || seen.has(href)) continue;
                    seen.add(href);
                    results.push(href);
                }
                return results;
            }""")

            # Filter to API-like links on the target domain
            api_links = []
            rest_links = []
            for link in links:
                parsed = urlparse(link)
                host = (parsed.hostname or "").replace("www.", "")
                target = (self.target_domain or "").replace("www.", "")
                if target and target not in host:
                    continue
                if not self._should_capture(link):
                    continue
                path = parsed.path.lower().rstrip("/")
                if not path or path == urlparse(page.url).path.lower().rstrip("/"):
                    continue  # skip current page
                # Priority 1: paths with API indicators
                if any(
                    ind in path
                    for ind in [
                        "/api/", "/v1/", "/v1.", "/v2/", "/v2.", "/v3/", "/v3.",
                        "/graphql", "/rest/", "/data/", "/feed/",
                    ]
                ):
                    api_links.append(link)
                # Priority 2: clean REST-like paths (e.g., /posts, /users)
                # Single-segment, no extension, no query — likely REST resources
                elif (
                    path.count("/") == 1
                    and "." not in path.split("/")[-1]
                    and not parsed.query
                ):
                    rest_links.append(link)

            # Probe API-indicator links first, then REST-like paths
            probe_links = api_links[:5] or rest_links[:5]
            for link in probe_links:
                try:
                    await page.goto(
                        link,
                        wait_until="networkidle",
                        timeout=10000,
                    )
                    await page.wait_for_timeout(500)
                except Exception:
                    pass
        except Exception:
            pass

    def get_api_exchanges(self) -> list[CapturedExchange]:
        """Return only exchanges that look like API calls."""
        return [
            ex
            for ex in self.exchanges
            if self._is_api_like(ex.request.url, ex.response.content_type)
        ]

    def summarize(self) -> dict:
        """Return a summary of captured traffic."""
        api_exchanges = self.get_api_exchanges()
        endpoints: dict[str, int] = {}
        for ex in api_exchanges:
            parsed = urlparse(ex.request.url)
            key = f"{ex.request.method} {parsed.path}"
            endpoints[key] = endpoints.get(key, 0) + 1

        return {
            "total_requests": len(self.exchanges),
            "api_requests": len(api_exchanges),
            "unique_endpoints": len(endpoints),
            "endpoints": endpoints,
        }
