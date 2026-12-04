"""`run --all-pages` and pagination detection (issue #7, second increment).

A local server holds a 45-item collection behind each supported style, plus
the ways a real server misbehaves. Requests are counted on the server.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterator
from urllib.parse import parse_qs, urlparse

import pytest
from typer.testing import CliRunner

from site2cli import cli
from site2cli.cli import _merge_endpoints
from site2cli.config import get_config, reset_config
from site2cli.discovery.analyzer import TrafficAnalyzer
from site2cli.discovery.client_generator import generate_client_code
from site2cli.discovery.spec_generator import generate_openapi_spec
from site2cli.har import HarRecorder
from site2cli.models import (
    CapturedExchange,
    CapturedHeader,
    CapturedRequest,
    CapturedResponse,
    DiscoveredAPI,
    EndpointInfo,
    ParameterInfo,
    SiteAction,
    SiteEntry,
    Tier,
)
from site2cli.registry import SiteRegistry
from site2cli.router import Router
from site2cli.tiers.direct_api import DirectAPIExecutor
from site2cli.tiers.pagination import next_link

ITEMS = [{"id": i} for i in range(1, 46)]
IDS = [i["id"] for i in ITEMS]
PAGE = {"style": "page", "param": "paging[current]", "size_param": "paging[pageSize]"}
BOTH_PATHS = pytest.mark.parametrize("use_client", [False, True])
CURSOR = {"style": "cursor", "param": "cursor", "field": "next_cursor", "confirmed": True}
_CURSOR_PATHS = ("/cursor", "/graph", "/nexturl", "/offsite", "/loop", "/ignores")


@pytest.fixture(autouse=True)
def _isolate_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    reset_config()
    yield
    reset_config()


class _Collection(BaseHTTPRequestHandler):
    def _serve(self) -> None:
        self.server.hits.append(f"{self.command} {self.path}")  # type: ignore[attr-defined]
        url = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        page = int(q.get("paging[current]", q.get("page", 1)))
        size = int(q.get("paging[pageSize]", 10))
        rows = ITEMS[(page - 1) * size : page * size]
        status, headers = 200, {}
        if url.path == "/grid":  # Magento-like: states the total
            body: object = {"items": rows, "totalRecords": len(ITEMS)}
        elif url.path == "/plain":  # no total; "count" is this page's length
            body = {"items": rows, "count": len(rows)}
        elif url.path == "/offset":  # the server caps the page size at 10
            start = int(q.get("offset", 0))
            body = {"results": ITEMS[start : start + min(int(q.get("limit", 10)), 10)]}
        elif url.path == "/link":
            body = rows
            if page * size < len(ITEMS):
                headers["Link"] = (
                    f'</link?page={page + 1}>; rel="next", </link?page=1>; rel="first"'
                )
        elif url.path == "/elsewhere":
            body = rows
            headers["Link"] = '</other?page=2>; rel="next"'
        elif url.path == "/stuck":  # ignores the page parameter
            body = {"items": ITEMS[:10]}
        elif url.path == "/expires" and page >= 2:
            status, body = 401, {"message": "login"}
        elif url.path == "/cycle":  # A, B, A, B... each with a fresh cursor
            n = int((q.get("cursor") or "c0")[1:])
            body = {"items": ITEMS[(n % 2) * 10 : (n % 2) * 10 + 10], "next_cursor": f"c{n + 1}"}
        elif url.path == "/pagecycle":  # the same for a page-number endpoint
            body = {"items": ITEMS[(page % 2) * 10 : (page % 2) * 10 + 10]}
        elif url.path.startswith("/users/"):
            # The next page names another user's id in its query.
            host = self.headers["Host"]
            body = {"items": rows, "next": f"http://{host}{url.path}?cursor=c10&id=2"}
            headers["Link"] = f'<{url.path}?page=2&id=2>; rel="next"'
        elif url.path in _CURSOR_PATHS:
            body = self._cursor_page(url.path, q)
        elif url.path == "/ambiguous":
            body = {"items": rows, "related": [{"id": 99}]}
        else:
            body = {"items": rows}
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(raw)

    def _cursor_page(self, path: str, q: dict) -> dict:
        """A page of 10 from the token `c<index>`, in each cursor dialect."""
        host = self.headers["Host"]
        size = min(int(q.get("limit", 10)), 10)
        start = int((q.get("cursor") or q.get("after") or "c0")[1:])
        if path == "/ignores":  # the cursor parameter means nothing to this server
            start = 0
        rows = ITEMS[start : start + size]
        more = start + size < len(ITEMS)
        token = f"c{start + size}" if more else None
        if path == "/graph":
            # endCursor stays set on the last page, as in Relay: hasNextPage decides.
            info = {"endCursor": f"c{start + size}", "hasNextPage": more}
            return {"items": rows, "pageInfo": info}
        if path == "/nexturl":
            url = f"http://{host}/nexturl?cursor={token}&limit={size}" if more else None
            return {"items": rows, "next": url}
        if path == "/offsite":  # same server, another origin: a hit would be a leak
            port = host.split(":")[1]
            return {"items": rows, "next": f"http://localhost:{port}/offsite?cursor={token}"}
        if path == "/loop":  # new items every time, but the token never moves on
            return {"items": rows, "next_cursor": "c10"}
        return {"items": rows, "next_cursor": token}

    do_GET = do_POST = _serve  # noqa: N815

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def server() -> Iterator[ThreadingHTTPServer]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Collection)
    srv.hits = []  # type: ignore[attr-defined]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


def _endpoint(path: str, hint: dict | None, method: str = "GET") -> EndpointInfo:
    names = {
        "page": ["paging[current]", "paging[pageSize]"],
        "offset": ["offset", "limit"],
        "cursor": [(hint or {}).get("param") or "cursor", "limit"],
    }.get((hint or {}).get("style", ""), [])
    return EndpointInfo(
        method=method,
        path_pattern=path,
        parameters=[ParameterInfo(name=n, param_type="integer", example="1") for n in names],
        response_content_type="application/json",
        pagination=hint,
    )


def _site(
    server: ThreadingHTTPServer, endpoint: EndpointInfo, tmp_path: Path, use_client: bool
) -> SiteEntry:
    base = f"http://127.0.0.1:{server.server_address[1]}"
    site = SiteEntry(
        domain="local.test",
        base_url=base,
        actions=[SiteAction(name="list", tier=Tier.API, endpoint=endpoint)],
    )
    if use_client:
        api = DiscoveredAPI(site_url=base, base_url=base, endpoints=[endpoint])
        spec = generate_openapi_spec(api)
        path = tmp_path / "client.py"
        path.write_text(generate_client_code(spec))
        site.client_module_path = str(path)
    return site


async def _all(
    server: ThreadingHTTPServer,
    tmp_path: Path,
    use_client: bool,
    path: str,
    hint: dict | None,
    params: dict | None = None,
    method: str = "GET",
) -> dict:
    endpoint = _endpoint(path, hint, method)
    site = _site(server, endpoint, tmp_path, use_client)
    return await DirectAPIExecutor().execute_all_pages(site, endpoint, params or {})


# --- the three styles ---


@BOTH_PATHS
@pytest.mark.asyncio
async def test_page_number_style_stops_at_the_reported_total(
    server: ThreadingHTTPServer, tmp_path: Path, use_client: bool
) -> None:
    result = await _all(server, tmp_path, use_client, "/grid", PAGE)

    assert result["outcome"] == "success"
    assert result["transport"] == ("generated_client" if use_client else "http")
    assert [i["id"] for i in result["data"]["items"]] == IDS
    assert result["data"]["totalRecords"] == 45  # first page's other fields are kept
    assert result["pagination"] == {
        "pages": 5, "items": 45, "complete": True, "stopped": "reported total reached (45)",
    }
    assert len(server.hits) == 5  # no sixth request once the total is in hand
    assert "paging%5Bcurrent%5D=5" in server.hits[-1]


@BOTH_PATHS
@pytest.mark.asyncio
async def test_without_a_total_it_ends_on_the_empty_page_and_keeps_caller_arguments(
    server: ThreadingHTTPServer, tmp_path: Path, use_client: bool
) -> None:
    """`count` here is the page's own length: it must not be read as the total."""
    result = await _all(server, tmp_path, use_client, "/plain", PAGE, {"paging[pageSize]": 20})

    assert [i["id"] for i in result["data"]["items"]] == IDS
    assert result["pagination"] == {
        "pages": 4, "items": 45, "complete": True, "stopped": "empty page",
    }
    assert all("paging%5BpageSize%5D=20" in hit for hit in server.hits)


