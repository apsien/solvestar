"""Fakes for agent tests.

The gateway: scripted model replies, streamed as the real gateway streams them (Messages
API events over SSE, then `gateway.done`). Triage and handoff-summary calls get canned
answers; resolution calls take the next scripted reply. Embedding and reranking go to the
knowledge-base fake, so searches work.

The tenant's systems: an in-memory commerce system with one customer and order (tests can
add more), which also makes the four order changes with idempotency keys, a helpdesk, and
the store's email (it records the codes it is asked to send).
"""

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, TypeVar

import httpx2
from kb_fakes import FakeGateway

from solvestar_adapters.eastwind_mcp import EastwindMcpActions
from solvestar_adapters.mcp import McpTools, load_pins
from solvestar_api.gateway import GatewayClient
from solvestar_domain.errors import ActionRejected, UpstreamError
from solvestar_domain.models import (
    Address,
    Customer,
    Money,
    Order,
    OrderLine,
    OrderStatus,
    Refund,
    Return,
    ReturnStatus,
    Shipment,
    ShipmentStatus,
    Ticket,
    TicketComment,
    TrackingEvent,
)

T = TypeVar("T")

TRIAGE_OK = {
    "intent": "returns_refunds",
    "confidence": 0.9,
    "risk": "low",
    "sentiment": "neutral",
    "language": "en",
    "needs_human": False,
    "abusive": False,
}


def text(value: str) -> dict[str, Any]:
    return {"type": "text", "text": value}


def tool_use(name: str, tool_input: dict[str, Any], tool_id: str = "toolu_1") -> dict[str, Any]:
    return {"type": "tool_use", "id": tool_id, "name": name, "input": tool_input}


def thinking(value: str = "Let me think.") -> dict[str, Any]:
    return {"type": "thinking", "thinking": value, "signature": "sig-" + value[:8]}


@dataclass
class Reply:
    content: list[dict[str, Any]]
    stop_reason: str = "end_turn"


def answer(value: str) -> Reply:
    return Reply([text(value)])


def calls(*blocks: dict[str, Any]) -> Reply:
    return Reply(list(blocks), "tool_use")


def call_summary(route: str, cost: str = "0.001") -> dict[str, Any]:
    return {
        "call_id": "00000000-0000-0000-0000-000000000001",
        "outcome": "ok",
        "route": route,
        "platform": "anthropic",
        "model": f"fake-{route}",
        "attempts": 1,
        "fallback_used": False,
        "usage": {
            "input_tokens": 100,
            "output_tokens": 20,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 50,
        },
        "cost_usd": cost,
        "latency_ms": 5,
        "ttft_ms": 2,
    }


def stream_events(reply: Reply) -> list[tuple[str, dict[str, Any]]]:
    """The (event name, data) pairs the gateway sends for one streamed reply."""
    events: list[tuple[str, dict[str, Any]]] = [
        (
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "model": "fake-resolution",
                    "content": [],
                    "stop_reason": None,
                    "usage": {"input_tokens": 100, "output_tokens": 1},
                },
            },
        )
    ]
    for index, block in enumerate(reply.content):
        if block["type"] == "text":
            start = {"type": "text", "text": ""}
            deltas = [{"type": "text_delta", "text": part} for part in _halves(block["text"])]
        elif block["type"] == "thinking":
            start = {"type": "thinking", "thinking": "", "signature": ""}
            deltas = [
                {"type": "thinking_delta", "thinking": block["thinking"]},
                {"type": "signature_delta", "signature": block["signature"]},
            ]
        else:
            start = {**block, "input": {}}
            deltas = [
                {"type": "input_json_delta", "partial_json": part}
                for part in _halves(json.dumps(block["input"]))
            ]
        events.append(
            (
                "content_block_start",
                {"type": "content_block_start", "index": index, "content_block": start},
            )
        )
        events += [
            ("content_block_delta", {"type": "content_block_delta", "index": index, "delta": delta})
            for delta in deltas
        ]
        events.append(("content_block_stop", {"type": "content_block_stop", "index": index}))
    events.append(
        (
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": reply.stop_reason, "stop_sequence": None},
                "usage": {"output_tokens": 20},
            },
        )
    )
    events.append(("message_stop", {"type": "message_stop"}))
    events.append(("gateway.done", call_summary("resolution")))
    return events


