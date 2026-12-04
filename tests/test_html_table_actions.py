"""Server-rendered HTML tables as runnable actions (issue #50).

The pages are served by a real local HTTP server; markup is trimmed from the
Magento admin grids the issue was found on.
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

from site2cli.auth.manager import AuthManager
from site2cli.cli import _get_registry, app
from site2cli.config import reset_config
from site2cli.content.tables import parse_tables, select_table
from site2cli.discovery.trace import save_trace
from site2cli.models import (
    CapturedExchange,
    CapturedRequest,
    CapturedResponse,
    Tier,
    Transport,
)
from site2cli.registry import site_key

REVIEWS = [
    ("353", "Bad!", "Hannah Lim"),
    ("352", "Good but not perfect", "customer"),
    ("351", "Great fit", "Emma"),
]


def _grid(rows: list[tuple[str, str, str]]) -> str:
    """A Magento-style grid: checkbox column, filter row in <thead>, action links."""
    names = ("ID", "Title", "Nickname")
    head = "".join(f'<th class="data-grid-th"><span>{h}</span></th>' for h in names)
    body = "".join(
        f"""<tr title="/admin/review/product/edit/id/{rid}/">
        <td class="col-select"><label><input type="checkbox" value="{rid}"/></label></td>
        <td class=" col-id">
            {rid}                 </td>
        <td>{title}</td><td>{nick}<br/>&nbsp;&nbsp;Guest</td>
        <td><a href="/admin/review/product/edit/id/{rid}/" id="x{rid}">Edit</a></td></tr>"""
        for rid, title, nick in rows
    ) or '<tr class="no-data"><td colspan="5">We couldn&#039;t find any records.</td></tr>'
    return f"""<html><body><h1>Reviews</h1>
    <table class="admin__layout"><tr><td>Signed in as admin</td></tr></table>
    <table class="data-grid" id="reviewGrid_table">
      <thead>
        <tr><th class="data-grid-th">&nbsp;</th>{head}<th><span>Action</span></th></tr>
        <tr class="data-grid-filters">
          <td><select name="massaction"><option>Any</option></select></td>
          <td><input type="text" name="review_id"/><script>require(["jquery"]);</script></td>
          <td><input type="text" name="title"/></td><td></td><td></td></tr>
      </thead>
      <tbody>{body}</tbody>
    </table></body></html>"""


LOGIN = (
    '<html><body><form action="/admin/"><input name="login[username]"/>'
    '<input name="login[password]" type="password"/></form></body></html>'
)


ORDER_COLUMNS = ["Product", "Item Status", "Original Price", "Price", "Qty", "Subtotal"]
# A Magento order with one line item (#72): the totals table has more cells
# than the items table. The class holds Rich markup on purpose.
ORDER = (
    '<html><body><table class="edit-order-table" id="items"><thead><tr>'
    + "".join(f"<th>{c}</th>" for c in ORDER_COLUMNS)
    + "</tr></thead><tbody><tr><td>Hoodie</td><td>Shipped</td><td>$52.00</td><td>$52.00</td>"
    "<td>1</td><td>$52.00</td></tr></tbody></table>"
    '<table class="[bold]totals order-totals">'
    + "".join(
        f"<tr><td>{label}</td><td>$1.00</td></tr>"
        for label in ("Subtotal", "Shipping", "Tax", "Grand Total", "Paid", "Due")
    )
    + "</table></body></html>"
)
ORDER_PAGE = "/admin/sales/order/view/"


class _Admin(BaseHTTPRequestHandler):
    """Pages need the session cookie or the login header; otherwise a 200 login form."""

    accepts: list[str] = []

    def do_GET(self) -> None:  # noqa: N802
        type(self).accepts.append(self.headers.get("Accept", ""))
        url = urlparse(self.path)
        query = parse_qs(url.query)
        logged_in = "sid=ok" in self.headers.get("Cookie", "") or self.headers.get("X-Login")
        ctype = "text/html; charset=UTF-8"
        mode = self.server.mode  # type: ignore[attr-defined]
        if url.path == "/api/orders":
            body, ctype = json.dumps({"items": [{"id": 1}]}), "application/json"
        elif not logged_in:
            body = LOGIN
        elif url.path == ORDER_PAGE:
            body = ORDER
        elif mode == "no_table":
            body = "<html><body><p>Report is being generated.</p></body></html>"
        elif mode == "other_columns":
            body = "<table><tr><th>Foo</th><th>Bar</th></tr><tr><td>1</td><td>2</td></tr></table>"
        else:
            wanted = query.get("title", [""])[0]
            limit = int(query.get("limit", ["20"])[0])
            body = _grid([r for r in REVIEWS if wanted in r[1]][:limit])
        data = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture(autouse=True)
def _isolate_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    reset_config()
    yield
    reset_config()


@pytest.fixture
def server() -> Iterator[ThreadingHTTPServer]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Admin)
    srv.mode = "grid"  # type: ignore[attr-defined]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def base_url(server: ThreadingHTTPServer) -> str:
    return f"http://127.0.0.1:{server.server_address[1]}"


PAGE = "/admin/review/product/"
ACTION = "get_admin_review_product"
LOGIN_HEADER = ["-H", "X-Login: yes"]


def _discover(base_url: str, *extra: str) -> object:
    return CliRunner().invoke(app, ["discover", base_url + PAGE, "--table", "auto", *extra])


def _run(base_url: str, *args: str) -> tuple[int, dict]:
    result = CliRunner().invoke(app, ["run", site_key(base_url), ACTION, "--json", *args])
    return result.exit_code, json.loads(result.output)


# --- parser ---


def test_grid_headers_filter_row_links_and_nested_markup() -> None:
    table = select_table(parse_tables(_grid(REVIEWS)))
    assert table is not None and table.id == "reviewGrid_table"  # largest, not the layout table
    assert table.columns == ["column_1", "ID", "Title", "Nickname", "Action"]
    items, notes = table.rows()
    assert notes == []
    assert items[0] == {
        "column_1": "",
        "ID": "353",
        "Title": "Bad!",
        "Nickname": "Hannah Lim Guest",
        "Action": "Edit",
        "Action_href": "/admin/review/product/edit/id/353/",
    }
    assert [i["ID"] for i in items] == ["353", "352", "351"]  # the filter row is not data


def test_headerless_table_gets_numbered_columns() -> None:
    html = "<table><tr><td>a</td><td>b</td></tr><tr><td>c</td></tr></table>"
    table = select_table(parse_tables(html))
    assert table is not None
    assert table.rows()[0] == [{"column_1": "a", "column_2": "b"}, {"column_1": "c"}]


def test_colspan_keeps_later_cells_under_their_headers() -> None:
    html = (
        "<table><tr><th colspan=2>Name</th><th>Qty</th></tr>"
        "<tr><td>Ada</td><td>Lovelace</td><td>1</td></tr>"
        "<tr><td colspan='2'>Grace Hopper</td><td>2</td></tr>"
        "<tr><td colspan=3>Totals follow</td></tr></table>"
    )
    table = select_table(parse_tables(html))
    assert table is not None and table.columns == ["Name", "Name_2", "Qty"]
    items, notes = table.rows()
    assert items == [
        {"Name": "Ada", "Name_2": "Lovelace", "Qty": "1"},
        {"Name": "Grace Hopper", "Qty": "2"},
    ]
    assert notes == ["Totals follow"]


def test_rowspan_cell_is_repeated_and_later_cells_stay_under_their_headers() -> None:
    """A report groups rows under one period cell; found on Magento's best-seller report."""
    html = (
        "<table><thead><tr><th>Interval</th><th>Product</th><th>Qty</th></tr></thead><tbody>"
        "<tr><td rowspan='2'>2022</td><td>Band</td><td>5</td></tr>"
        "<tr><td>Watch</td><td>4</td></tr>"
        "<tr><td>2023</td><td>Strap</td><td>3</td></tr>"
        "</tbody></table>"
    )
    items, _notes = select_table(parse_tables(html)).rows()
    assert items == [
        {"Interval": "2022", "Product": "Band", "Qty": "5"},
        {"Interval": "2022", "Product": "Watch", "Qty": "4"},
        {"Interval": "2023", "Product": "Strap", "Qty": "3"},
    ]