@BOTH_PATHS
@pytest.mark.asyncio
async def test_offset_style_advances_by_what_the_server_returned(
    server: ThreadingHTTPServer, tmp_path: Path, use_client: bool
) -> None:
    """limit=20 is capped to 10 by the server; stepping by 20 would skip items."""
    hint = {"style": "offset", "param": "offset", "size_param": "limit"}
    result = await _all(server, tmp_path, use_client, "/offset", hint, {"limit": 20})

    assert [i["id"] for i in result["data"]["results"]] == IDS
    assert result["pagination"]["complete"] is True
    assert [h.split("offset=")[1].split("&")[0] for h in server.hits] == [
        "0", "10", "20", "30", "40", "45",
    ]


@BOTH_PATHS
@pytest.mark.asyncio
async def test_link_header_style_follows_rel_next(
    server: ThreadingHTTPServer, tmp_path: Path, use_client: bool
) -> None:
    result = await _all(server, tmp_path, use_client, "/link", {"style": "link"})

    assert [i["id"] for i in result["data"]] == IDS  # a top-level array stays one
    assert result["pagination"] == {
        "pages": 5, "items": 45, "complete": True, "stopped": "no next link",
    }
    assert result["transport"] == "http"  # the generated client hides response headers
    assert server.hits[1:] == [f"GET /link?page={n}" for n in range(2, 6)]


