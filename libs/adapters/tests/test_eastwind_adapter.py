"""Eastwind adapter against the mock Eastwind API, called in-process over real HTTP semantics."""

import uuid
from collections.abc import AsyncIterator, Callable
from datetime import UTC, date, datetime
from decimal import Decimal

import httpx2
import pytest
from sqlalchemy import Engine, create_engine

from eastwind_mock.generator import Dataset, generate
from eastwind_mock.main import create_app
from eastwind_mock.seed import load
from eastwind_mock.settings import Settings
from solvestar_adapters.eastwind import EastwindAdapter
from solvestar_domain.errors import UpstreamError
from solvestar_domain.models import OrderStatus, ShipmentStatus

NOW = datetime(2026, 11, 16, 12, 0, tzinfo=UTC)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="module")
def outdoor() -> Dataset:
    return generate("outdoor", seed=3, now=NOW, customers=60, orders=250)


@pytest.fixture(scope="module")
def engine(make_database: Callable[[str], str], outdoor: Dataset) -> Engine:
    home = generate("home", seed=3, now=NOW, customers=60, orders=250)
    engine = create_engine(make_database("eastwind_adapter_test"))
    load(engine, [outdoor, home])
    return engine


def _client(transport: httpx2.AsyncBaseTransport) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(transport=transport, base_url="http://eastwind.test")


@pytest.fixture
async def adapter(engine: Engine) -> AsyncIterator[EastwindAdapter]:
    app = create_app(Settings(smtp_host=""), engine)  # email kept in memory
    async with _client(httpx2.ASGITransport(app=app)) as client:
        yield EastwindAdapter(client, store="outdoor")


@pytest.mark.anyio
async def test_get_order_maps_to_domain_model(adapter: EastwindAdapter, outdoor: Dataset) -> None:
    order_id = outdoor.scenarios["delayed_shipment"][0]
    row = next(o for o in outdoor.orders if o["id"] == order_id)

    order = await adapter.get_order(order_id)

    assert order is not None
    assert order.status is OrderStatus.SHIPPED
    assert order.total.amount == Decimal(row["total_cents"]) / 100
    assert order.placed_at == row["placed_at"]
    shipment = order.shipments[0]
    assert shipment.status is ShipmentStatus.IN_TRANSIT
    assert shipment.events[-1].description.startswith("Delayed")


@pytest.mark.anyio
async def test_missing_and_other_store_records_are_none(adapter: EastwindAdapter) -> None:
    assert await adapter.get_order("EO-999999") is None
    assert await adapter.get_order("EH-100001") is None
    assert await adapter.get_customer("EH-C100001") is None


@pytest.mark.anyio
async def test_customer_lookup_and_order_history(
    adapter: EastwindAdapter, outdoor: Dataset
) -> None:
    customer_id = outdoor.scenarios["frequent_refunder"][0]
    email = next(c["email"] for c in outdoor.customers if c["id"] == customer_id)

    customer = await adapter.find_customer_by_email(email)
    orders = await adapter.list_orders(customer_id, limit=5)

    assert customer is not None and customer.id == customer_id
    assert await adapter.find_customer_by_email("nobody@example.com") is None
    assert orders == sorted(orders, key=lambda o: o.placed_at, reverse=True)
    assert sum(len(o.refunds) for o in orders) >= 3


@pytest.mark.anyio
async def test_get_product(adapter: EastwindAdapter, outdoor: Dataset) -> None:
    row = outdoor.products[0]

    product = await adapter.get_product(row["sku"])

    assert product is not None
    assert product.price.amount == Decimal(row["price_cents"]) / 100


@pytest.mark.anyio
async def test_list_articles(adapter: EastwindAdapter) -> None:
    articles = await adapter.list_articles()

    by_id = {article.id: article for article in articles}
    assert len(articles) == 14
    policy = by_id["return-policy"]
    assert policy.title == "Return policy"
    assert policy.url == "https://help.eastwind-outdoor.example/articles/return-policy"
    assert policy.updated == date(2026, 10, 1)
    assert policy.body.startswith("# Return policy")


