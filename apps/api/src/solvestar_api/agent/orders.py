"""Order tools' view of the customer's systems: verification, and the order data the
model is shown (DESIGN.md §5.3, §14.2).

Tool results are minimal: what an order-status conversation needs, and nothing that
identifies or locates the customer (no name, email, phone, or street address).
"""

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol

from solvestar_domain.models import Money, Order
from solvestar_domain.ports import CustomerService, HelpdeskService, OrderService

MAX_VERIFICATION_FAILURES = 3  # per conversation; then the conversation goes to a person
# Per order, across conversations and customers, within the window: limits guessing an
# order's email by starting new chats.
MAX_ORDER_VERIFICATION_FAILURES = 5
ORDER_VERIFICATION_WINDOW = timedelta(hours=24)
TRACKING_EVENTS_SHOWN = 5

NOT_VERIFIED = (
    "Not allowed: this order is not verified in this conversation. Ask the customer for the "
    "order number and the email address used for the order, then call verify_order."
)


class Commerce(OrderService, CustomerService, Protocol):
    pass


class Systems(Protocol):
    """The tenant's own systems, reached through adapters (ADR-008)."""

    def commerce(self, tenant_id: str) -> Commerce: ...

    def helpdesk(self, tenant_id: str) -> HelpdeskService | None: ...


def normalize_order_id(order_id: str) -> str:
    return order_id.strip().upper()


def normalize_email(email: str) -> str:
    return email.strip().lower()


def order_view(order: Order) -> dict[str, Any]:
    address = order.shipping_address
    return {
        "order_id": order.id,
        "status": order.status.value,
        "placed_at": _day(order.placed_at),
        "cancelled_at": _day(order.cancelled_at),
        "items": [
            {
                "name": line.product_name,
                "quantity": line.quantity,
                "unit_price": _money(line.unit_price),
                "final_sale": line.final_sale,
            }
            for line in order.lines
        ],
        "total": _money(order.total),
        "ships_to": f"{address.city}, {address.region}",
        "shipments": [
            {
                "carrier": shipment.carrier,
                "status": shipment.status.value,
                "items": len(shipment.skus),
                "shipped_at": _day(shipment.shipped_at),
                "estimated_delivery": _day(shipment.estimated_delivery),
                "delivered_at": _day(shipment.delivered_at),
            }
            for shipment in order.shipments
        ],
        "items_not_yet_shipped": _unshipped(order),
        "refunds": [
            {"amount": _money(refund.amount), "date": _day(refund.created_at)}
            for refund in order.refunds
        ],
    }


def tracking_view(order: Order, now: datetime) -> dict[str, Any]:
    shipments = []
    for shipment in order.shipments:
        last = shipment.events[-1] if shipment.events else None
        shipments.append(
            {
                "carrier": shipment.carrier,
                "tracking_number": shipment.tracking_number,
                "status": shipment.status.value,
                "shipped_at": _day(shipment.shipped_at),
                "estimated_delivery": _day(shipment.estimated_delivery),
                "delivered_at": _day(shipment.delivered_at),
                # Computed here so the model need not do date arithmetic for the
                # lost-package rule (no tracking update for 7 days).
                "days_since_last_update": (now - last.occurred_at).days if last else None,
                "recent_events": [
                    {
                        "date": event.occurred_at.isoformat(timespec="minutes"),
                        "status": event.status.value,
                        "location": event.location,
                        "description": event.description,
                    }
                    for event in shipment.events[-TRACKING_EVENTS_SHOWN:]
                ],
            }
        )
    return {
        "order_id": order.id,
        "order_status": order.status.value,
        "checked_on": now.date().isoformat(),
        "shipments": shipments,
        "items_not_yet_shipped": _unshipped(order),
    }


def _unshipped(order: Order) -> int:
    shipped = {sku for shipment in order.shipments for sku in shipment.skus}
    return sum(1 for line in order.lines if line.sku not in shipped)


def _money(money: Money) -> str:
    return f"{money.amount.quantize(Decimal('0.01'))} {money.currency}"


def _day(value: Any) -> str | None:
    if value is None:
        return None
    return value.date().isoformat() if isinstance(value, datetime) else value.isoformat()