@pytest.mark.asyncio
async def test_next_link_to_another_endpoint_is_not_followed(
    server: ThreadingHTTPServer, tmp_path: Path
) -> None:
    result = await _all(server, tmp_path, False, "/elsewhere", {"style": "link"})

    assert result["pagination"]["complete"] is False
    assert "another endpoint" in result["pagination"]["stopped"]
    assert len(server.hits) == 1


def test_next_link_parsing() -> None:
    assert next_link('<a?p=1>; rel="prev", <a?p=3>; rel="next"') == "a?p=3"
    assert next_link("<a?p=3>; rel=next") == "a?p=3"
    assert next_link('<a?p=3>; title="x"; rel="last next"') == "a?p=3"
    assert next_link('<a?p=1>; rel="prev"') is None
    assert next_link(None) is None


# --- cursor style ---


@BOTH_PATHS
@pytest.mark.asyncio
async def test_cursor_style_sends_each_token_until_there_is_none(
    server: ThreadingHTTPServer, tmp_path: Path, use_client: bool
) -> None:
    result = await _all(server, tmp_path, use_client, "/cursor", CURSOR, {"limit": 10})

    assert result["outcome"] == "success"
    assert result["transport"] == ("generated_client" if use_client else "http")
    assert [i["id"] for i in result["data"]["items"]] == IDS
    assert result["pagination"] == {
        "pages": 5, "items": 45, "complete": True, "stopped": "no next cursor",
    }
    assert "cursor=" not in server.hits[0]
    assert [h.split("cursor=")[1].split("&")[0] for h in server.hits[1:]] == [
        "c10", "c20", "c30", "c40",
    ]
    assert all("limit=10" in hit for hit in server.hits)  # caller arguments are kept


@BOTH_PATHS
@pytest.mark.asyncio
async def test_nested_cursor_stops_when_has_next_page_is_false(
    server: ThreadingHTTPServer, tmp_path: Path, use_client: bool
) -> None:
    """The last page still carries an endCursor; following it would loop or duplicate."""
    hint = {"style": "cursor", "param": "after", "field": "pageInfo.endCursor", "confirmed": True}
    result = await _all(server, tmp_path, use_client, "/graph", hint)

    assert [i["id"] for i in result["data"]["items"]] == IDS
    assert result["pagination"] == {
        "pages": 5, "items": 45, "complete": True,
        "stopped": "the response says there is no next page",
    }
    assert len(server.hits) == 5


@BOTH_PATHS
@pytest.mark.asyncio
async def test_next_url_on_the_same_origin_is_followed(
    server: ThreadingHTTPServer, tmp_path: Path, use_client: bool
) -> None:
    hint = {"style": "cursor", "field": "next", "confirmed": False}
    result = await _all(server, tmp_path, use_client, "/nexturl", hint)

    assert [i["id"] for i in result["data"]["items"]] == IDS
    assert result["pagination"]["complete"] is True
    assert server.hits[1] == "GET /nexturl?cursor=c10&limit=10"


