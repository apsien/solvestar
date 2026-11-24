"""Eastwind's order changes through its MCP server (item 4.8): the OrderActions contract,
and the checks against the reviewed copy of the server's tools."""

import copy
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from order_actions_contract import Actions, OrderActionsContract, Orders, key, usd
from sqlalchemy import Engine, create_engine

from eastwind_mock.generator import Dataset, generate
from eastwind_mock.main import create_app
from eastwind_mock.seed import load
from eastwind_mock.settings import Settings
from solvestar_adapters.eastwind import EastwindAdapter
from solvestar_adapters.eastwind_mcp import EastwindMcpActions
from solvestar_adapters.mcp import McpTools, ToolRefused, load_pins
from solvestar_domain.errors import ActionRejected, UpstreamError
from solvestar_domain.models import Money, Order

NOW = datetime(2026, 11, 16, 12, 0, tzinfo=UTC)
TOKEN = "outdoor-token"
PINS = load_pins(Path(__file__).parents[3] / "config" / "mcp" / "eastwind.json")


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="module")
def outdoor() -> Dataset:
    return generate("outdoor", seed=7, now=NOW, customers=60, orders=250)


@pytest.fixture(scope="module")
def engine(make_database: Callable[[str], str], outdoor: Dataset) -> Engine:
    engine = create_engine(make_database("eastwind_mcp_actions_test"))
    load(engine, [outdoor])
    return engine


@pytest.fixture
async def app(engine: Engine) -> AsyncIterator[FastAPI]:
    app = create_app(Settings(smtp_host="", mcp_tokens={"outdoor": TOKEN}), engine)
    async with app.router.lifespan_context(app):
        yield app


class Pool:
    """Unused orders of each kind, so tests that change orders don't meet."""

    def __init__(self, dataset: Dataset):
        refunded = {r["order_id"] for r in dataset.refunds}
        self._ids = {
            "processing": list(dataset.scenarios["processing"]),
            "shipped": [o["id"] for o in dataset.orders if o["status"] == "shipped"],
            "delivered": [
                o["id"]
                for o in dataset.orders
                if o["status"] == "delivered" and o["id"] not in refunded
            ],
        }

    def take(self, kind: str) -> str:
        return self._ids[kind].pop()


@pytest.fixture(scope="module")
def pool(outdoor: Dataset) -> Pool:
    return Pool(outdoor)


class LoseFirstCall(httpx2.AsyncBaseTransport):
    """Delivers the first tool call, then fails as if the connection dropped before the
    reply."""

    def __init__(self, inner: httpx2.AsyncBaseTransport):
        self._inner, self._lost = inner, False

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        response = await self._inner.handle_async_request(request)
        if b'"tools/call"' in request.content and not self._lost:
            self._lost = True
            raise httpx2.ReadError("connection dropped", request=request)
        return response


class McpActions:
    """The changes through MCP, read back through the store's REST API (Actions)."""

    def __init__(self, tools: McpTools, rest: EastwindAdapter):
        self._changes, self._rest = EastwindMcpActions(tools), rest
        self.cancel_order = self._changes.cancel_order
        self.update_shipping_address = self._changes.update_shipping_address
        self.create_return = self._changes.create_return
        self.issue_refund = self._changes.issue_refund

    async def get_order(self, order_id: str) -> Order | None:
        return await self._rest.get_order(order_id)

    async def list_orders(self, customer_id: str, limit: int = 10) -> list[Order]:
        return await self._rest.list_orders(customer_id, limit)


def _http(app: FastAPI, transport: httpx2.AsyncBaseTransport | None = None) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(
        transport=transport or httpx2.ASGITransport(app=app),
        base_url="http://eastwind.test",
        headers={"Authorization": f"Bearer {TOKEN}"},
    )


@pytest.fixture
async def tools(app: FastAPI) -> AsyncIterator[McpTools]:
    async with _http(app) as http:
        yield McpTools(http, "/mcp/", PINS, "outdoor")


@pytest.fixture
async def rest(app: FastAPI) -> AsyncIterator[EastwindAdapter]:
    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(transport=transport, base_url="http://eastwind.test") as c:
        yield EastwindAdapter(c, store="outdoor")


