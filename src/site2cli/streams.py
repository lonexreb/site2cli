"""Streaming APIs (issue #11): the Server-Sent Events line protocol and frame shapes.

Pure helpers shared by capture, analysis and the direct-API tier. Nothing here
opens a connection.
"""

from __future__ import annotations

import codecs
import json

EVENT_STREAM = "text/event-stream"
# ponytail: fixed caps on what discovery keeps of a stream; make them
# configurable if a site's first few events/frames are not representative.
MAX_CAPTURED_EVENTS = 5  # SSE events kept per captured response
MAX_FRAME_SHAPES = 5  # distinct WebSocket message shapes kept per socket
MAX_SHAPE_KEYS = 20  # top-level key names kept per shape


def is_event_stream(content_type: str | None) -> bool:
    return EVENT_STREAM in (content_type or "").lower()


def parse_data(data: str) -> object:
    """An event's ``data`` as JSON when it is JSON, else the text itself."""
    try:
        return json.loads(data)
    except ValueError:
        return data


class SSEParser:
    """Incremental parser for ``text/event-stream`` (WHATWG HTML, section 9.2.6).

    Feed it the bytes as they arrive; each call returns the events completed
    by that chunk as ``{"event", "data", "id"}`` with ``data`` still text. An
    event that the stream ends in the middle of is never dispatched, as in a
    browser.
    """

    # ponytail: "id" is the id sent with that event (None when it sent none),
    # not the browser's sticky lastEventId, and "retry:" is ignored. Both
    # matter once reconnection / Last-Event-ID is implemented.

    def __init__(self) -> None:
        self._decode = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._buffer = ""
        self._started = False
        self._after_cr = False  # the last chunk ended in CR: an LF next is its other half
        self._reset()

    def _reset(self) -> None:
        self._event = ""
        self._data: list[str] = []
        self._id: str | None = None

    def feed(self, chunk: bytes) -> list[dict]:
        text = self._decode.decode(chunk)
        if not text:
            return []
        if not self._started:
            self._started = True
            text = text.removeprefix(chr(0xFEFF))  # a leading byte-order mark
        # A CR ends its line at once (a CR-only stream must not lag one chunk
        # behind); a CRLF split across two chunks is still one line ending.
        if self._after_cr:
            text = text.removeprefix("\n")
        self._after_cr = text.endswith("\r")
        lines = (self._buffer + text).replace("\r\n", "\n").replace("\r", "\n").split("\n")
        self._buffer = lines.pop()  # the line still being received
        events = []
        for line in lines:
            event = self._line(line)
            if event is not None:
                events.append(event)
        return events

    def _line(self, line: str) -> dict | None:
        if not line:  # a blank line dispatches what was collected
            event = None
            if self._data:
                event = {
                    "event": self._event or "message",
                    "data": "\n".join(self._data),
                    "id": self._id,
                }
            self._reset()
            return event
        # A comment line (":keep-alive") has an empty field name: ignored below.
        field, _, value = line.partition(":")
        value = value.removeprefix(" ")
        if field == "data":
            self._data.append(value)
        elif field == "event":
            self._event = value
        elif field == "id" and "\0" not in value:
            self._id = value
        return None


def frame_shape(payload: str, opcode: int = 1) -> dict:
    """What a WebSocket message looks like, without its content.

    Payloads can carry tokens or personal data, so only the kind and, for a
    JSON object, its top-level key names are kept.
    """
    if opcode != 1:  # 2 is binary (CDP hands it over base64-encoded)
        return {"kind": "binary"}
    try:
        data = json.loads(payload)
    except ValueError:
        return {"kind": "text"}
    if isinstance(data, dict):
        return {"kind": "json", "type": "object", "keys": sorted(map(str, data))[:MAX_SHAPE_KEYS]}
    return {"kind": "json", "type": "array" if isinstance(data, list) else "scalar"}