@BOTH_PATHS
@pytest.mark.asyncio
async def test_next_url_on_another_origin_is_never_requested(
    server: ThreadingHTTPServer, tmp_path: Path, use_client: bool
) -> None:
    """`localhost` is this same server: a second hit would mean credentials left the site."""
    hint = {"style": "cursor", "param": "cursor", "field": "next", "confirmed": True}
    result = await _all(server, tmp_path, use_client, "/offsite", hint)

    assert result["outcome"] == "success"
    assert len(result["data"]["items"]) == 10
    assert result["pagination"]["complete"] is False
    assert "another origin" in result["pagination"]["stopped"]
    assert len(server.hits) == 1


@BOTH_PATHS
@pytest.mark.asyncio
async def test_repeating_cursor_stops_the_walk(
    server: ThreadingHTTPServer, tmp_path: Path, use_client: bool
) -> None:
    result = await _all(server, tmp_path, use_client, "/loop", CURSOR)

    ids = [i["id"] for i in result["data"]["items"]]
    assert ids == IDS[:20] and len(set(ids)) == len(ids)
    assert result["pagination"]["complete"] is False
    assert "already used" in result["pagination"]["stopped"]
    assert len(server.hits) == 2  # not walked to the page bound


@BOTH_PATHS
@pytest.mark.asyncio
async def test_unconfirmed_hint_that_is_wrong_fails_at_page_two_without_duplicates(
    server: ThreadingHTTPServer, tmp_path: Path, use_client: bool
) -> None:
    hint = {**CURSOR, "confirmed": False}
    ignored = await _all(server, tmp_path, use_client, "/ignores", hint)
    hits = len(server.hits)
    # The names matched at discovery, but this response has no such field.
    absent = await _all(server, tmp_path, use_client, "/grid", {**hint, "field": "meta.cursor"})

    assert [i["id"] for i in ignored["data"]["items"]] == IDS[:10]
    assert ignored["pagination"]["complete"] is False
    assert "repeats page 1" in ignored["pagination"]["stopped"]
    assert "not confirmed at discovery" in ignored["pagination"]["stopped"]
    assert hits == 2
    assert absent["pagination"]["complete"] is False
    assert "has no 'meta.cursor' field" in absent["pagination"]["stopped"]
    assert len(server.hits) == hits + 1


@pytest.mark.asyncio
async def test_cursor_walk_respects_the_page_bound(
    server: ThreadingHTTPServer, tmp_path: Path
) -> None:
    get_config().pagination.max_pages = 2
    cut = await _all(server, tmp_path, False, "/cursor", CURSOR)

    assert cut["pagination"] == {
        "pages": 2, "items": 20, "complete": False, "stopped": "max_pages (2) reached",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "hint"),
    [("/cycle", CURSOR), ("/pagecycle", {"style": "page", "param": "page"})],
)
async def test_an_earlier_page_coming_back_is_not_appended_twice(
    server: ThreadingHTTPServer, tmp_path: Path, path: str, hint: dict
) -> None:
    """A, B, A with fresh cursors: comparing with the previous page alone misses it."""
    result = await _all(server, tmp_path, False, path, hint)

    ids = [i["id"] for i in result["data"]["items"]]
    assert len(ids) == 20 and len(set(ids)) == 20
    assert result["pagination"]["complete"] is False
    assert "page 3 repeats page 1: the server is cycling" in result["pagination"]["stopped"]
    assert len(server.hits) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "hint", [{"style": "cursor", "field": "next", "confirmed": True}, {"style": "link"}],
    ids=["cursor", "link"],
)
async def test_next_url_cannot_change_a_path_argument(
    server: ThreadingHTTPServer, tmp_path: Path, hint: dict
) -> None:
    endpoint = EndpointInfo(
        method="GET",
        path_pattern="/users/{id}/items",
        parameters=[ParameterInfo(name="id", location="path", required=True)],
        response_content_type="application/json",
        pagination=hint,
    )
    site = _site(server, endpoint, tmp_path, False)
    result = await DirectAPIExecutor().execute_all_pages(site, endpoint, {"id": "1"})

    assert result["outcome"] == "success" and len(result["data"]["items"]) == 10
    assert result["pagination"]["complete"] is False
    assert "sets id, the name of a path argument" in result["pagination"]["stopped"]
    assert [h.split("?")[0] for h in server.hits] == ["GET /users/1/items"]  # never /users/2