@pytest.mark.anyio
async def test_server_errors_raise_upstream_error(engine: Engine) -> None:
    app = create_app(Settings(fault_error_rate=1.0), engine)
    async with _client(httpx2.ASGITransport(app=app)) as client:
        with pytest.raises(UpstreamError):
            await EastwindAdapter(client, store="outdoor").get_order("EO-100001")


@pytest.mark.anyio
async def test_connection_failures_raise_upstream_error() -> None:
    def refuse(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("connection refused", request=request)

    async with _client(httpx2.MockTransport(refuse)) as client:
        with pytest.raises(UpstreamError):
            await EastwindAdapter(client, store="outdoor").get_order("EO-100001")


@pytest.mark.anyio
async def test_unexpected_payload_raises_upstream_error() -> None:
    def malformed(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"id": "EO-100001"})

    async with _client(httpx2.MockTransport(malformed)) as client:
        with pytest.raises(UpstreamError):
            await EastwindAdapter(client, store="outdoor").get_order("EO-100001")


@pytest.mark.anyio
async def test_a_tickets_status_and_comments_are_read_and_set(adapter: EastwindAdapter) -> None:
    ticket_id = await adapter.create_ticket("Late", "Summary", [], None, f"k-{uuid.uuid4()}")
    await adapter.add_comment(ticket_id, "Any news?", "customer")
    await adapter.add_comment(ticket_id, "On its way.", "agent")
    await adapter.set_status(ticket_id, "solved")

    ticket = await adapter.get_ticket(ticket_id)

    assert ticket is not None
    assert (ticket.id, ticket.status) == (ticket_id, "solved")
    assert [c.author for c in ticket.comments] == ["customer", "agent"]
    assert await adapter.get_ticket("999999") is None
    with pytest.raises(UpstreamError):
        await adapter.set_status("999999", "solved")


@pytest.mark.anyio
async def test_tickets_and_comments(adapter: EastwindAdapter, engine: Engine) -> None:
    first = await adapter.create_ticket("Lost order", "Summary", ["ai_escalated"], None, "conv-9")
    again = await adapter.create_ticket("Lost order", "Summary", ["ai_escalated"], None, "conv-9")
    await adapter.add_comment(first, "Any news?", "customer")

    assert first == again
    app = create_app(Settings(), engine)
    async with _client(httpx2.ASGITransport(app=app)) as client:
        ticket = (await client.get(f"/stores/outdoor/helpdesk/tickets/{first}")).json()
    assert [c["body"] for c in ticket["comments"]] == ["Any news?"]


@pytest.mark.anyio
async def test_verification_code_goes_to_the_address_on_file(
    engine: Engine, outdoor: Dataset
) -> None:
    customer = outdoor.customers[7]
    app = create_app(Settings(smtp_host=""), engine)
    async with _client(httpx2.ASGITransport(app=app)) as client:
        adapter = EastwindAdapter(client, store="outdoor")
        await adapter.send_verification_code(customer["id"], "654321", NOW)
        with pytest.raises(UpstreamError):
            await adapter.send_verification_code("EO-C999999", "654321", NOW)

    (message,) = app.state.mailer.sent
    assert message["To"] == customer["email"]
    assert "654321" in message.get_content()


@pytest.mark.anyio
async def test_a_message_goes_to_the_address_on_file(engine: Engine, outdoor: Dataset) -> None:
    customer = outdoor.customers[8]
    app = create_app(Settings(smtp_host=""), engine)
    async with _client(httpx2.ASGITransport(app=app)) as client:
        adapter = EastwindAdapter(client, store="outdoor")
        await adapter.send_message(customer["id"], "Your refund", "It was approved.")
        with pytest.raises(UpstreamError):
            await adapter.send_message("EO-C999999", "Your refund", "It was approved.")

    (message,) = app.state.mailer.sent
    assert (message["To"], message["Subject"]) == (customer["email"], "Your refund")
    assert "It was approved." in message.get_content()


@pytest.mark.anyio
async def test_helpdesk_failures_raise_upstream_error(engine: Engine) -> None:
    app = create_app(Settings(fault_error_rate=1.0), engine)
    async with _client(httpx2.ASGITransport(app=app)) as client:
        with pytest.raises(UpstreamError):
            await EastwindAdapter(client, store="outdoor").create_ticket("S", "B", [], None, "k")