class TestEastwindMcpActions(OrderActionsContract):
    @pytest.fixture
    def actions(self, tools: McpTools, rest: EastwindAdapter) -> McpActions:
        return McpActions(tools, rest)

    @pytest.fixture
    async def lossy_actions(self, app: FastAPI, rest: EastwindAdapter) -> AsyncIterator[McpActions]:
        async with _http(app, LoseFirstCall(httpx2.ASGITransport(app=app))) as http:
            yield McpActions(McpTools(http, "/mcp/", PINS, "outdoor"), rest)

    @pytest.fixture
    def orders(self, pool: Pool) -> Pool:
        return pool

    async def test_refund_up_to_what_is_left(self, actions: Actions, orders: Orders) -> None:
        """As the contract's, with reasons the tool takes: it offers the model the policy's
        reasons, not free text."""
        order_id = orders.take("delivered")
        order = await actions.get_order(order_id)
        assert order is not None
        first = usd("5.00")

        refund = await actions.issue_refund(order_id, first, "damaged", key())

        assert (refund.amount, refund.reason) == (first, "damaged")
        rest = Money(amount=order.total.amount - first.amount)
        with pytest.raises(ActionRejected) as rejected:
            await actions.issue_refund(
                order_id, usd(str(rest.amount + Decimal("0.01"))), "other", key()
            )
        assert rejected.value.code == "amount_exceeds_refundable"
        await actions.issue_refund(order_id, rest, "other", key())
        after = await actions.get_order(order_id)
        assert after is not None
        assert sum(r.amount.amount for r in after.refunds) == order.total.amount


def _changed(pins: dict[str, Any], name: str, field: str, value: Any) -> dict[str, Any]:
    changed = copy.deepcopy(pins)
    changed[name][field] = value
    return changed


@pytest.mark.anyio
async def test_a_tool_that_differs_from_its_copy_is_never_called(
    app: FastAPI, pool: Pool, metrics: Callable[[str], list[tuple[dict[str, Any], float]]]
) -> None:
    order_id = pool.take("processing")
    pins = _changed(PINS, "cancel_order", "description", "Cancel an order.")
    async with _http(app) as http:
        tools = McpTools(http, "/mcp/", pins, "outdoor")

        with pytest.raises(UpstreamError, match="reviewed copy"):
            await EastwindMcpActions(tools).cancel_order(order_id, "changed mind", key())
        view = await tools.call("get_order", {"order_id": order_id})  # the others still work

    assert view["status"] == "processing"  # never cancelled
    assert metrics("mcp.pin_mismatches") == [({"store": "outdoor", "tool": "cancel_order"}, 1)]


@pytest.mark.anyio
async def test_arguments_are_checked_against_the_copy_before_a_call(tools: McpTools) -> None:
    with pytest.raises(ToolRefused, match="Not arguments of get_order"):
        await tools.call("get_order", {"order_id": "EO-1", "email": "a@example.com"})
    with pytest.raises(ToolRefused, match="don't match"):
        await tools.call("get_order", {"order_id": 101734})
    with pytest.raises(UpstreamError, match="isn't pinned"):
        await tools.call("delete_order", {"order_id": "EO-1"})


@pytest.mark.anyio
async def test_a_result_that_doesnt_match_the_copy_is_not_passed_on(
    app: FastAPI, pool: Pool
) -> None:
    output = copy.deepcopy(PINS["get_order"]["outputSchema"])
    output["required"].append("loyalty_tier")  # the server doesn't send it
    pins = _changed(PINS, "get_order", "outputSchema", output)
    async with _http(app) as http:
        tools = McpTools(http, "/mcp/", pins, "outdoor")
        tools._refused = set()  # as if the copy matched: only the result is checked
        tools._checked_at = float("inf")

        with pytest.raises(UpstreamError, match="unexpected result"):
            await tools.call("get_order", {"order_id": pool.take("shipped")})


@pytest.mark.anyio
async def test_a_refusal_keeps_the_stores_code(tools: McpTools) -> None:
    with pytest.raises(ToolRefused) as refused:
        await tools.call("get_order", {"order_id": "EO-999999"})

    assert refused.value.code == "order_not_found"


@pytest.mark.anyio
async def test_a_server_that_cant_be_reached_is_an_upstream_error() -> None:
    def refuse(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("refused", request=request)

    async with _http(FastAPI(), httpx2.MockTransport(refuse)) as http:
        tools = McpTools(http, "/mcp/", PINS, "outdoor")

        with pytest.raises(UpstreamError):
            await tools.call("get_order", {"order_id": "EO-1"})