# --- a truncated list never looks complete ---


@BOTH_PATHS
@pytest.mark.asyncio
async def test_server_that_ignores_the_page_parameter_is_detected(
    server: ThreadingHTTPServer, tmp_path: Path, use_client: bool
) -> None:
    result = await _all(server, tmp_path, use_client, "/stuck", PAGE)

    assert len(result["data"]["items"]) == 10  # no duplicates
    assert result["pagination"]["complete"] is False
    assert "repeats page 1" in result["pagination"]["stopped"]
    assert len(server.hits) == 2  # not walked to the page bound


@BOTH_PATHS
@pytest.mark.asyncio
async def test_failed_page_stops_the_walk_and_is_reported(
    server: ThreadingHTTPServer, tmp_path: Path, use_client: bool
) -> None:
    result = await _all(server, tmp_path, use_client, "/expires", PAGE)

    assert result["outcome"] == "auth_required"
    assert [i["id"] for i in result["data"]["items"]] == IDS[:10]
    assert result["pagination"]["pages"] == 1 and result["pagination"]["items"] == 10
    assert result["pagination"]["complete"] is False
    assert result["pagination"]["stopped"].startswith("page 2: auth_required")
    assert len(server.hits) == 2


@BOTH_PATHS
@pytest.mark.asyncio
async def test_bounds_stop_the_walk_and_say_so(
    server: ThreadingHTTPServer, tmp_path: Path, use_client: bool
) -> None:
    get_config().pagination.max_pages = 2
    result = await _all(server, tmp_path, use_client, "/grid", PAGE)
    assert result["outcome"] == "success"
    assert result["pagination"] == {
        "pages": 2, "items": 20, "complete": False, "stopped": "max_pages (2) reached",
    }
    assert len(server.hits) == 2

    get_config().pagination.max_pages = 20
    get_config().pagination.max_items = 25
    result = await _all(server, tmp_path, use_client, "/grid", PAGE)
    assert [i["id"] for i in result["data"]["items"]] == IDS[:25]
    assert result["pagination"]["complete"] is False
    assert result["pagination"]["stopped"] == "max_items (25) reached"


@pytest.mark.asyncio
async def test_ambiguous_list_fails_before_a_second_request(
    server: ThreadingHTTPServer, tmp_path: Path
) -> None:
    result = await _all(server, tmp_path, False, "/ambiguous", PAGE)

    assert result["outcome"] == "failed"
    assert "items, related" in result["error"]
    assert result["pagination"]["complete"] is False
    assert len(server.hits) == 1


@BOTH_PATHS
@pytest.mark.asyncio
async def test_rejected_before_dispatch(
    server: ThreadingHTTPServer, tmp_path: Path, use_client: bool
) -> None:
    post = await _all(server, tmp_path, use_client, "/grid", PAGE, method="POST")
    no_hint = await _all(server, tmp_path, use_client, "/grid", None)
    bad_page = await _all(server, tmp_path, use_client, "/grid", PAGE, {"paging[current]": "x"})

    for result in (post, no_hint, bad_page):
        assert result["outcome"] == "failed" and result["dispatched"] is False
    assert "POST" in post["error"]
    assert "No pagination was detected" in no_hint["error"]
    assert server.hits == []


@pytest.mark.asyncio
async def test_every_page_is_recorded_in_the_har(
    server: ThreadingHTTPServer, tmp_path: Path
) -> None:
    endpoint = _endpoint("/grid", PAGE)
    site = _site(server, endpoint, tmp_path, False)
    recorder = HarRecorder(tmp_path / "pages.har")

    await DirectAPIExecutor(har=recorder).execute_all_pages(site, endpoint, {})

    assert recorder.recorded == 5


# --- router and CLI ---


