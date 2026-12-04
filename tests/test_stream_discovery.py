"""Discovery of streaming APIs: Server-Sent Events and WebSockets (issue #11).

A WebSocket is only recorded (URL, counts, message shapes); it gets no action.
"""

from __future__ import annotations

import base64
import hashlib
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterator

import pytest
from typer.testing import CliRunner

from site2cli import cli
from site2cli.cli import _merge_endpoints
from site2cli.config import get_config, reset_config
from site2cli.discovery.analyzer import TrafficAnalyzer
from site2cli.discovery.capture import BODY_WAIT_SECONDS, TrafficCapture
from site2cli.discovery.spec_generator import load_spec
from site2cli.discovery.trace import save_trace
from site2cli.models import (
    CapturedExchange,
    CapturedRequest,
    CapturedResponse,
    CaptureStats,
    WebSocketInfo,
)
from site2cli.registry import SiteRegistry
from site2cli.streams import MAX_CAPTURED_EVENTS, MAX_FRAME_SHAPES

PAGE = b"""<html><script>
new EventSource('/events?topic=acme').addEventListener('price', () => {});
const ws = new WebSocket('ws://' + location.host + '/socket?token=s3cret');
ws.onopen = () => ws.send(JSON.stringify({subscribe: 'prices', auth: 's3cret'}));
</script></html>"""


@pytest.fixture(autouse=True)
def _isolate_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    reset_config()
    yield
    reset_config()


class _Live(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?")[0]
        try:
            if path == "/socket":
                return self._socket()
            self.send_response(200)
            if path == "/events":
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for n in range(300):  # never finishes while the page is open
                    data = json.dumps({"symbol": "ACME", "value": n})
                    self.wfile.write(f"event: price\ndata: {data}\n\ndata: plain {n}\n\n".encode())
                    self.wfile.flush()
                    time.sleep(0.1)
                return
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(PAGE)))
            self.end_headers()
            self.wfile.write(PAGE)
        except OSError:
            pass  # the browser went away

    def _socket(self) -> None:
        """The smallest WebSocket server: handshake, three unmasked text frames."""
        key = self.headers["Sec-WebSocket-Key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
        accept = base64.b64encode(hashlib.sha1(key.encode()).digest()).decode()
        self.wfile.write(
            b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
            b"Connection: Upgrade\r\nSec-WebSocket-Accept: " + accept.encode() + b"\r\n\r\n"
        )
        for text in ('{"type": "tick", "secret": "s3cret"}', '{"type": "tick"}', "pong s3cret"):
            self.wfile.write(bytes([0x81, len(text)]) + text.encode())
        self.wfile.flush()
        time.sleep(3)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def base_url() -> Iterator[str]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Live)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def _sse_exchange(events: list[dict] | None, url: str = "http://local.test/events") -> object:
    return CapturedExchange(
        request=CapturedRequest(method="GET", url=url),
        response=CapturedResponse(
            status=200, content_type="text/event-stream", sse_events=events
        ),
    )


# --- real Chromium ---


@pytest.mark.asyncio
async def test_browser_capture_finds_the_event_stream_and_the_websocket(base_url: str) -> None:
    try:
        from playwright.async_api import async_playwright

        async with async_playwright() as pw:
            await (await pw.chromium.launch()).close()
    except Exception as exc:  # package or browser binary missing
        pytest.skip(f"Chromium not available: {type(exc).__name__}")
    get_config().browser.timeout_ms = 1500  # an open stream keeps the network busy

    capture = TrafficCapture("127.0.0.1")
    started = time.monotonic()
    exchanges = await capture.capture_page_traffic(base_url + "/", duration_seconds=1)
    elapsed = time.monotonic() - started

    # The stream never finishes loading: waiting for its body would add the full cap.
    assert elapsed < BODY_WAIT_SECONDS, elapsed
    stream = next(e for e in exchanges if "/events" in e.request.url)
    assert stream.response.body is None
    assert 0 < len(stream.response.sse_events) <= MAX_CAPTURED_EVENTS
    assert capture.stats.streams >= 1 and capture.stats.no_body == 0

    (endpoint,) = [e for e in TrafficAnalyzer(exchanges).extract_endpoints() if e.stream]
    assert (endpoint.method, endpoint.path_pattern) == ("GET", "/events")
    assert endpoint.stream["kind"] == "sse"
    assert endpoint.stream["events"] == ["price", "message"]
    assert endpoint.stream["shapes"] == {"price": ["symbol", "value"]}
    assert endpoint.stream["example"] == {"symbol": "ACME", "value": 0}
    assert [p.name for p in endpoint.parameters] == ["topic"]

    (socket,) = capture.stats.websockets
    assert socket.url == base_url.replace("http", "ws") + "/socket"  # no query string
    # At least: the page is loaded again when the open stream keeps it from going idle.
    assert socket.frames_received >= 3 and socket.frames_sent >= 1
    assert socket.message_shapes == [
        {"direction": "sent", "kind": "json", "type": "object", "keys": ["auth", "subscribe"]},
        {"direction": "received", "kind": "json", "type": "object", "keys": ["secret", "type"]},
        {"direction": "received", "kind": "json", "type": "object", "keys": ["type"]},
        {"direction": "received", "kind": "text"},
    ]
    assert "s3cret" not in capture.stats.model_dump_json()
    assert not any("/socket" in e.request.url for e in exchanges)  # not an HTTP exchange


