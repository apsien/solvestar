"""The contract every OrderActions adapter must meet (DESIGN.md §9), as tests to inherit.

A test module subclasses OrderActionsContract and provides three fixtures:
- `actions`: the adapter, implementing OrderActions and OrderService (to read results back).
- `orders`: `orders.take(kind)` returns an order id no other test has used, of kind
  "processing", "shipped" (on its way, nothing delivered), or "delivered" (every item
  delivered, nothing refunded or returned).
- `lossy_actions`: an adapter for the same system whose first change reaches the system
  but loses its response, as a network failure after the system acted would.
"""

import asyncio
import uuid
from decimal import Decimal
from typing import Any, Protocol

import pytest

from solvestar_domain.errors import ActionRejected, UpstreamError
from solvestar_domain.models import Address, Money, OrderStatus, ReturnStatus
from solvestar_domain.ports import OrderActions, OrderService

NEW_ADDRESS = Address(
    line1="42 Contract Way", city="Bend", region="OR", postal_code="97701", country="US"
)


class Actions(OrderActions, OrderService, Protocol):
    pass


class Orders(Protocol):
    def take(self, kind: str) -> str: ...


def key() -> str:
    return f"contract-{uuid.uuid4()}"


def usd(amount: str) -> Money:
    return Money(amount=Decimal(amount))


