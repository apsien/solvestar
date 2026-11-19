"""The Eastwind adapter's order changes against the mock Eastwind API: the OrderActions
contract, and how Eastwind's refusals map to ActionRejected."""

from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime

import httpx2
import pytest
from fastapi import FastAPI
from order_actions_contract import OrderActionsContract, key, usd
from sqlalchemy import Engine, create_engine

from eastwind_mock.generator import Dataset, generate
from eastwind_mock.main import create_app
from eastwind_mock.seed import load
from eastwind_mock.settings import Settings
from solvestar_adapters.eastwind import EastwindAdapter
from solvestar_domain.errors import ActionRejected
from solvestar_domain.models import Money

NOW = datetime(2026, 11, 16, 12, 0, tzinfo=UTC)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="module")
def outdoor() -> Dataset:
    return generate("outdoor", seed=5, now=NOW, customers=60, orders=250)


@pytest.fixture(scope="module")
def engine(make_database: Callable[[str], str], outdoor: Dataset) -> Engine:
    engine = create_engine(make_database("eastwind_actions_test"))
    load(engine, [outdoor])
    return engine


@pytest.fixture(scope="module")
def app(engine: Engine) -> FastAPI:
    return create_app(Settings(smtp_host=""), engine)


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


class LoseFirstResponse(httpx2.AsyncBaseTransport):
    """Delivers the first POST, then fails as if the connection dropped before the reply."""

    def __init__(self, inner: httpx2.AsyncBaseTransport):
        self._inner, self._lost = inner, False

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        response = await self._inner.handle_async_request(request)
        if request.method == "POST" and not self._lost:
            self._lost = True
            raise httpx2.ReadError("connection dropped", request=request)
        return response


@pytest.fixture
async def adapter(app: FastAPI) -> AsyncIterator[EastwindAdapter]:
    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(transport=transport, base_url="http://eastwind.test") as c:
        yield EastwindAdapter(c, store="outdoor")


class TestEastwindOrderActions(OrderActionsContract):
    @pytest.fixture
    def actions(self, adapter: EastwindAdapter) -> EastwindAdapter:
        return adapter

    @pytest.fixture
    async def lossy_actions(self, app: FastAPI) -> AsyncIterator[EastwindAdapter]:
        transport = LoseFirstResponse(httpx2.ASGITransport(app=app))
        async with httpx2.AsyncClient(transport=transport, base_url="http://eastwind.test") as c:
            yield EastwindAdapter(c, store="outdoor")

    @pytest.fixture
    def orders(self, pool: Pool) -> Pool:
        return pool


@pytest.mark.anyio
async def test_eastwind_refusals_keep_their_codes(adapter: EastwindAdapter, pool: Pool) -> None:
    with pytest.raises(ActionRejected) as rejected:
        await adapter.cancel_order(pool.take("shipped"), "late", key())
    assert rejected.value.code == "order_not_cancellable"

    with pytest.raises(ActionRejected) as rejected:
        await adapter.issue_refund("EO-999999", usd("1.00"), "x", key())
    assert rejected.value.code == "order_not_found"

    order_id = pool.take("delivered")
    k = key()
    await adapter.issue_refund(order_id, usd("1.00"), "x", k)
    with pytest.raises(ActionRejected) as rejected:
        await adapter.issue_refund(order_id, usd("2.00"), "x", k)
    assert rejected.value.code == "idempotency_key_reused"


@pytest.mark.anyio
async def test_refunds_must_be_whole_cents_in_dollars(adapter: EastwindAdapter, pool: Pool) -> None:
    order_id = pool.take("delivered")
    with pytest.raises(ActionRejected) as rejected:
        await adapter.issue_refund(order_id, usd("1.005"), "x", key())
    assert rejected.value.code == "invalid_amount"
    with pytest.raises(ActionRejected) as rejected:
        await adapter.issue_refund(order_id, Money(amount=1, currency="EUR"), "x", key())
    assert rejected.value.code == "unsupported_currency"


@pytest.mark.anyio
async def test_an_invalid_request_is_rejected(adapter: EastwindAdapter, pool: Pool) -> None:
    order_id = pool.take("delivered")
    with pytest.raises(ActionRejected) as rejected:
        await adapter.create_return(order_id, [], "other", key())
    assert rejected.value.code == "invalid_request"
