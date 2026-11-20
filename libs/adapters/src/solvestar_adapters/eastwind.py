"""Adapter for Eastwind Commerce's order, customer, product, help-center, and helpdesk API.

Implements the CustomerService, OrderService, OrderActions, ProductService, HelpCenter,
HelpdeskService, and NotificationService ports for one Eastwind store (one tenant), mapping
Eastwind's API shapes onto SolveStar's domain models.
"""

from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from typing import Any

import httpx2

from solvestar_domain.errors import ActionRejected, UpstreamError
from solvestar_domain.models import (
    Address,
    Article,
    Customer,
    Money,
    Order,
    OrderLine,
    OrderStatus,
    Product,
    Refund,
    Return,
    ReturnStatus,
    Shipment,
    ShipmentStatus,
    Ticket,
    TicketComment,
    TrackingEvent,
)

Json = dict[str, Any]


class EastwindAdapter:
    def __init__(self, client: httpx2.AsyncClient, store: str):
        """`client` carries the base URL, timeouts, and credentials; one per process."""
        self._client = client
        self._store = store

    async def get_customer(self, customer_id: str) -> Customer | None:
        data = await self._get(f"/customers/{customer_id}")
        return _parse(_customer, data) if data is not None else None

    async def find_customer_by_email(self, email: str) -> Customer | None:
        data = await self._get("/customers", params={"email": email})
        matches = data.get("customers") if data is not None else None
        return _parse(_customer, matches[0]) if matches else None

    async def get_order(self, order_id: str) -> Order | None:
        data = await self._get(f"/orders/{order_id}")
        return _parse(_order, data) if data is not None else None

    async def list_orders(self, customer_id: str, limit: int = 10) -> list[Order]:
        data = await self._get(f"/customers/{customer_id}/orders", params={"limit": limit})
        if data is None:
            return []
        return [_parse(_order, item) for item in data.get("orders", [])]

    async def get_product(self, sku: str) -> Product | None:
        data = await self._get(f"/products/{sku}")
        return _parse(_product, data) if data is not None else None

    async def list_articles(self) -> list[Article]:
        data = await self._get("/help-center/articles")
        if data is None:
            return []
        return [_parse(_article, item) for item in data.get("articles", [])]

    async def create_ticket(
        self,
        subject: str,
        body: str,
        tags: list[str],
        requester_email: str | None,
        idempotency_key: str,
    ) -> str:
        data = await self._post(
            "/helpdesk/tickets",
            {"subject": subject, "body": body, "tags": tags, "requester_email": requester_email},
            headers={"Idempotency-Key": idempotency_key},
        )
        return str(data["id"])

    async def add_comment(self, ticket_id: str, body: str, author: str) -> None:
        await self._post(
            f"/helpdesk/tickets/{ticket_id}/comments", {"body": body, "author": author}
        )

    async def get_ticket(self, ticket_id: str) -> Ticket | None:
        data = await self._get(f"/helpdesk/tickets/{ticket_id}")
        return None if data is None else _parse(_ticket, data)

    async def set_status(self, ticket_id: str, status: str) -> None:
        try:
            response = await self._client.patch(
                f"/stores/{self._store}/helpdesk/tickets/{ticket_id}", json={"status": status}
            )
        except httpx2.HTTPError as exc:
            raise UpstreamError(f"Eastwind API request failed: {exc!r}") from exc
        if response.status_code != 200:
            raise UpstreamError(f"Eastwind API returned {response.status_code} for a ticket status")

    async def send_verification_code(
        self, customer_id: str, code: str, expires_at: datetime
    ) -> None:
        await self._post(
            "/notifications/verification-code",
            {"customer_id": customer_id, "code": code, "expires_at": expires_at.isoformat()},
        )

    async def send_message(self, customer_id: str, subject: str, body: str) -> None:
        await self._post(
            "/notifications/message",
            {"customer_id": customer_id, "subject": subject, "body": body},
        )

    async def cancel_order(self, order_id: str, reason: str, idempotency_key: str) -> Order:
        data = await self._act(f"/orders/{order_id}/cancel", {"reason": reason}, idempotency_key)
        return _parse(_order, data)

    async def update_shipping_address(
        self, order_id: str, address: Address, idempotency_key: str
    ) -> Order:
        data = await self._act(
            f"/orders/{order_id}/shipping-address", address.model_dump(), idempotency_key
        )
        return _parse(_order, data)

    async def create_return(
        self, order_id: str, skus: list[str], reason: str, idempotency_key: str
    ) -> Return:
        data = await self._act(
            f"/orders/{order_id}/returns", {"skus": skus, "reason": reason}, idempotency_key
        )
        return _parse(lambda d: _return(d, "USD"), data)

    async def issue_refund(
        self, order_id: str, amount: Money, reason: str, idempotency_key: str
    ) -> Refund:
        if amount.currency != "USD":
            raise ActionRejected(
                "unsupported_currency", f"Eastwind refunds in USD, not {amount.currency}."
            )
        cents = amount.amount * 100
        if cents != cents.to_integral_value():
            raise ActionRejected(
                "invalid_amount", f"{amount.amount} is not a whole number of cents."
            )
        data = await self._act(
            f"/orders/{order_id}/refunds",
            {"amount_cents": int(cents), "reason": reason},
            idempotency_key,
        )
        return _parse(lambda d: _refund(d, "USD"), data)

    async def _act(self, path: str, body: Json, idempotency_key: str) -> Json:
        """POST an order change. The store's refusals (404, 409, 422) raise ActionRejected;
        no answer, or a 5xx, raises UpstreamError (the change may or may not have happened)."""
        try:
            response = await self._client.post(
                f"/stores/{self._store}{path}",
                json=body,
                headers={"Idempotency-Key": idempotency_key},
            )
        except httpx2.HTTPError as exc:
            raise UpstreamError(f"Eastwind API request failed: {exc!r}") from exc
        if response.status_code in (404, 409, 422):
            raise _rejection(response)
        if response.status_code not in (200, 201):
            raise UpstreamError(f"Eastwind API returned {response.status_code} for {path}")
        try:
            data: Json = response.json()
        except ValueError as exc:
            raise UpstreamError(f"Eastwind API returned invalid JSON for {path}") from exc
        return data

    async def _post(self, path: str, body: Json, headers: dict[str, str] | None = None) -> Json:
        """POST to a store-scoped resource."""
        try:
            response = await self._client.post(
                f"/stores/{self._store}{path}", json=body, headers=headers
            )
        except httpx2.HTTPError as exc:
            raise UpstreamError(f"Eastwind API request failed: {exc!r}") from exc
        if response.status_code not in (200, 201, 202):
            raise UpstreamError(f"Eastwind API returned {response.status_code} for {path}")
        try:
            data: Json = response.json()
        except ValueError as exc:
            raise UpstreamError(f"Eastwind API returned invalid JSON for {path}") from exc
        return data

    async def _get(self, path: str, params: dict[str, Any] | None = None) -> Json | None:
        """GET a store-scoped resource. Returns None on 404."""
        try:
            response = await self._client.get(f"/stores/{self._store}{path}", params=params)
        except httpx2.HTTPError as exc:
            raise UpstreamError(f"Eastwind API request failed: {exc!r}") from exc
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise UpstreamError(f"Eastwind API returned {response.status_code} for {path}")
        try:
            data: Json = response.json()
        except ValueError as exc:
            raise UpstreamError(f"Eastwind API returned invalid JSON for {path}") from exc
        return data


