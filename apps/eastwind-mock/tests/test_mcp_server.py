"""Eastwind's MCP server (item 4.8): its tools, the store each token is for, the agent's
views, and refusals with the store's codes."""

import json
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from sqlalchemy import Engine, create_engine

from eastwind_mock.generator import Dataset, generate
from eastwind_mock.main import create_app
from eastwind_mock.seed import load
from eastwind_mock.settings import Settings
from solvestar_adapters.mcp import differences, load_pins

NOW = datetime(2026, 11, 16, 12, 0, tzinfo=UTC)
TOKENS = {"outdoor": "outdoor-token", "home": "home-token"}
PINS = Path(__file__).parents[3] / "config" / "mcp" / "eastwind.json"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="module")
def outdoor() -> Dataset:
    return generate("outdoor", seed=3, now=NOW, customers=40, orders=150)


@pytest.fixture(scope="module")
def engine(make_database: Callable[[str], str], outdoor: Dataset) -> Engine:
    engine = create_engine(make_database("eastwind_mcp_test"))
    load(engine, [outdoor])
    return engine


@pytest.fixture
async def app(engine: Engine) -> AsyncIterator[FastAPI]:
    app = create_app(Settings(smtp_host="", mcp_tokens=TOKENS), engine)
    async with app.router.lifespan_context(app):
        yield app


def _http(app: FastAPI, token: str | None) -> httpx2.AsyncClient:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    transport = httpx2.ASGITransport(app=app)
    return httpx2.AsyncClient(transport=transport, base_url="http://eastwind", headers=headers)


async def _call(app: FastAPI, name: str, arguments: dict[str, Any], token: str) -> Any:
    async with (
        _http(app, token) as http,
        Client(streamable_http_client("/mcp/", http_client=http)) as client,
    ):
        return await client.call_tool(name, arguments)


def _error(result: Any) -> dict[str, str]:
    assert result.is_error
    text = result.content[0].text
    error: dict[str, str] = json.loads(text[text.index("{") :])
    return error


@pytest.mark.anyio
async def test_the_tools_are_as_reviewed(app: FastAPI) -> None:
    """Changing a tool means reviewing the change: make mcp-pin."""
    async with (
        _http(app, TOKENS["home"]) as http,
        Client(streamable_http_client("/mcp/", http_client=http)) as client,
    ):
        listed = (await client.list_tools()).tools

    assert differences(load_pins(PINS), listed) == {}
    hints = {tool.name: tool.annotations.read_only_hint for tool in listed if tool.annotations}
    assert {name for name, read_only in hints.items() if read_only} == {
        "get_order",
        "get_shipment_tracking",
        "list_recent_orders",
    }


@pytest.mark.anyio
@pytest.mark.parametrize("token", [None, "not-a-store's-token"])
async def test_a_stores_token_is_needed(app: FastAPI, token: str | None) -> None:
    async with _http(app, token) as http:
        response = await http.post("/mcp/", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})

    assert response.status_code == 401


@pytest.mark.anyio
async def test_an_order_for_the_agent_has_no_contact_details(
    app: FastAPI, outdoor: Dataset
) -> None:
    order_id = outdoor.scenarios["partial_shipment"][0]

    result = await _call(app, "get_order", {"order_id": order_id}, TOKENS["outdoor"])

    view = result.structured_content
    assert view["order_id"] == order_id and view["status"] == "partially_shipped"
    assert view["items_not_yet_shipped"]
    text = json.dumps(view)
    order = next(o for o in outdoor.orders if o["id"] == order_id)
    customer = next(c for c in outdoor.customers if c["id"] == order["customer_id"])
    for detail in (customer["email"], customer["phone"], order["shipping_address"]["line1"]):
        assert detail not in text
    assert view["ships_to"].endswith(order["shipping_address"]["region"])


@pytest.mark.anyio
async def test_a_token_reads_only_its_own_stores_orders(app: FastAPI, outdoor: Dataset) -> None:
    order_id = outdoor.orders[0]["id"]

    result = await _call(app, "get_order", {"order_id": order_id}, TOKENS["home"])

    assert _error(result)["code"] == "order_not_found"


@pytest.mark.anyio
async def test_a_refusal_keeps_the_stores_code(app: FastAPI, outdoor: Dataset) -> None:
    shipped = next(o["id"] for o in outdoor.orders if o["status"] == "shipped")
    arguments = {"order_id": shipped, "reason": "late", "idempotency_key": "mcp-test-1"}

    result = await _call(app, "cancel_order", arguments, TOKENS["outdoor"])

    assert _error(result)["code"] == "order_not_cancellable"


@pytest.mark.anyio
async def test_the_stores_faults_reach_the_tools(engine: Engine, outdoor: Dataset) -> None:
    app = create_app(Settings(smtp_host="", mcp_tokens=TOKENS, fault_error_rate=1.0), engine)
    async with app.router.lifespan_context(app):
        result = await _call(
            app, "get_order", {"order_id": outdoor.orders[0]["id"]}, TOKENS["outdoor"]
        )

    assert _error(result)["code"] == "unavailable"
