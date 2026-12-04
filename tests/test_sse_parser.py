"""The Server-Sent Events line protocol and WebSocket frame shapes (issue #11). Pure."""

from __future__ import annotations

import json

import pytest

from site2cli.streams import SSEParser, frame_shape, parse_data


def _parse(*chunks: bytes) -> list[dict]:
    parser = SSEParser()
    return [event for chunk in chunks for event in parser.feed(chunk)]


def test_blank_line_dispatches_and_defaults_apply() -> None:
    assert _parse(b"data: hello\n\n") == [{"event": "message", "data": "hello", "id": None}]


def test_event_id_and_multi_line_data() -> None:
    events = _parse(b"event: price\nid: 7\ndata: {\"a\":\ndata: 1}\n\ndata: next\n\n")

    assert events == [
        {"event": "price", "data": '{"a":\n1}', "id": "7"},
        {"event": "message", "data": "next", "id": None},  # name and id do not carry over
    ]
    assert parse_data(events[0]["data"]) == {"a": 1}
    assert parse_data(events[1]["data"]) == "next"


def test_comments_unknown_fields_and_retry_are_ignored() -> None:
    assert _parse(b": keep-alive\n\nretry: 5000\nfoo: bar\n:another\ndata: x\n\n") == [
        {"event": "message", "data": "x", "id": None}
    ]


def test_only_one_leading_space_is_stripped_and_a_bare_field_has_an_empty_value() -> None:
    events = _parse(b"data:  two spaces\n\ndata:none\n\ndata\n\n")

    assert [e["data"] for e in events] == [" two spaces", "none", ""]


def test_a_block_without_data_is_not_dispatched() -> None:
    assert _parse(b"event: ping\nid: 1\n\ndata: real\n\n") == [
        {"event": "message", "data": "real", "id": None}
    ]


def test_an_unfinished_event_is_never_dispatched() -> None:
    assert _parse(b"data: complete\n\ndata: cut off\n") == [
        {"event": "message", "data": "complete", "id": None}
    ]


@pytest.mark.parametrize("newline", [b"\n", b"\r\n", b"\r"])
def test_every_line_ending(newline: bytes) -> None:
    raw = newline.join([b"event: a", b"data: 1", b"", b"data: 2", b"", b""])

    assert [(e["event"], e["data"]) for e in _parse(raw)] == [("a", "1"), ("message", "2")]


@pytest.mark.parametrize("newline", [b"\n", b"\r\n", b"\r"])
def test_chunk_boundaries_do_not_matter(newline: bytes) -> None:
    """One byte at a time: splits a CRLF, a field name and a multi-byte character."""
    raw = newline.join(["event: café".encode(), b"data: {\"n\": 1}", b"", b"data: z", b"", b""])
    whole = _parse(raw)

    assert _parse(*[raw[i : i + 1] for i in range(len(raw))]) == whole
    assert [(e["event"], e["data"]) for e in whole] == [("café", '{"n": 1}'), ("message", "z")]


def test_leading_bom_and_an_id_with_a_null_are_dropped() -> None:
    assert _parse(b"\xef\xbb\xbfid: a\0b\ndata: x\n\n") == [
        {"event": "message", "data": "x", "id": None}
    ]


# --- WebSocket frame shapes: what is kept is never the payload ---


@pytest.mark.parametrize(
    "payload, opcode, expected",
    [
        (
            json.dumps({"type": "tick", "token": "s3cret"}),
            1,
            {"kind": "json", "type": "object", "keys": ["token", "type"]},
        ),
        ("[1, 2]", 1, {"kind": "json", "type": "array"}),
        ("42", 1, {"kind": "json", "type": "scalar"}),
        ("hello s3cret", 1, {"kind": "text"}),
        ("czNjcmV0", 2, {"kind": "binary"}),
    ],
)
def test_frame_shape_keeps_keys_never_values(payload: str, opcode: int, expected: dict) -> None:
    shape = frame_shape(payload, opcode)

    assert shape == expected
    assert "s3cret" not in json.dumps(shape)
