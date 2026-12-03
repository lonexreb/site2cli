"""Path parameters for HTML table actions (issue #71).

One action serves every page of the same shape. The pages come from a real
local HTTP server shaped like the Magento admin (``/key/value/`` path pairs).
"""

from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterator

import pytest
from typer.testing import CliRunner

from site2cli.cli import _get_registry, app
from site2cli.config import reset_config
from site2cli.discovery.trace import save_trace
from site2cli.models import (
    CapturedExchange,
    CapturedRequest,
    CapturedResponse,
    EndpointInfo,
    ParameterInfo,
    SiteAction,
    SiteEntry,
    Tier,
)
from site2cli.registry import site_key
from site2cli.tiers.direct_api import DirectAPIExecutor

ORDERS = {"230": ["Sprite Yoga Strap", "Zing Jump Rope"], "256": ["Quest Lumaflex Band"]}
ORDER_PAGE = "/admin/sales/order/view/order_id/{}/"
ACTION = "get_admin_sales_order_view"


def _table(products: list[str]) -> str:
    rows = "".join(f"<tr><td>{name}</td><td>1</td></tr>" for name in products)
    return f"<table><tr><th>Product</th><th>Qty</th></tr>{rows}</table>"


class _Admin(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        self.server.paths.append(self.path)  # type: ignore[attr-defined]
        parts = self.path.split("?")[0].strip("/").split("/")
        status, ctype, body = 404, "text/html", "<p>Not found</p>"
        if parts[:5] == ["admin", "sales", "order", "view", "order_id"] and len(parts) == 6:
            if parts[5] in ORDERS:
                status, body = 200, _table(ORDERS[parts[5]])
        elif parts == ["admin", "sales", "order"]:
            status, body = 200, _table(["every order"])
        elif parts[:2] == ["api", "orders"] and len(parts) == 3:
            status, ctype, body = 200, "application/json", json.dumps({"id": parts[2]})
        data = body.encode()
        self.send_response(status)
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
    srv.paths = []  # type: ignore[attr-defined]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def base_url(server: ThreadingHTTPServer) -> str:
    return f"http://127.0.0.1:{server.server_address[1]}"


def _discover(base_url: str, path: str) -> object:
    return CliRunner().invoke(app, ["discover", base_url + path, "--table", "auto"])


def _run(base_url: str, action: str, *args: str) -> tuple[int, dict]:
    result = CliRunner().invoke(app, ["run", site_key(base_url), action, "--json", *args])
    return result.exit_code, json.loads(result.output)


def _products(out: dict) -> list[str]:
    return [item["Product"] for item in out["data"]["items"]]


def test_two_order_pages_are_one_action_with_a_path_parameter(base_url: str) -> None:
    first = _discover(base_url, ORDER_PAGE.format(230))
    assert first.exit_code == 0, first.output
    assert f"{ACTION} order_id=230" in first.output  # the hint shows the argument
    assert _discover(base_url, ORDER_PAGE.format(256)).exit_code == 0

    site = _get_registry().get_site(site_key(base_url))
    assert site is not None
    (action,) = site.actions
    assert action.name == ACTION
    assert action.endpoint is not None
    assert action.endpoint.path_pattern == "/admin/sales/order/view/order_id/{order_id}/"
    (param,) = action.endpoint.parameters
    assert (param.name, param.location, param.required, param.example) == (
        "order_id",
        "path",
        True,
        "256",
    )


def test_run_with_another_order_id_fetches_that_order(
    server: ThreadingHTTPServer, base_url: str
) -> None:
    assert _discover(base_url, ORDER_PAGE.format(230)).exit_code == 0

    code, out = _run(base_url, ACTION, "order_id=256")  # never discovered
    assert code == 0 and _products(out) == ORDERS["256"]
    code, out = _run(base_url, ACTION, "order_id=230")
    assert code == 0 and _products(out) == ORDERS["230"]
    assert server.paths[-2:] == [ORDER_PAGE.format(256), ORDER_PAGE.format(230)]


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ([], "Missing required path argument: order_id"),
        (["order_id=230/../../256"], "Invalid value for path argument order_id"),
        (["order_id=.."], "Invalid value for path argument order_id"),
        (["order_id="], "Invalid value for path argument order_id"),
        (["order_id=a\\b"], "Invalid value for path argument order_id"),
    ],
)
def test_missing_or_path_changing_argument_is_rejected_before_dispatch(
    server: ThreadingHTTPServer, base_url: str, args: list[str], message: str
) -> None:
    assert _discover(base_url, ORDER_PAGE.format(230)).exit_code == 0
    sent = len(server.paths)

    code, out = _run(base_url, ACTION, *args)
    assert code == 1
    assert out["outcome"] == "failed" and message in out["error"]
    assert out["dispatched"] is False
    assert len(server.paths) == sent  # no request, least of all one with a literal {order_id}
    site = _get_registry().get_site(site_key(base_url))
    assert site is not None and site.actions[0].failure_count == 0  # a caller error