# --- the same handlers, with synthetic CDP events ---


def test_websocket_frames_are_counted_and_only_a_bounded_sample_of_shapes_is_kept() -> None:
    capture = TrafficCapture("shop.test")
    sockets: dict[str, WebSocketInfo] = {}
    capture._note_websocket(sockets, {"requestId": "1", "url": "wss://shop.test/live?jwt=abc#x"})
    capture._note_websocket(sockets, {"requestId": "2", "url": "wss://tracker.example/t"})
    for n in range(12):
        frame = {"opcode": 1, "payloadData": json.dumps({f"key{n}": "s3cret"})}
        capture._note_frame(sockets, {"requestId": "1", "response": frame}, "received")
    capture._note_frame(sockets, {"requestId": "2", "response": {"payloadData": "x"}}, "sent")
    capture._note_frame(sockets, {"requestId": "9", "response": {"payloadData": "x"}}, "sent")

    capture._note_websocket(sockets, {"requestId": "3", "url": "wss://shop.test/live?jwt=new"})
    capture._note_frame(sockets, {"requestId": "3", "response": {"payloadData": "x"}}, "sent")

    # The other domain's socket is not recorded; a reconnect is the same socket.
    (socket,) = capture.stats.websockets
    assert socket.url == "wss://shop.test/live"
    assert (socket.frames_received, socket.frames_sent) == (12, 1)  # every frame is counted
    assert len(socket.message_shapes) == MAX_FRAME_SHAPES
    assert "s3cret" not in capture.stats.model_dump_json()
    assert "abc" not in capture.stats.model_dump_json()


def test_event_stream_is_api_like_whatever_its_path() -> None:
    capture = TrafficCapture("shop.test")

    assert capture._is_api_like("https://shop.test/updates", "text/event-stream; charset=utf-8")
    assert not capture._is_api_like("https://shop.test/updates", "text/html")


def test_analyzer_builds_the_stream_hint() -> None:
    events = [
        {"event": "price", "data": '{"symbol": "A", "value": 1}', "id": "1"},
        {"event": "message", "data": "hello", "id": ""},
        {"event": "price", "data": '{"other": 1}', "id": "2"},
    ]
    silent, seen, plain = TrafficAnalyzer(
        [
            _sse_exchange([], "http://local.test/silent"),
            _sse_exchange(events),
            CapturedExchange(
                request=CapturedRequest(method="GET", url="http://local.test/api/items"),
                response=CapturedResponse(status=200, content_type="application/json", body="{}"),
            ),
        ]
    ).extract_endpoints()

    assert silent.stream == {"kind": "sse", "events": [], "shapes": {}}  # still a stream
    assert seen.stream == {
        "kind": "sse",
        "events": ["price", "message"],
        "shapes": {"price": ["symbol", "value"]},  # the first shape seen for a name
        "example": {"symbol": "A", "value": 1},
    }
    assert plain.stream is None


def test_rediscovery_keeps_a_stream_hint_and_fills_an_empty_one() -> None:
    (empty,) = TrafficAnalyzer([_sse_exchange([])]).extract_endpoints()
    (full,) = TrafficAnalyzer(
        [_sse_exchange([{"event": "price", "data": "1", "id": ""}])]
    ).extract_endpoints()

    assert _merge_endpoints([empty], [full])[0].stream["events"] == ["price"]
    assert _merge_endpoints([full], [empty])[0].stream["events"] == ["price"]


def test_discover_lists_the_stream_as_an_action_and_the_websocket_as_not_runnable(
    tmp_path: Path,
) -> None:
    exchange = _sse_exchange([{"event": "price", "data": '{"symbol": "A"}', "id": ""}])
    shape = {"direction": "received", "kind": "json", "type": "object", "keys": ["type"]}
    socket = WebSocketInfo(
        url="ws://local.test/socket", frames_received=3, frames_sent=1, message_shapes=[shape]
    )
    with_socket, without = tmp_path / "a.json", tmp_path / "b.json"
    save_trace([exchange], with_socket, stats=CaptureStats(seen=1, kept=1, websockets=[socket]))
    save_trace([exchange], without, stats=CaptureStats(seen=1, kept=1))
    args = ["discover", "http://local.test/", "--no-enhance", "--replay"]

    first = CliRunner().invoke(cli.app, [*args, str(with_socket)])
    again = CliRunner().invoke(cli.app, [*args, str(without)])

    assert first.exit_code == 0, first.output
    assert "not runnable yet" in first.output and "ws://local.test/socket" in first.output
    assert "event stream, events: price" in first.output
    site = SiteRegistry(get_config().db_path).get_site("local.test")
    (action,) = site.actions  # the stream is runnable; the WebSocket got no action
    assert action.endpoint.stream["events"] == ["price"]
    spec = load_spec(Path(site.openapi_spec_path))
    assert spec["paths"]["/events"]["get"]["x-stream"]["kind"] == "sse"
    assert "example" not in spec["paths"]["/events"]["get"]["x-stream"]
    # A later run on a page without the socket still lists it.
    assert again.exit_code == 0, again.output
    assert spec["x-websockets"] == [
        {
            "url": "ws://local.test/socket",
            "runnable": False,
            "framesReceived": 3,
            "framesSent": 1,
            "messageShapes": [shape],
        }
    ]
    assert "def get_events" not in Path(site.client_module_path).read_text()
