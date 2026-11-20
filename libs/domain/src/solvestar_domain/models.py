"""Domain models for customer systems of record (orders, customers, products, help center).

These are SolveStar's own shapes. Adapters map each customer's systems onto them,
so the core never depends on a specific customer's schema (ADR-008).
"""

from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum

from pydantic import BaseModel, ConfigDict


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True)


class Money(_Model):
    amount: Decimal
    currency: str = "USD"


class Address(_Model):
    line1: str
    line2: str | None = None
    city: str
    region: str
    postal_code: str
    country: str


class Customer(_Model):
    id: str
    email: str
    first_name: str
    last_name: str
    phone: str | None
    default_address: Address | None
    created_at: datetime


class Product(_Model):
    sku: str
    name: str
    category: str
    price: Money
    final_sale: bool
    warranty_months: int


class OrderStatus(StrEnum):
    PROCESSING = "processing"
    PARTIALLY_SHIPPED = "partially_shipped"
    SHIPPED = "shipped"
    DELIVERED = "delivered"
    CANCELLED = "cancelled"


class ShipmentStatus(StrEnum):
    LABEL_CREATED = "label_created"
    IN_TRANSIT = "in_transit"
    OUT_FOR_DELIVERY = "out_for_delivery"
    DELIVERED = "delivered"
    EXCEPTION = "exception"


class OrderLine(_Model):
    sku: str
    product_name: str
    quantity: int
    unit_price: Money
    final_sale: bool


class TrackingEvent(_Model):
    occurred_at: datetime
    status: ShipmentStatus
    location: str | None
    description: str


class Shipment(_Model):
    id: str
    carrier: str
    tracking_number: str
    status: ShipmentStatus
    skus: list[str]
    shipped_at: datetime | None
    estimated_delivery: date | None
    delivered_at: datetime | None
    events: list[TrackingEvent]


class Refund(_Model):
    id: str
    amount: Money
    reason: str
    created_at: datetime


class ReturnStatus(StrEnum):
    AWAITING_ITEM = "awaiting_item"  # the customer has the label; the item isn't back yet
    RECEIVED = "received"
    CLOSED = "closed"


class Return(_Model):
    id: str
    skus: list[str]
    reason: str
    status: ReturnStatus
    return_shipping: Money  # deducted from the refund
    label_url: str
    created_at: datetime


class Order(_Model):
    id: str
    customer_id: str
    status: OrderStatus
    placed_at: datetime
    lines: list[OrderLine]
    subtotal: Money
    shipping: Money
    tax: Money
    total: Money
    shipping_address: Address
    shipments: list[Shipment]
    refunds: list[Refund]
    returns: list[Return] = []
    cancelled_at: datetime | None = None


class TicketComment(_Model):
    author: str  # "customer", "solvestar", or a person on the support team
    created_at: datetime


class Ticket(_Model):
    """A helpdesk ticket as SolveStar follows it: its status and who has commented."""

    id: str
    status: str  # open, pending, solved
    comments: list[TicketComment]


class Article(_Model):
    """A help-center article. `body` is markdown."""

    id: str
    title: str
    url: str
    category: str | None
    updated: date | None
    body: str