@pytest.mark.asyncio
async def test_router_counts_the_walk_as_one_run(
    server: ThreadingHTTPServer, tmp_path: Path
) -> None:
    registry = SiteRegistry(tmp_path / "t.db")
    registry.add_site(_site(server, _endpoint("/grid", PAGE), tmp_path, False))
    registry.add_site(
        _site(server, _endpoint("/grid", PAGE, "POST"), tmp_path, False).model_copy(
            update={"domain": "post.test"}
        )
    )
    router = Router(registry)

    result = await router.execute("local.test", "list", {}, all_pages=True)
    rejected = await router.execute("post.test", "list", {}, all_pages=True)
    unknown = await router.execute("nowhere.test", "list", {}, all_pages=True)

    assert result["pagination"]["pages"] == 5  # the hint survived the registry
    action = registry.get_site("local.test").actions[0]
    assert (action.success_count, action.failure_count) == (1, 0)
    assert rejected["dispatched"] is False and unknown["dispatched"] is False
    post = registry.get_site("post.test").actions[0]
    assert (post.success_count, post.failure_count) == (0, 0)  # a caller error is not evidence
    assert len(server.hits) == 5
    registry.close()


@pytest.mark.asyncio
async def test_router_never_moves_a_failed_walk_to_another_tier(
    server: ThreadingHTTPServer, tmp_path: Path
) -> None:
    class _Browser:
        calls = 0

        async def execute_action(self, *args: object) -> dict:
            type(self).calls += 1
            return {"outcome": "success", "data": "one browser page"}

    registry = SiteRegistry(tmp_path / "t.db")
    registry.add_site(_site(server, _endpoint("/expires", PAGE), tmp_path, False))
    router = Router(registry)
    router._browser = _Browser()  # type: ignore[assignment]

    result = await router.execute("local.test", "list", {}, all_pages=True)

    assert result["outcome"] == "auth_required"
    assert len(result["data"]["items"]) == 10 and result["pagination"]["complete"] is False
    assert _Browser.calls == 0
    action = registry.get_site("local.test").actions[0]
    assert (action.success_count, action.failure_count) == (0, 1)
    registry.close()


def test_cli_all_pages(server: ThreadingHTTPServer, tmp_path: Path) -> None:
    SiteRegistry(get_config().db_path).add_site(
        _site(server, _endpoint("/grid", PAGE), tmp_path, False)
    )
    args = ["run", "local.test", "list", "--all-pages", "--json"]

    full = CliRunner().invoke(cli.app, args)
    get_config().pagination.max_pages = 1
    cut = CliRunner().invoke(cli.app, args)
    in_session = CliRunner().invoke(cli.app, [*args, "--session", "s"])

    assert full.exit_code == 0, full.output
    assert len(json.loads(full.stdout)["data"]["items"]) == 45
    assert "incomplete" not in full.stderr
    assert json.loads(cut.stdout)["pagination"]["complete"] is False
    assert "incomplete (max_pages (1) reached)" in cut.stderr
    assert in_session.exit_code == 2
    assert len(server.hits) == 6


# --- detection at discovery ---


def _exchange(
    url: str, method: str = "GET", link: str | None = None, body: object = None
) -> CapturedExchange:
    headers = [CapturedHeader(name="Link", value=link)] if link else []
    return CapturedExchange(
        request=CapturedRequest(method=method, url=url),
        response=CapturedResponse(
            status=200,
            headers=headers,
            body=json.dumps(body or {"items": []}),
            content_type="application/json",
        ),
    )


_A = "http://shop.test/api/a"


