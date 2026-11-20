"""Facts computed from the store's data."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from solvestar_domain.models import (
    Address,
    Money,
    Order,
    OrderLine,
    OrderStatus,
    Refund,
    Shipment,
    ShipmentStatus,
    TrackingEvent,
)
from solvestar_policy.facts import ACTION_FACTS, ProposedAction, compute_facts

NOW = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)  # a Wednesday
ADDRESS = Address(
    line1="1 Main St", city="Portland", region="OR", postal_code="97201", country="US"
)


def usd(amount: str) -> Money:
    return Money(amount=Decimal(amount))


def line(sku: str, final_sale: bool = False) -> OrderLine:
    return OrderLine(
        sku=sku, product_name=sku, quantity=1, unit_price=usd("50"), final_sale=final_sale
    )


def shipment(
    skus: list[str],
    *,
    delivered_days_ago: int | None = None,
    last_update_days_ago: int = 1,
    estimated_delivery: date | None = None,
) -> Shipment:
    delivered_at = NOW - timedelta(days=delivered_days_ago) if delivered_days_ago else None
    last = NOW - timedelta(days=last_update_days_ago)
    return Shipment(
        id=f"S-{skus[0]}",
        carrier="UPS",
        tracking_number="1Z",
        status=ShipmentStatus.DELIVERED if delivered_at else ShipmentStatus.IN_TRANSIT,
        skus=skus,
        shipped_at=NOW - timedelta(days=40),
        estimated_delivery=estimated_delivery,
        delivered_at=delivered_at,
        events=[
            TrackingEvent(
                occurred_at=delivered_at or last,
                status=ShipmentStatus.DELIVERED if delivered_at else ShipmentStatus.IN_TRANSIT,
                location=None,
                description="",
            )
        ],
    )


def refund(amount: str, days_ago: int) -> Refund:
    return Refund(
        id=f"R-{days_ago}", amount=usd(amount), reason="", created_at=NOW - timedelta(days=days_ago)
    )


def order(**changes: Any) -> Order:
    fields: dict[str, Any] = {
        "id": "EO-1",
        "customer_id": "C-1",
        "status": OrderStatus.DELIVERED,
        "placed_at": NOW - timedelta(days=45),
        "lines": [line("TENT"), line("LAMP", final_sale=True)],
        "subtotal": usd("100"),
        "shipping": usd("0"),
        "tax": usd("8"),
        "total": usd("108"),
        "shipping_address": ADDRESS,
        "shipments": [
            shipment(["TENT"], delivered_days_ago=10),
            shipment(["LAMP"], delivered_days_ago=35),
        ],
        "refunds": [],
    }
    return Order(**(fields | changes))


def facts(action: ProposedAction, o: Order | None = None, **kwargs: Any) -> dict[str, Any]:
    args: dict[str, Any] = {"customer_orders": [], "verification_level": "account", "now": NOW}
    return compute_facts(action, o or order(), **(args | kwargs))


def refund_of(amount: str = "20", **kwargs: Any) -> ProposedAction:
    return ProposedAction("issue_refund", "EO-1", amount=Decimal(amount), **kwargs)


def test_each_action_gets_exactly_its_facts() -> None:
    for name in ACTION_FACTS:
        action = refund_of() if name == "issue_refund" else ProposedAction(name, "EO-1")
        assert list(facts(action)) == list(ACTION_FACTS[name])


def test_order_facts() -> None:
    result = facts(ProposedAction("cancel_order", "EO-1"), verification_level="order")
    assert result == {"verification_level": "order", "order_status": "delivered"}


def test_delivery_facts_cover_only_the_requested_items() -> None:
    tent = facts(ProposedAction("create_return", "EO-1", skus=["TENT"], claimed_reason="other"))
    assert tent["delivered"] is True
    assert tent["days_since_delivery"] == 10
    assert tent["includes_final_sale"] is False
    assert tent["claimed_reason"] == "other"
    lamp = facts(ProposedAction("create_return", "EO-1", skus=["LAMP"]))
    assert (lamp["days_since_delivery"], lamp["includes_final_sale"]) == (35, True)
    assert lamp["claimed_reason"] is None


def test_all_items_by_default_and_the_earliest_delivery_counts() -> None:
    result = facts(ProposedAction("create_return", "EO-1"))
    assert (result["days_since_delivery"], result["includes_final_sale"]) == (35, True)


def test_an_undelivered_item_leaves_days_since_delivery_unknown() -> None:
    o = order(shipments=[shipment(["TENT"], delivered_days_ago=10), shipment(["LAMP"])])
    result = facts(ProposedAction("create_return", "EO-1"), o)
    assert (result["delivered"], result["days_since_delivery"]) == (False, None)
    unshipped = order(shipments=[], status=OrderStatus.PROCESSING)
    result = facts(ProposedAction("create_return", "EO-1"), unshipped)
    assert (result["delivered"], result["days_since_delivery"]) == (False, None)


def test_refund_amount_against_what_is_left_to_refund() -> None:
    o = order(refunds=[refund("60", days_ago=5)])
    assert facts(refund_of("48"), o)["amount_exceeds_refundable"] is False
    assert facts(refund_of("48.01"), o)["amount_exceeds_refundable"] is True
    assert facts(refund_of("48.01"))["amount"] == Decimal("48.01")


def test_the_order_refund_total_counts_earlier_refunds_on_the_order() -> None:
    o = order(refunds=[refund("45", days_ago=1)])
    other = order(id="EO-2", refunds=[refund("70", days_ago=1)])  # another order's
    assert facts(refund_of("45"), o, customer_orders=[other])["order_refund_total"] == 90
    assert facts(refund_of("45"))["order_refund_total"] == 45


def test_refunds_in_the_last_90_days_across_the_customers_orders() -> None:
    this = order(refunds=[refund("5", days_ago=5)])
    other = order(id="EO-2", refunds=[refund("5", days_ago=90), refund("5", days_ago=91)])
    stale_copy = order()  # the same order, listed before its refund
    result = facts(refund_of(), this, customer_orders=[stale_copy, other])
    assert result["customer_refunds_last_90d"] == 2


@pytest.mark.parametrize(
    ("days_without_update", "estimated", "lost"),
    [
        (6, None, False),
        (7, None, True),
        # Wednesday the 18th: business days after Wednesday the 11th are 12, 13, 14, 17, 18.
        (1, date(2026, 11, 11), True),
        (1, date(2026, 11, 12), False),  # 13, 14, 17, 18
        (1, date(2026, 11, 18), False),
    ],
)
def test_lost_shipments(days_without_update: int, estimated: date | None, lost: bool) -> None:
    o = order(
        status=OrderStatus.SHIPPED,
        shipments=[
            shipment(
                ["TENT", "LAMP"],
                last_update_days_ago=days_without_update,
                estimated_delivery=estimated,
            )
        ],
    )
    assert facts(refund_of(claimed_reason="lost"), o)["shipment_lost"] is lost


def test_a_delivered_shipment_is_not_lost() -> None:
    o = order(shipments=[shipment(["TENT", "LAMP"], delivered_days_ago=20)])
    assert facts(refund_of(), o)["shipment_lost"] is False


def test_only_shipments_with_the_requested_items_count_as_lost() -> None:
    o = order(
        status=OrderStatus.PARTIALLY_SHIPPED,
        shipments=[
            shipment(["TENT"], delivered_days_ago=3),
            shipment(["LAMP"], last_update_days_ago=9),
        ],
    )
    assert facts(refund_of(skus=["TENT"]), o)["shipment_lost"] is False
    assert facts(refund_of(skus=["LAMP"]), o)["shipment_lost"] is True


@pytest.mark.parametrize(
    ("action", "kwargs", "message"),
    [
        (ProposedAction("delete_account", "EO-1"), {}, "Unknown action"),
        (ProposedAction("cancel_order", "EO-9"), {}, "not EO-1"),
        (ProposedAction("cancel_order", "EO-1"), {"verification_level": "high"}, "level"),
        (ProposedAction("create_return", "EO-1", claimed_reason="bored"), {}, "reason"),
        (ProposedAction("create_return", "EO-1", skus=["SOFA"]), {}, "SOFA"),
        (ProposedAction("issue_refund", "EO-1"), {}, "positive amount"),
        (ProposedAction("issue_refund", "EO-1", amount=Decimal(0)), {}, "positive amount"),
    ],
)
def test_bad_requests_are_errors(
    action: ProposedAction, kwargs: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        facts(action, **kwargs)