def test_pick_table_by_index_id_or_class_and_keep_nested_text() -> None:
    html = (
        '<table class="info"><tr><th>Status</th><td>Open</td></tr></table>'
        '<table class="data items" id="lines"><tr><th>Product</th><th>Qty</th></tr>'
        "<tr><td>Short</td><td><table><tr><th>Ordered</th><td>1</td></tr></table></td></tr>"
        "<tr><td>Hoodie</td><td>2</td></tr></table>"
    )
    tables = parse_tables(html)
    assert [t.index for t in tables] == [1, 2, 3]
    assert select_table(tables, "1").rows()[0] == [{"column_1": "Status", "column_2": "Open"}]
    for pick in ("", "2", "lines", "#lines", ".items"):
        assert select_table(tables, pick) is tables[1], pick
    assert tables[1].rows()[0][0] == {"Product": "Short", "Qty": "Ordered 1"}
    assert select_table(tables, "9") is None and select_table(tables, "nope") is None


def test_auto_prefers_named_columns_over_a_larger_label_value_table() -> None:
    tables = parse_tables(ORDER)
    assert tables[1].size > tables[0].size  # "largest" would pick the totals
    table = select_table(tables)
    assert table is tables[0] and table.columns == ORDER_COLUMNS
    # An explicit choice is not second-guessed.
    for pick in ("2", "order-totals", ".order-totals"):
        assert select_table(tables, pick) is tables[1], pick
    # Header-less tables alone are still data, largest first.
    assert select_table(tables[1:]) is tables[1]


