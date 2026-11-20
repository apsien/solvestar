"""The facts a policy decides on, computed by code from the store's data (DESIGN.md §8).

Only two facts come from the model's request: the refund amount, and the reason the
customer gave (`claimed_reason`, a claim, not something the store's data confirms).
Everything else comes from the order, the customer's other orders, and the conversation.
"""

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Literal

from solvestar_domain.models import Order, OrderStatus, Shipment, ShipmentStatus

ACTIONS = ("cancel_order", "update_shipping_address", "create_return", "issue_refund")
LEVELS = ("none", "order", "account")  # verification levels, lowest first
CLAIMED_REASONS = ("damaged", "defective", "wrong_item", "lost", "changed_mind", "other")

Kind = Literal["level", "number", "bool", "enum"]
FACTS: dict[str, Kind] = {
    "verification_level": "level",
    "order_status": "enum",
    "delivered": "bool",
    "days_since_delivery": "number",
    "includes_final_sale": "bool",
    "claimed_reason": "enum",
    "amount": "number",
    "amount_exceeds_refundable": "bool",
    "order_refund_total": "number",
    "customer_refunds_last_90d": "number",
    "shipment_lost": "bool",
}
ENUMS = {
    "order_status": tuple(status.value for status in OrderStatus),
    "claimed_reason": CLAIMED_REASONS,
}
_ORDER = ("verification_level", "order_status")
_ITEMS = (*_ORDER, "delivered", "days_since_delivery", "includes_final_sale", "claimed_reason")
ACTION_FACTS: dict[str, tuple[str, ...]] = {
    "cancel_order": _ORDER,
    "update_shipping_address": _ORDER,
    "create_return": _ITEMS,
    "issue_refund": (
        *_ITEMS,
        "amount",
        "amount_exceeds_refundable",
        "order_refund_total",
        "customer_refunds_last_90d",
        "shipment_lost",
    ),
}

REFUNDS_WINDOW = timedelta(days=90)
# The help center's lost-package rule: no tracking update for 7 days, or 5 or more
# business days past the estimated delivery date.
LOST_AFTER_DAYS_WITHOUT_UPDATE = 7
LOST_AFTER_BUSINESS_DAYS_LATE = 5

Value = str | bool | int | Decimal | None  # None: not known for this order
Facts = dict[str, Value]


@dataclass(frozen=True)
class ProposedAction:
    name: str
    order_id: str
    skus: list[str] = field(default_factory=list)  # the items it covers; empty means all
    amount: Decimal | None = None  # issue_refund
    claimed_reason: str | None = None  # the customer's reason, as the model gives it


def compute_facts(
    action: ProposedAction,
    order: Order,
    customer_orders: list[Order],
    verification_level: str,
    now: datetime,
) -> Facts:
    """The facts for `action` on `order`. `customer_orders` are the customer's orders, for
    their refund history; the order itself may be among them."""
    if action.name not in ACTIONS:
        raise ValueError(f"Unknown action {action.name!r}")
    if action.order_id != order.id:
        raise ValueError(f"The action is for {action.order_id}, not {order.id}")
    if verification_level not in LEVELS:
        raise ValueError(f"Unknown verification level {verification_level!r}")
    if action.claimed_reason is not None and action.claimed_reason not in CLAIMED_REASONS:
        raise ValueError(f"Unknown reason {action.claimed_reason!r}")
    skus = action.skus or [line.sku for line in order.lines]
    unknown = set(skus) - {line.sku for line in order.lines}
    if unknown:
        raise ValueError(f"Not in order {order.id}: {sorted(unknown)}")
    shipments = [s for s in order.shipments if set(s.skus) & set(skus)]
    delivered_at = {sku: _delivered_at(order.shipments, sku) for sku in skus}
    delivered = all(delivered_at.values())
    facts: Facts = {
        "verification_level": verification_level,
        "order_status": order.status.value,
        "delivered": delivered,
        # The earliest delivery among the items: the first to leave its window.
        "days_since_delivery": (
            (now - min(d for d in delivered_at.values() if d)).days if delivered else None
        ),
        "includes_final_sale": any(line.final_sale for line in order.lines if line.sku in skus),
        "claimed_reason": action.claimed_reason,
    }
    if action.name == "issue_refund":
        if action.amount is None or action.amount <= 0:
            raise ValueError("issue_refund needs a positive amount")
        refunded = sum((refund.amount.amount for refund in order.refunds), Decimal(0))
        orders = {o.id: o for o in [*customer_orders, order]}
        facts |= {
            "amount": action.amount,
            "amount_exceeds_refundable": action.amount > order.total.amount - refunded,
            # This refund and the order's earlier ones: a review threshold on it can't be
            # got around by asking for several smaller refunds.
            "order_refund_total": refunded + action.amount,
            "customer_refunds_last_90d": sum(
                1
                for o in orders.values()
                for refund in o.refunds
                if now - refund.created_at <= REFUNDS_WINDOW
            ),
            "shipment_lost": any(_lost(shipment, now) for shipment in shipments),
        }
    return {name: facts[name] for name in ACTION_FACTS[action.name]}


def _delivered_at(shipments: list[Shipment], sku: str) -> datetime | None:
    for shipment in shipments:
        if sku in shipment.skus and shipment.delivered_at:
            return shipment.delivered_at
    return None


def _lost(shipment: Shipment, now: datetime) -> bool:
    if shipment.status == ShipmentStatus.DELIVERED or shipment.shipped_at is None:
        return False
    last_update = shipment.events[-1].occurred_at if shipment.events else shipment.shipped_at
    if (now - last_update).days >= LOST_AFTER_DAYS_WITHOUT_UPDATE:
        return True
    estimate = shipment.estimated_delivery
    return estimate is not None and _business_days(estimate, now.date()) >= (
        LOST_AFTER_BUSINESS_DAYS_LATE
    )


def _business_days(start: date, end: date) -> int:
    """Weekdays after `start`, up to and including `end`."""
    days, day = 0, start
    while day < end:
        day += timedelta(days=1)
        days += day.weekday() < 5
    return days