def test_path_argument_is_percent_encoded(server: ThreadingHTTPServer, base_url: str) -> None:
    assert _discover(base_url, ORDER_PAGE.format(230)).exit_code == 0
    sent = len(server.paths)
    _run(base_url, ACTION, "order_id=2 3?x=1#y")  # a 404 here; other tiers may follow
    assert server.paths[sent] == ORDER_PAGE.format("2%203%3Fx%3D1%23y")


def test_page_without_an_id_and_literal_actions_behave_as_before(base_url: str) -> None:
    assert _discover(base_url, "/admin/sales/order/").exit_code == 0
    # An action registered before #71: the order number is part of the stored path.
    legacy = SiteAction(
        name="get_admin_sales_order_view_order_id_230",
        tier=Tier.API,
        endpoint=EndpointInfo(
            method="GET",
            path_pattern=ORDER_PAGE.format(230),
            response_content_type="text/html",
            html_table={"select": "", "columns": ["Product", "Qty"]},
        ),
    )
    registry = _get_registry()
    site = registry.get_site(site_key(base_url))
    assert site is not None
    (plain,) = site.actions
    assert plain.name == "get_admin_sales_order" and plain.endpoint is not None
    assert plain.endpoint.path_pattern == "/admin/sales/order/"
    assert plain.endpoint.parameters == [] and plain.endpoint.description == ""
    registry.add_site(site.model_copy(update={"actions": [plain, legacy]}))

    code, out = _run(base_url, "get_admin_sales_order")
    assert code == 0 and _products(out) == ["every order"]
    code, out = _run(base_url, legacy.name)
    assert code == 0 and _products(out) == ORDERS["230"]


def test_parameterised_action_keeps_its_name_after_a_full_discover(
    base_url: str, tmp_path: Path
) -> None:
    assert _discover(base_url, ORDER_PAGE.format(230)).exit_code == 0
    trace = save_trace(
        [
            CapturedExchange(
                request=CapturedRequest(method="GET", url=base_url + "/api/orders/7"),
                response=CapturedResponse(
                    status=200, body='{"id": "7"}', content_type="application/json"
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
    assert site is not None
    assert {a.name for a in site.actions} == {ACTION, "get_api_orders_id"}
    code, out = _run(base_url, ACTION, "order_id=256")
    assert code == 0 and _products(out) == ORDERS["256"]


def test_json_endpoint_missing_its_path_argument_is_not_sent(
    server: ThreadingHTTPServer, base_url: str
) -> None:
    """The raw HTTP path used to request the literal ``/api/orders/{id}``."""
    site = SiteEntry(domain=site_key(base_url), base_url=base_url)
    endpoint = EndpointInfo(
        method="GET",
        path_pattern="/api/orders/{id}",
        parameters=[ParameterInfo(name="id", location="path", required=True)],
        response_content_type="application/json",
    )
    executor = DirectAPIExecutor()

    result = asyncio.run(executor.execute(site, endpoint, {}))
    assert result["invalid_arguments"] is True and "id" in result["error"]
    assert server.paths == []

    result = asyncio.run(executor.execute(site, endpoint, {"id": 7}))
    assert result["outcome"] == "success" and result["data"] == {"id": "7"}