@pytest.mark.parametrize(
    ("exchanges", "expected"),
    [
        (  # the pairing is in the capture, whatever the parameter is called
            [
                _exchange(f"{_A}?limit=5", body={"items": [], "next_cursor": "abc"}),
                _exchange(f"{_A}?limit=5&since=abc", body={"items": [], "next_cursor": None}),
            ],
            {"style": "cursor", "param": "since", "field": "next_cursor", "confirmed": True},
        ),
        (
            [
                _exchange(_A, body={"pageInfo": {"endCursor": "Y3Vy", "hasNextPage": True}}),
                _exchange(f"{_A}?after=Y3Vy", body={"pageInfo": {"hasNextPage": False}}),
            ],
            {"style": "cursor", "param": "after", "field": "pageInfo.endCursor", "confirmed": True},
        ),
        (
            [
                _exchange(_A, body={"items": [], "next": f"{_A}?cursor=zz&limit=5"}),
                _exchange(f"{_A}?limit=5&cursor=zz"),
            ],
            {"style": "cursor", "field": "next", "confirmed": True},
        ),
        (  # the token was used BEFORE the response that carries it: no pairing shown
            [
                _exchange(f"{_A}?since=abc"),
                _exchange(_A, body={"items": [], "next_cursor": "abc"}),
            ],
            None,
        ),
        (  # one exchange, both names known: recorded, marked unconfirmed
            [_exchange(f"{_A}?cursor=", body={"items": [], "nextPageToken": "t1"})],
            {"style": "cursor", "param": "cursor", "field": "nextPageToken", "confirmed": False},
        ),
        (
            [_exchange(_A, body={"items": [], "paging": {"next": f"{_A}?after=q"}})],
            {"style": "cursor", "field": "paging.next", "confirmed": False},
        ),
        (  # a page size equal to the token did not carry it: `after` did
            [
                _exchange(f"{_A}?limit=20", body={"items": [], "next_cursor": 20}),
                _exchange(f"{_A}?limit=20&after=20"),
            ],
            {"style": "cursor", "param": "after", "field": "next_cursor", "confirmed": True},
        ),
        (  # two new parameters hold the token: the known cursor name wins
            [
                _exchange(_A, body={"items": [], "next_cursor": "abc"}),
                _exchange(f"{_A}?ref=abc&page_token=abc"),
            ],
            {"style": "cursor", "param": "page_token", "field": "next_cursor", "confirmed": True},
        ),
        (  # only an unchanged parameter matches: no pairing shown
            [
                _exchange(f"{_A}?limit=20", body={"items": [], "next_cursor": 20}),
                _exchange(f"{_A}?limit=20"),
            ],
            None,
        ),
        # a name on one side only is not evidence
        ([_exchange(_A, body={"items": [], "next_cursor": "abc"})], None),
        ([_exchange(f"{_A}?cursor=abc")], None),
        ([_exchange(f"{_A}?cursor=abc", body={"items": [], "cursor": {"x": 1}})], None),
        (
            [_exchange(f"{_A}?cursor=a", method="POST", body={"items": [], "next_cursor": "b"})],
            None,
        ),
    ],
)
def test_analyzer_records_a_cursor_hint_only_on_evidence(
    exchanges: list[CapturedExchange], expected: dict | None
) -> None:
    (endpoint,) = TrafficAnalyzer(exchanges).extract_endpoints()
    assert endpoint.pagination == expected


@pytest.mark.parametrize(
    ("exchange", "expected"),
    [
        (
            _exchange(
                "http://shop.test/admin/mui/index/render/?namespace=sales_order_grid"
                "&paging%5BpageSize%5D=20&paging%5Bcurrent%5D=1"
            ),
            PAGE,
        ),
        (_exchange("http://shop.test/api/a?page=2"), {"style": "page", "param": "page"}),
        (
            _exchange("http://shop.test/api/a?offset=0&limit=25"),
            {"style": "offset", "param": "offset", "size_param": "limit"},
        ),
        (_exchange("http://shop.test/api/a", link='<a?c=9>; rel="next"'), {"style": "link"}),
        (_exchange("http://shop.test/api/a", link='<a?c=1>; rel="prev"'), None),
        (_exchange("http://shop.test/api/a?page=about"), None),  # not a number
        (_exchange("http://shop.test/api/a?start=2024-01-01&limit=5"), None),
        (_exchange("http://shop.test/api/a?start=40"), None),  # no page size seen
        (_exchange("http://shop.test/api/a?page=2", method="POST"), None),
    ],
)
def test_analyzer_records_a_pagination_hint(
    exchange: CapturedExchange, expected: dict | None
) -> None:
    (endpoint,) = TrafficAnalyzer([exchange]).extract_endpoints()
    assert endpoint.pagination == expected


def test_rediscovery_keeps_an_existing_hint_and_adopts_a_first_one() -> None:
    hinted = _endpoint("/a", PAGE)
    other = hinted.model_copy(update={"pagination": {"style": "link"}})
    bare = hinted.model_copy(update={"pagination": None})

    assert _merge_endpoints([hinted], [other])[0].pagination == PAGE
    assert _merge_endpoints([hinted], [bare])[0].pagination == PAGE
    assert _merge_endpoints([bare], [hinted])[0].pagination == PAGE