def _halves(value: str) -> list[str]:
    middle = len(value) // 2
    return [part for part in (value[:middle], value[middle:]) if part]


@dataclass
class ScriptedGateway:
    replies: list[Reply] = field(default_factory=list)
    triage: dict[str, Any] = field(default_factory=lambda: dict(TRIAGE_OK))
    failing: set[str] = field(default_factory=set)  # routes that answer with `failure`
    failure: tuple[int, str] = (503, "unavailable")  # (status, error type)
    requests: list[tuple[str, dict[str, Any]]] = field(default_factory=list)  # (route, body)
    kb: FakeGateway = field(default_factory=FakeGateway)

    def resolution_requests(self) -> list[dict[str, Any]]:
        return [body["request"] for route, body in self.requests if route == "resolution"]

    def routes(self) -> list[str]:
        return [route for route, _ in self.requests]

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        if path in ("/v1/embed", "/v1/rerank"):
            return self.kb.handle(request)
        body = json.loads(request.content)
        route = body["route"]
        self.requests.append((route, body))
        if route in self.failing:
            status, kind = self.failure
            return httpx2.Response(status, json={"error": {"type": kind, "message": kind}})
        if path == "/v1/generate/stream":
            reply = self.replies.pop(0)
            sse = "".join(
                f"event: {name}\ndata: {json.dumps(data)}\n\n"
                for name, data in stream_events(reply)
            )
            return httpx2.Response(
                200, content=sse.encode(), headers={"content-type": "text/event-stream"}
            )
        if route == "triage":
            message = {"content": [text(json.dumps(self.triage))]}
        else:
            message = {"content": [text("Customer wants: help.\nSuggested next step: reply.")]}
        return httpx2.Response(200, json={"message": message, **call_summary(route)})

    def client(self) -> GatewayClient:
        transport = httpx2.MockTransport(self.handle)
        return GatewayClient(httpx2.AsyncClient(transport=transport, base_url="http://gw.test"))


# The tenant's systems: one customer with one shipped order, and a helpdesk.

CUSTOMER_EMAIL = "olivia.johnson.189@example.com"
ORDER_ID = "EO-101734"
TRACKING_NUMBER = "1ZTEST000000000001"
NOW = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)


def make_order() -> Order:
    usd = Money(amount=Decimal("249.95"))
    return Order(
        id=ORDER_ID,
        customer_id="EO-C100189",
        status=OrderStatus.SHIPPED,
        placed_at=NOW - timedelta(days=20),
        lines=[
            OrderLine(
                sku="EO-TNT-0101",
                product_name="Ridgeline 2P Tent - Sage",
                quantity=1,
                unit_price=usd,
                final_sale=False,
            )
        ],
        subtotal=usd,
        shipping=Money(amount=Decimal(0)),
        tax=Money(amount=Decimal(0)),
        total=usd,
        shipping_address=Address(
            line1="12 Pine St", city="Boulder", region="CO", postal_code="80301", country="US"
        ),
        shipments=[
            Shipment(
                id=f"{ORDER_ID}-F1",
                carrier="UPS",
                tracking_number=TRACKING_NUMBER,
                status=ShipmentStatus.IN_TRANSIT,
                skus=["EO-TNT-0101"],
                shipped_at=NOW - timedelta(days=19),
                estimated_delivery=(NOW - timedelta(days=15)).date(),
                delivered_at=None,
                events=[
                    TrackingEvent(
                        occurred_at=NOW - timedelta(days=17),
                        status=ShipmentStatus.IN_TRANSIT,
                        location="Louisville, KY",
                        description="Arrived at carrier facility",
                    )
                ],
            )
        ],
        refunds=[],
    )


CUSTOMER = Customer(
    id="EO-C100189",
    email=CUSTOMER_EMAIL,
    first_name="Olivia",
    last_name="Johnson",
    phone="+1-303-555-0189",
    default_address=None,
    created_at=NOW - timedelta(days=400),
)