@pytest.mark.anyio
class OrderActionsContract:
    # Cancel

    async def test_cancel_a_processing_order_refunds_it_in_full(
        self, actions: Actions, orders: Orders
    ) -> None:
        order_id = orders.take("processing")

        order = await actions.cancel_order(order_id, "changed my mind", key())

        assert order.status is OrderStatus.CANCELLED
        assert order.cancelled_at is not None
        assert sum(r.amount.amount for r in order.refunds) == order.total.amount
        assert await actions.get_order(order_id) == order

    async def test_a_shipped_order_cant_be_cancelled(
        self, actions: Actions, orders: Orders
    ) -> None:
        order_id = orders.take("shipped")
        before = await actions.get_order(order_id)

        with pytest.raises(ActionRejected) as rejected:
            await actions.cancel_order(order_id, "too late", key())

        assert rejected.value.code
        assert await actions.get_order(order_id) == before

    # Shipping address

    async def test_change_the_address_of_a_processing_order(
        self, actions: Actions, orders: Orders
    ) -> None:
        order_id = orders.take("processing")

        order = await actions.update_shipping_address(order_id, NEW_ADDRESS, key())

        assert order.shipping_address == NEW_ADDRESS
        assert order.status is OrderStatus.PROCESSING
        assert await actions.get_order(order_id) == order

    async def test_a_shipped_orders_address_cant_be_changed(
        self, actions: Actions, orders: Orders
    ) -> None:
        order_id = orders.take("shipped")
        before = await actions.get_order(order_id)

        with pytest.raises(ActionRejected):
            await actions.update_shipping_address(order_id, NEW_ADDRESS, key())

        assert await actions.get_order(order_id) == before

    # Returns

    async def test_return_delivered_items(self, actions: Actions, orders: Orders) -> None:
        order_id = orders.take("delivered")
        sku = await self._first_sku(actions, order_id)

        created = await actions.create_return(order_id, [sku], "defective", key())

        assert created.skus == [sku]
        assert created.reason == "defective"
        assert created.status is ReturnStatus.AWAITING_ITEM
        assert created.label_url
        order = await actions.get_order(order_id)
        assert order is not None and order.returns == [created]

    async def test_items_cant_be_returned_before_delivery_or_twice(
        self, actions: Actions, orders: Orders
    ) -> None:
        shipped = orders.take("shipped")
        with pytest.raises(ActionRejected):
            await actions.create_return(
                shipped, [await self._first_sku(actions, shipped)], "other", key()
            )

        delivered = orders.take("delivered")
        sku = await self._first_sku(actions, delivered)
        await actions.create_return(delivered, [sku], "changed_mind", key())
        with pytest.raises(ActionRejected):
            await actions.create_return(delivered, [sku], "changed_mind", key())
        with pytest.raises(ActionRejected):
            await actions.create_return(delivered, ["NOT-IN-ORDER"], "other", key())

    # Refunds

    async def test_refund_up_to_what_is_left(self, actions: Actions, orders: Orders) -> None:
        order_id = orders.take("delivered")
        order = await actions.get_order(order_id)
        assert order is not None
        first = usd("5.00")

        refund = await actions.issue_refund(order_id, first, "damaged in transit", key())

        assert (refund.amount, refund.reason) == (first, "damaged in transit")
        rest = Money(amount=order.total.amount - first.amount)
        with pytest.raises(ActionRejected):
            await actions.issue_refund(
                order_id, usd(str(rest.amount + Decimal("0.01"))), "x", key()
            )
        await actions.issue_refund(order_id, rest, "the rest", key())
        after = await actions.get_order(order_id)
        assert after is not None
        assert sum(r.amount.amount for r in after.refunds) == order.total.amount

    async def test_an_unknown_order_is_rejected(self, actions: Actions) -> None:
        with pytest.raises(ActionRejected):
            await actions.issue_refund("NO-SUCH-ORDER", usd("1.00"), "x", key())

    # Idempotency

    async def test_a_repeated_request_acts_once(self, actions: Actions, orders: Orders) -> None:
        order_id = orders.take("delivered")
        k = key()

        first = await actions.issue_refund(order_id, usd("3.00"), "damaged", k)
        second = await actions.issue_refund(order_id, usd("3.00"), "damaged", k)

        assert second == first
        order = await actions.get_order(order_id)
        assert order is not None and order.refunds == [first]

    async def test_a_key_cant_be_reused_for_another_request(
        self, actions: Actions, orders: Orders
    ) -> None:
        order_id = orders.take("delivered")
        k = key()
        await actions.issue_refund(order_id, usd("3.00"), "damaged", k)

        with pytest.raises(ActionRejected):
            await actions.issue_refund(order_id, usd("4.00"), "damaged", k)

        order = await actions.get_order(order_id)
        assert order is not None and len(order.refunds) == 1

    async def test_a_retry_after_a_lost_response_doesnt_act_again(
        self, actions: Actions, lossy_actions: Actions, orders: Orders
    ) -> None:
        order_id = orders.take("delivered")
        k = key()

        with pytest.raises(UpstreamError):
            await lossy_actions.issue_refund(order_id, usd("2.50"), "damaged", k)
        refund = await actions.issue_refund(order_id, usd("2.50"), "damaged", k)

        order = await actions.get_order(order_id)
        assert order is not None and order.refunds == [refund]

    async def test_simultaneous_requests_with_one_key_act_once(
        self, actions: Actions, orders: Orders
    ) -> None:
        order_id = orders.take("delivered")
        k = key()

        results = await asyncio.gather(
            *(actions.issue_refund(order_id, usd("1.25"), "damaged", k) for _ in range(5))
        )

        assert len({r.id for r in results}) == 1
        order = await actions.get_order(order_id)
        assert order is not None and len(order.refunds) == 1

    async def test_simultaneous_refunds_never_exceed_the_total(
        self, actions: Actions, orders: Orders
    ) -> None:
        order_id = orders.take("delivered")
        order = await actions.get_order(order_id)
        assert order is not None
        share = Money(amount=(order.total.amount / 2).quantize(Decimal("0.01")) + Decimal("0.01"))

        results: list[Any] = await asyncio.gather(
            *(actions.issue_refund(order_id, share, "damaged", key()) for _ in range(3)),
            return_exceptions=True,
        )

        assert sum(1 for r in results if isinstance(r, ActionRejected)) == 2
        after = await actions.get_order(order_id)
        assert after is not None and len(after.refunds) == 1

    @staticmethod
    async def _first_sku(actions: Actions, order_id: str) -> str:
        order = await actions.get_order(order_id)
        assert order is not None
        return order.lines[0].sku