def test_auto_ranks_a_wide_named_table_above_a_two_column_one() -> None:
    html = (
        "<table><tr><th>Label</th><th>Amount</th></tr>"
        + "<tr><td>Tax</td><td>1</td></tr>" * 6
        + "</table><table><tr><th>Product</th><th>Price</th><th>Qty</th></tr>"
        "<tr><td>Hoodie</td><td>52</td><td>1</td></tr></table>"
    )
    tables = parse_tables(html)
    assert select_table(tables) is tables[1]
    assert select_table(tables[:1]) is tables[0]  # alone, it is still chosen


# --- discover + run ---


def test_discover_auto_lists_the_tables_it_did_not_pick(base_url: str) -> None:
    args = ["discover", base_url + ORDER_PAGE, *LOGIN_HEADER, "--table"]
    result = CliRunner().invoke(app, [*args, "auto"])
    assert result.exit_code == 0, result.output
    assert "(1 rows; columns: Product, Item Status" in result.output
    # 1-based index, classes with their markup intact, row count and columns.
    assert "2: [bold]totals order-totals, 6 rows; columns: column_1, column_2" in result.output
    assert "1: #items" not in result.output  # the chosen table is not an alternative

    site = _get_registry().get_site(site_key(base_url))
    assert site is not None and site.actions[0].endpoint is not None
    assert site.actions[0].endpoint.html_table == {"select": "", "columns": ORDER_COLUMNS}

    run = CliRunner().invoke(
        app, ["run", site_key(base_url), site.actions[0].name, "--json", *LOGIN_HEADER]
    )
    data = json.loads(run.output)["data"]
    assert data["items"][0]["Product"] == "Hoodie" and "candidates" not in data

    # An explicit choice is taken as given, with nothing to list.
    result = CliRunner().invoke(app, [*args, "order-totals"])
    assert result.exit_code == 0, result.output
    assert "(6 rows; columns: column_1, column_2)" in result.output
    assert "Not chosen" not in result.output


def test_discover_table_registers_action_and_run_returns_rows(base_url: str) -> None:
    result = _discover(base_url, *LOGIN_HEADER)
    assert result.exit_code == 0, result.output

    site = _get_registry().get_site(site_key(base_url))
    assert site is not None and site.domain == site_key(base_url)  # host:port key
    (action,) = site.actions
    assert (action.name, action.tier, action.transport) == (
        ACTION,
        Tier.API,
        Transport.HTTP_CANDIDATE,
    )
    assert action.endpoint is not None and action.endpoint.html_table == {
        "select": "",
        "columns": ["column_1", "ID", "Title", "Nickname", "Action"],
    }

    code, out = _run(base_url, *LOGIN_HEADER)
    assert code == 0
    assert out["outcome"] == "success" and out["transport"] == "http"
    assert [i["Title"] for i in out["data"]["items"]] == [r[1] for r in REVIEWS]
    assert out["data"]["table"] == {"index": 2, "id": "reviewGrid_table", "tables_on_page": 2}
    site = _get_registry().get_site(site_key(base_url))
    assert site is not None and site.actions[0].transport is Transport.HTTP_VERIFIED


def test_stored_cookies_and_query_arguments_reach_the_page(base_url: str) -> None:
    AuthManager().store_cookies(
        site_key(base_url),
        [{"name": "sid", "value": "ok", "domain": "127.0.0.1", "path": "/"}],
    )
    assert _discover(base_url).exit_code == 0  # no --header: the stored cookie logs in

    code, out = _run(base_url, "title=Great", "limit=5")
    assert code == 0
    assert [i["ID"] for i in out["data"]["items"]] == ["351"]

    code, out = _run(base_url, "title=zzz")  # a real empty result, with the site's message
    assert code == 0
    assert out["data"]["items"] == []
    assert out["data"]["notes"] == ["We couldn't find any records."]


