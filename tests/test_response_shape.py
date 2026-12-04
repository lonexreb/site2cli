"""Discovery records a response shape even for large or body-less captures (issue #91)."""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Iterator

import pytest

from site2cli.discovery.analyzer import TrafficAnalyzer
from site2cli.models import CapturedExchange, CapturedRequest, CapturedResponse

BIG = json.dumps({"items": [{"id": i, "note": "x" * 200} for i in range(1500)], "total": 1500})


class _Slow(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/":
            body = b"<html><script>fetch('/orders')</script></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        data = BIG.encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        # Headers first, then the body in pieces: the browser reports the
        # response long before its content is complete.
        for start in range(0, len(data), 60_000):
            self.wfile.write(data[start : start + 60_000])
            self.wfile.flush()
            time.sleep(0.15)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def base_url() -> Iterator[str]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Slow)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def _exchange(body: str | None) -> CapturedExchange:
    return CapturedExchange(
        request=CapturedRequest(method="GET", url="http://local.test/api/orders"),
        response=CapturedResponse(status=200, body=body, content_type="application/json"),
    )


def test_shape_comes_from_the_first_exchange_that_has_a_body() -> None:
    exchanges = [_exchange(None), _exchange("not json"), _exchange('{"items": [], "total": 0}')]
    (endpoint,) = TrafficAnalyzer(exchanges).extract_endpoints()
    assert endpoint.example_response == {"items": [], "total": 0}
    assert set(endpoint.response_schema["properties"]) == {"items", "total"}


@pytest.mark.asyncio
async def test_large_slow_response_keeps_its_body(base_url: str) -> None:
    try:
        from playwright.async_api import async_playwright

        async with async_playwright() as pw:
            await (await pw.chromium.launch()).close()
    except Exception as exc:  # package or browser binary missing
        pytest.skip(f"Chromium not available: {type(exc).__name__}")
    from site2cli.discovery.capture import TrafficCapture

    capture = TrafficCapture("127.0.0.1")
    exchanges = await capture.capture_page_traffic(base_url + "/", duration_seconds=1)

    (orders,) = [e for e in exchanges if e.request.url.endswith("/orders")]
    assert orders.response.body and json.loads(orders.response.body)["total"] == 1500
    assert capture.stats.no_body == 0