def _ticket(data: Json) -> Ticket:
    return Ticket(
        id=str(data["id"]),
        status=data["status"],
        comments=[
            TicketComment(author=c["author"], created_at=datetime.fromisoformat(c["created_at"]))
            for c in data["comments"]
        ],
    )


def _parse[T](mapper: Callable[[Json], T], data: Json) -> T:
    try:
        return mapper(data)
    except (KeyError, TypeError, ValueError) as exc:  # pydantic's ValidationError is a ValueError
        raise UpstreamError(f"Eastwind API returned an unexpected payload: {exc!r}") from exc


def _rejection(response: httpx2.Response) -> ActionRejected:
    """Eastwind's refusal: {"error": {"code", "message"}} for its rules, FastAPI's
    {"detail": ...} for a missing order (404) or an invalid request (422)."""
    try:
        data = response.json()
    except ValueError:
        data = {}
    error = data.get("error") if isinstance(data, dict) else None
    if isinstance(error, dict) and "code" in error:
        return ActionRejected(str(error["code"]), str(error.get("message", "")))
    detail = data.get("detail") if isinstance(data, dict) else None
    if response.status_code == 404:
        return ActionRejected("order_not_found", str(detail or "Order not found."))
    return ActionRejected("invalid_request", str(detail or response.text))