@dataclass
class FakeCommerce:
    down: bool = False
    orders: dict[str, Order] = field(default_factory=lambda: {ORDER_ID: make_order()})
    customers: list[Customer] = field(default_factory=lambda: [CUSTOMER])
    unanswered: int = 0  # the next n changes are made but their answers are lost
    changes: list[tuple[str, str]] = field(default_factory=list)  # (method, key) per call
    _results: dict[str, Any] = field(default_factory=dict)  # by idempotency key

    async def cancel_order(self, order_id: str, reason: str, idempotency_key: str) -> Order:
        def cancel(order: Order) -> tuple[Order, Order]:
            if order.status != OrderStatus.PROCESSING:
                raise ActionRejected("order_not_cancellable", "The order has shipped.")
            refund = Refund(
                id=f"{order.id}-R1",
                amount=order.total,
                reason=f"order cancelled: {reason}",
                created_at=NOW,
            )
            changed = order.model_copy(
                update={"status": OrderStatus.CANCELLED, "cancelled_at": NOW, "refunds": [refund]}
            )
            return changed, changed

        return await self._change("cancel_order", order_id, idempotency_key, cancel)

    async def update_shipping_address(
        self, order_id: str, address: Address, idempotency_key: str
    ) -> Order:
        def move(order: Order) -> tuple[Order, Order]:
            if order.status != OrderStatus.PROCESSING:
                raise ActionRejected("order_not_editable", "The order has shipped.")
            changed = order.model_copy(update={"shipping_address": address})
            return changed, changed

        return await self._change("update_shipping_address", order_id, idempotency_key, move)

    async def create_return(
        self, order_id: str, skus: list[str], reason: str, idempotency_key: str
    ) -> Return:
        def start(order: Order) -> tuple[Order, Return]:
            if any(set(skus) & set(r.skus) for r in order.returns):
                raise ActionRejected("items_already_returned", "Already being returned.")
            fee = "0" if reason in ("damaged", "defective", "wrong_item") else "6.95"
            return_id = f"{order.id}-RT{len(order.returns) + 1}"
            ret = Return(
                id=return_id,
                skus=skus,
                reason=reason,
                status=ReturnStatus.AWAITING_ITEM,
                return_shipping=Money(amount=Decimal(fee)),
                label_url=f"https://returns.example/labels/{return_id}",
                created_at=NOW,
            )
            return order.model_copy(update={"returns": [*order.returns, ret]}), ret

        return await self._change("create_return", order_id, idempotency_key, start)

    async def issue_refund(
        self, order_id: str, amount: Money, reason: str, idempotency_key: str
    ) -> Refund:
        def refund(order: Order) -> tuple[Order, Refund]:
            left = order.total.amount - sum(r.amount.amount for r in order.refunds)
            if amount.amount > left:
                raise ActionRejected("amount_exceeds_refundable", f"Only {left} is left.")
            made = Refund(
                id=f"{order.id}-R{len(order.refunds) + 1}",
                amount=amount,
                reason=reason,
                created_at=NOW,
            )
            return order.model_copy(update={"refunds": [*order.refunds, made]}), made

        return await self._change("issue_refund", order_id, idempotency_key, refund)

    async def _change(
        self, method: str, order_id: str, key: str, change: Callable[[Order], tuple[Order, T]]
    ) -> T:
        """Applies the change once per key and returns its record, as the real store does; a
        lost answer still changes the order."""
        self.changes.append((method, key))
        if key not in self._results:
            order = self.orders.get(order_id)
            if order is None:
                raise ActionRejected("order_not_found", f"No order {order_id}.")
            self.orders[order_id], self._results[key] = change(order)
        if self.unanswered:
            self.unanswered -= 1
            raise UpstreamError("Eastwind API timed out")
        return self._results[key]  # type: ignore[no-any-return]

    async def get_order(self, order_id: str) -> Order | None:
        if self.down:
            raise UpstreamError("Eastwind API returned 503")
        return self.orders.get(order_id)

    async def list_orders(self, customer_id: str, limit: int = 10) -> list[Order]:
        return [o for o in self.orders.values() if o.customer_id == customer_id][:limit]

    async def get_customer(self, customer_id: str) -> Customer | None:
        if self.down:
            raise UpstreamError("Eastwind API returned 503")
        return next((c for c in self.customers if c.id == customer_id), None)

    async def find_customer_by_email(self, email: str) -> Customer | None:
        if self.down:
            raise UpstreamError("Eastwind API returned 503")
        return next((c for c in self.customers if c.email == email), None)