def test_table_action_asks_for_html_like_a_page_navigation(base_url: str) -> None:
    """A page request says so: servers pick a representation by Accept, and
    trace tools recognise a navigation by it."""
    assert _discover(base_url, "-H", "X-Login: 1").exit_code == 0
    _Admin.accepts.clear()
    code, _out = _run(base_url, "-H", "X-Login: 1")
    assert code == 0
    assert _Admin.accepts and all(a.startswith("text/html") for a in _Admin.accepts)


def test_logged_out_page_is_auth_required_not_an_empty_table(base_url: str) -> None:
    result = _discover(base_url)  # logged out at discovery: nothing is registered
    assert result.exit_code == 1 and "auth_required" in result.output
    assert _get_registry().get_site(site_key(base_url)) is None

    assert _discover(base_url, *LOGIN_HEADER).exit_code == 0
    code, out = _run(base_url)  # logged out at run time
    assert code == 1
    assert out["outcome"] == "auth_required"
    assert out["data"] is None and "items" not in out


@pytest.mark.parametrize(
    ("mode", "message"),
    [("no_table", "Page has no table (0 table"), ("other_columns", "none of the columns")],
)
def test_page_without_the_discovered_table_is_unexpected_response(
    server: ThreadingHTTPServer, base_url: str, mode: str, message: str
) -> None:
    assert _discover(base_url, *LOGIN_HEADER).exit_code == 0
    server.mode = mode  # type: ignore[attr-defined]
    code, out = _run(base_url, *LOGIN_HEADER)
    assert code == 1
    assert out["outcome"] == "unexpected_response" and message in out["error"]


def test_table_action_survives_rediscovery_and_skips_generated_client(
    base_url: str, tmp_path: Path
) -> None:
    assert _discover(base_url, *LOGIN_HEADER).exit_code == 0
    assert _run(base_url, *LOGIN_HEADER)[0] == 0  # one success on record

    # A normal discover of another page: merges, and regenerates spec and client
    # from every known endpoint, the HTML one included.
    trace = save_trace(
        [
            CapturedExchange(
                request=CapturedRequest(method="GET", url=base_url + "/api/orders"),
                response=CapturedResponse(
                    status=200, body='{"items": [{"id": 1}]}', content_type="application/json"
                ),
            )
        ],
        tmp_path / "orders.json",
    )
    result = CliRunner().invoke(
        app, ["discover", base_url + "/admin/", "--replay", str(trace), "--no-enhance"]
    )
    assert result.exit_code == 0, result.output

    site = _get_registry().get_site(site_key(base_url))
    assert site is not None and site.client_module_path
    actions = {a.name: a for a in site.actions}
    assert set(actions) == {ACTION, "get_api_orders"}
    table = actions[ACTION]
    assert table.endpoint is not None and table.endpoint.html_table is not None
    assert (table.success_count, table.transport) == (1, Transport.HTTP_VERIFIED)
    # The generated client has a method for the page and would json()-decode it.
    assert f"def {ACTION}(" in Path(site.client_module_path).read_text()

    code, out = _run(base_url, *LOGIN_HEADER)
    assert code == 0
    assert out["transport"] == "http" and len(out["data"]["items"]) == 3

    # Re-registering the page keeps its counters and the JSON action.
    assert _discover(base_url, *LOGIN_HEADER).exit_code == 0
    site = _get_registry().get_site(site_key(base_url))
    assert site is not None
    again = {a.name: a for a in site.actions}
    assert set(again) == {ACTION, "get_api_orders"} and again[ACTION].success_count == 2


def test_table_and_page_actions_coexist_on_one_path(base_url: str) -> None:
    """#115: the table keeps its name, the page read of the same path is suffixed."""
    assert _discover(base_url, *LOGIN_HEADER).exit_code == 0
    page = CliRunner().invoke(app, ["discover", base_url + PAGE, "--page", *LOGIN_HEADER])
    assert page.exit_code == 0, page.output
    assert f"{ACTION}_page" in page.output and "_page suffix" in page.output

    code, out = _run(base_url, *LOGIN_HEADER)
    assert code == 0 and len(out["data"]["items"]) == 3
    read = CliRunner().invoke(
        app, ["run", site_key(base_url), f"{ACTION}_page", "--json", *LOGIN_HEADER]
    )
    assert read.exit_code == 0, read.output
    data = json.loads(read.output)["data"]
    assert "text" in data and "items" not in data

    assert _discover(base_url, *LOGIN_HEADER).exit_code == 0  # updates the table action
    site = _get_registry().get_site(site_key(base_url))
    assert site is not None
    assert sorted(a.name for a in site.actions) == [ACTION, f"{ACTION}_page"]