def _money(cents: int, currency: str = "USD") -> Money:
    return Money(amount=Decimal(cents) / 100, currency=currency)


def _address(data: Json) -> Address:
    return Address.model_validate(data)


def _customer(data: Json) -> Customer:
    address = data.get("default_address")
    return Customer(
        id=data["id"],
        email=data["email"],
        first_name=data["first_name"],
        last_name=data["last_name"],
        phone=data.get("phone"),
        default_address=_address(address) if address else None,
        created_at=data["created_at"],
    )


def _product(data: Json) -> Product:
    return Product(
        sku=data["sku"],
        name=data["name"],
        category=data["category"],
        price=_money(data["price_cents"], data["currency"]),
        final_sale=data["final_sale"],
        warranty_months=data["warranty_months"],
    )


def _article(data: Json) -> Article:
    return Article(
        id=data["id"],
        title=data["title"],
        url=data["html_url"],
        category=data.get("category"),
        updated=data.get("updated_at"),
        body=data["body_markdown"],
    )


def _order(data: Json) -> Order:
    currency = data["currency"]
    return Order(
        id=data["id"],
        customer_id=data["customer_id"],
        status=OrderStatus(data["status"]),
        placed_at=data["placed_at"],
        lines=[
            OrderLine(
                sku=item["sku"],
                product_name=item["name"],
                quantity=item["quantity"],
                unit_price=_money(item["unit_price_cents"], currency),
                final_sale=item["final_sale"],
            )
            for item in data["line_items"]
        ],
        subtotal=_money(data["subtotal_cents"], currency),
        shipping=_money(data["shipping_cents"], currency),
        tax=_money(data["tax_cents"], currency),
        total=_money(data["total_cents"], currency),
        shipping_address=_address(data["shipping_address"]),
        shipments=[
            Shipment(
                id=f["id"],
                carrier=f["carrier"],
                tracking_number=f["tracking_number"],
                status=ShipmentStatus(f["status"]),
                skus=f["skus"],
                shipped_at=f["shipped_at"],
                estimated_delivery=f["estimated_delivery"],
                delivered_at=f["delivered_at"],
                events=[
                    TrackingEvent(
                        occurred_at=e["occurred_at"],
                        status=ShipmentStatus(e["status"]),
                        location=e["location"],
                        description=e["description"],
                    )
                    for e in f["tracking_events"]
                ],
            )
            for f in data["fulfillments"]
        ],
        refunds=[_refund(r, currency) for r in data["refunds"]],
        returns=[_return(r, currency) for r in data.get("returns", [])],
        cancelled_at=data["cancelled_at"],
    )


def _refund(data: Json, currency: str) -> Refund:
    return Refund(
        id=data["id"],
        amount=_money(data["amount_cents"], currency),
        reason=data["reason"],
        created_at=data["created_at"],
    )


def _return(data: Json, currency: str) -> Return:
    return Return(
        id=data["id"],
        skus=data["skus"],
        reason=data["reason"],
        status=ReturnStatus(data["status"]),
        return_shipping=_money(data["return_shipping_cents"], currency),
        label_url=data["label_url"],
        created_at=data["created_at"],
    )