@dataclass
class FakeHelpdesk:
    down: bool = False
    tickets: dict[str, dict[str, Any]] = field(default_factory=dict)

    async def create_ticket(
        self,
        subject: str,
        body: str,
        tags: list[str],
        requester_email: str | None,
        idempotency_key: str,
    ) -> str:
        if self.down:
            raise UpstreamError("Helpdesk returned 503")
        for ticket_id, ticket in self.tickets.items():
            if ticket["key"] == idempotency_key:
                return ticket_id
        ticket_id = str(5001 + len(self.tickets))
        self.tickets[ticket_id] = {
            "subject": subject,
            "body": body,
            "tags": tags,
            "requester_email": requester_email,
            "key": idempotency_key,
            "comments": [],
            "comment_times": [],
            "status": "open",
        }
        return ticket_id

    async def add_comment(self, ticket_id: str, body: str, author: str) -> None:
        if self.down:
            raise UpstreamError("Helpdesk returned 503")
        self.tickets[ticket_id]["comments"].append((author, body))
        self.tickets[ticket_id]["comment_times"].append(datetime.now(UTC))

    async def get_ticket(self, ticket_id: str) -> Ticket | None:
        if self.down:
            raise UpstreamError("Helpdesk returned 503")
        ticket = self.tickets.get(ticket_id)
        if ticket is None:
            return None
        comments = [
            TicketComment(author=author, created_at=at)
            for (author, _), at in zip(ticket["comments"], ticket["comment_times"], strict=True)
        ]
        return Ticket(id=ticket_id, status=ticket["status"], comments=comments)

    async def set_status(self, ticket_id: str, status: str) -> None:
        if self.down:
            raise UpstreamError("Helpdesk returned 503")
        self.tickets[ticket_id]["status"] = status


@dataclass
class FakeNotifications:
    down: bool = False
    sent: list[tuple[str, str, datetime]] = field(default_factory=list)  # customer, code, expiry
    messages: list[tuple[str, str, str]] = field(default_factory=list)  # customer, subject, body

    async def send_verification_code(
        self, customer_id: str, code: str, expires_at: datetime
    ) -> None:
        if self.down:
            raise UpstreamError("Eastwind API returned 502")
        self.sent.append((customer_id, code, expires_at))

    async def send_message(self, customer_id: str, subject: str, body: str) -> None:
        if self.down:
            raise UpstreamError("Eastwind API returned 502")
        self.messages.append((customer_id, subject, body))


@dataclass
class FakeSystems:
    commerce_system: FakeCommerce = field(default_factory=FakeCommerce)
    helpdesk_system: FakeHelpdesk = field(default_factory=FakeHelpdesk)
    notifications_system: FakeNotifications = field(default_factory=FakeNotifications)
    store_tools: dict[str, Any] = field(default_factory=dict)  # the stores on MCP

    def commerce(self, tenant_id: str) -> FakeCommerce:
        return self.commerce_system

    def order_actions(self, tenant_id: str) -> FakeCommerce | EastwindMcpActions:
        tools = self.store_tools.get(tenant_id)
        return EastwindMcpActions(tools) if tools else self.commerce_system

    def helpdesk(self, tenant_id: str) -> FakeHelpdesk:
        return self.helpdesk_system

    def notifications(self, tenant_id: str) -> FakeNotifications:
        return self.notifications_system

    def order_tools(self, tenant_id: str) -> McpTools | None:
        return self.store_tools.get(tenant_id)


class FakeStoreTools:
    """A store's tools on its MCP server (item 4.8): the reviewed copy, and given results.
    `failure`: raised by every call, as the client raises when the server can't answer."""

    def __init__(self, results: dict[str, Any] | None = None, failure: Exception | None = None):
        self.pins = load_pins(Path(__file__).parents[3] / "config" / "mcp" / "eastwind.json")
        self.results = results or {}
        self.failure = failure
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((name, arguments))
        if self.failure is not None:
            raise self.failure
        return self.results[name]
