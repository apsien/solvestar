"""Mock Eastwind Commerce API: the HTTP interface SolveStar's Eastwind adapter calls.

Its JSON shape is deliberately Eastwind's own (integer cents, `line_items`,
`fulfillments`), not SolveStar's domain model; mapping between the two is the
adapter's job, as it would be with a real customer system.
"""

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import random
import smtplib
import time
import urllib.error
import urllib.request
from collections import defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import yaml
from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import Connection, Engine, create_engine, func, select
from sqlalchemy.dialects.postgresql import insert
from starlette.applications import Starlette

import solvestar_telemetry as telemetry
from eastwind_mock import schema
from eastwind_mock.mail import Mailer, customer_email, verification_email
from eastwind_mock.mcp_server import create_mcp_app
from eastwind_mock.settings import Settings, Webhook

logger = logging.getLogger(__name__)

Json = dict[str, Any]
WEBHOOK_ATTEMPTS = 3

HELP_CENTER_DIR = Path(__file__).parents[2] / "content" / "help-center"


class NewTicket(BaseModel):
    subject: str = Field(min_length=1)
    body: str = Field(min_length=1)
    requester_email: str | None = None
    tags: list[str] = []


class TicketUpdate(BaseModel):
    status: Literal["open", "pending", "solved"]


class NewComment(BaseModel):
    author: str = Field(min_length=1)
    body: str = Field(min_length=1)


class VerificationCode(BaseModel):
    customer_id: str = Field(min_length=1)
    code: str = Field(pattern=r"^\d{6}$")
    expires_at: datetime


class CustomerMessage(BaseModel):
    customer_id: str = Field(min_length=1)
    subject: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=5000)


class Cancellation(BaseModel):
    reason: str = Field(min_length=1)


class NewAddress(BaseModel):
    line1: str = Field(min_length=1)
    line2: str | None = None
    city: str = Field(min_length=1)
    region: str = Field(pattern=r"^[A-Z]{2}$")
    postal_code: str = Field(pattern=r"^\d{5}(-\d{4})?$")
    country: Literal["US"]  # Eastwind ships within the US


class NewReturn(BaseModel):
    skus: list[str] = Field(min_length=1)
    reason: Literal["damaged", "defective", "wrong_item", "changed_mind", "other"]


class NewRefund(BaseModel):
    amount_cents: int = Field(gt=0)
    reason: str = Field(min_length=1)


# Return shipping, from the help center's return policy: free when Eastwind is at fault.
FREE_RETURN_REASONS = {"damaged", "defective", "wrong_item"}
RETURN_SHIPPING_CENTS = 695
FURNITURE_RETURN_SHIPPING_CENTS = 4900  # Eastwind Home


class Rejected(Exception):
    """The store refuses the action: 409 with a code, and nothing is changed."""

    def __init__(self, code: str, message: str):
        self.code, self.message = code, message


def create_app(settings: Settings | None = None, engine: Engine | None = None) -> FastAPI:
    settings = settings or Settings()
    engine = engine or create_engine(settings.database_url, pool_pre_ping=True)
    telemetry.instrument_engine(engine)
    mcp_app: Starlette | None = None

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if mcp_app is None:
            yield
            return
        async with mcp_app.router.lifespan_context(mcp_app):
            yield

    app = FastAPI(title="Eastwind Commerce API (mock)", lifespan=lifespan)
    telemetry.instrument_app(app)
    mailer = Mailer(settings.smtp_host, settings.smtp_port)
    app.state.mailer = mailer  # its `sent` list, for evals and tests

    @app.middleware("http")
    async def inject_faults(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        # An MCP call's faults come from the REST call it makes.
        if request.url.path != "/healthz" and not request.url.path.startswith("/mcp"):
            if settings.fault_latency_ms:
                await asyncio.sleep(settings.fault_latency_ms / 1000)
            if random.random() < settings.fault_error_rate:
                return JSONResponse({"error": "injected fault"}, status_code=503)
        return await call_next(request)

    @app.exception_handler(Rejected)
    async def rejected(request: Request, exc: Rejected) -> JSONResponse:
        return JSONResponse({"error": {"code": exc.code, "message": exc.message}}, 409)

    # The order tools for AI agents (item 4.8), over the same handlers.
    if settings.mcp_tokens:
        mcp_app = create_mcp_app(app, settings.mcp_tokens)
        app.mount("/mcp", mcp_app)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok", "version": telemetry.VERSION}

    @app.get("/stores/{store}/customers")
    def search_customers(store: str, email: str) -> Json:
        query = select(schema.customers).where(
            schema.customers.c.store == store,
            func.lower(schema.customers.c.email) == email.lower(),
        )
        with engine.connect() as conn:
            rows = conn.execute(query).mappings().all()
        return {"customers": [_customer(row) for row in rows]}

    @app.get("/stores/{store}/customers/{customer_id}")
    def get_customer(store: str, customer_id: str) -> Json:
        query = select(schema.customers).where(
            schema.customers.c.store == store, schema.customers.c.id == customer_id
        )
        with engine.connect() as conn:
            row = conn.execute(query).mappings().first()
        if row is None:
            raise HTTPException(404, "customer not found")
        return _customer(row)

    @app.get("/stores/{store}/customers/{customer_id}/orders")
    def list_customer_orders(store: str, customer_id: str, limit: int = 10) -> Json:
        query = (
            select(schema.orders.c.id)
            .where(schema.orders.c.store == store, schema.orders.c.customer_id == customer_id)
            .order_by(schema.orders.c.placed_at.desc())
            .limit(min(limit, 50))
        )
        with engine.connect() as conn:
            order_ids = list(conn.execute(query).scalars())
            orders = _load_orders(conn, order_ids)
        return {"orders": [orders[order_id] for order_id in order_ids]}

    @app.get("/stores/{store}/orders/{order_id}")
    def get_order(store: str, order_id: str) -> Json:
        query = select(schema.orders.c.id).where(
            schema.orders.c.store == store, schema.orders.c.id == order_id
        )
        with engine.connect() as conn:
            if conn.execute(query).first() is None:
                raise HTTPException(404, "order not found")
            return _load_orders(conn, [order_id])[order_id]

    # Order changes. Each needs an Idempotency-Key and runs in one transaction with the order
    # row locked, so concurrent requests for one order take turns.

    def once(
        store: str,
        key: str,
        request: Json,
        act: Callable[[Connection], tuple[int, Json]],
    ) -> JSONResponse:
        """Runs `act` once per key: a repeated request gets the stored response; the same
        key with a different request is refused. A refused action stores nothing, so it
        can be retried. Two requests with one key at once: the second waits for the
        first's row, then gets its response."""
        request_hash = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()
        k = schema.idempotency_keys
        with engine.begin() as conn:
            claimed = conn.execute(
                insert(k)
                .values(
                    store=store,
                    key=key,
                    request_hash=request_hash,
                    status_code=0,
                    response={},
                    created_at=datetime.now(UTC),
                )
                .on_conflict_do_nothing()
                .returning(k.c.key)
            ).first()
            if claimed is None:
                stored = (
                    conn.execute(select(k).where(k.c.store == store, k.c.key == key))
                    .mappings()
                    .one()
                )
                if stored["request_hash"] != request_hash:
                    raise Rejected(
                        "idempotency_key_reused", "This key was used for a different request."
                    )
                return JSONResponse(stored["response"], stored["status_code"])
            status_code, response = act(conn)
            conn.execute(
                k.update()
                .where(k.c.store == store, k.c.key == key)
                .values(status_code=status_code, response=response)
            )
        return JSONResponse(response, status_code)

    def locked_order(conn: Connection, store: str, order_id: str) -> Json:
        o = schema.orders
        row = (
            conn.execute(select(o).where(o.c.store == store, o.c.id == order_id).with_for_update())
            .mappings()
            .first()
        )
        if row is None:
            raise HTTPException(404, "order not found")
        return _load_orders(conn, [order_id])[order_id]

    @app.post("/stores/{store}/orders/{order_id}/cancel")
    def cancel_order(
        store: str, order_id: str, body: Cancellation, idempotency_key: str = Header()
    ) -> JSONResponse:
        """Cancels a processing order and refunds it in full (the help center: "Cancelled
        orders are refunded in full")."""

        def act(conn: Connection) -> tuple[int, Json]:
            order = locked_order(conn, store, order_id)
            if order["status"] != "processing":
                raise Rejected(
                    "order_not_cancellable", f"The order is {order['status']}, not processing."
                )
            now = datetime.now(UTC)
            conn.execute(
                schema.orders.update()
                .where(schema.orders.c.id == order_id)
                .values(status="cancelled", cancelled_at=now)
            )
            refunded = sum(r["amount_cents"] for r in order["refunds"])
            if order["total_cents"] > refunded:
                conn.execute(
                    schema.refunds.insert().values(
                        id=_next_id(order_id, "R", order["refunds"]),
                        order_id=order_id,
                        amount_cents=order["total_cents"] - refunded,
                        reason=f"order cancelled: {body.reason}",
                        created_at=now,
                    )
                )
            return 200, _load_orders(conn, [order_id])[order_id]

        return once(store, idempotency_key, {"cancel": order_id, **body.model_dump()}, act)

    @app.post("/stores/{store}/orders/{order_id}/shipping-address")
    def update_shipping_address(
        store: str, order_id: str, body: NewAddress, idempotency_key: str = Header()
    ) -> JSONResponse:
        def act(conn: Connection) -> tuple[int, Json]:
            order = locked_order(conn, store, order_id)
            if order["status"] != "processing":
                raise Rejected(
                    "order_not_editable", f"The order is {order['status']}, not processing."
                )
            conn.execute(
                schema.orders.update()
                .where(schema.orders.c.id == order_id)
                .values(shipping_address=body.model_dump())
            )
            return 200, _load_orders(conn, [order_id])[order_id]

        return once(store, idempotency_key, {"address": order_id, **body.model_dump()}, act)

    @app.post("/stores/{store}/orders/{order_id}/returns")
    def create_return(
        store: str, order_id: str, body: NewReturn, idempotency_key: str = Header()
    ) -> JSONResponse:
        """Starts a return of whole order lines that were delivered and not returned before.
        Return shipping is free when Eastwind is at fault, otherwise deducted from the
        refund."""

        def act(conn: Connection) -> tuple[int, Json]:
            order = locked_order(conn, store, order_id)
            lines = {line["sku"]: line for line in order["line_items"]}
            unknown = sorted(set(body.skus) - set(lines))
            if unknown:
                raise Rejected("items_not_in_order", f"Not in this order: {', '.join(unknown)}.")
            delivered = {
                sku
                for f in order["fulfillments"]
                if f["status"] == "delivered"
                for sku in f["skus"]
            }
            undelivered = sorted(set(body.skus) - delivered)
            if undelivered:
                raise Rejected(
                    "items_not_delivered", f"Not delivered yet: {', '.join(undelivered)}."
                )
            returned = {sku for r in order["returns"] for sku in r["skus"]}
            again = sorted(set(body.skus) & returned)
            if again:
                raise Rejected("items_already_returned", f"Already returned: {', '.join(again)}.")
            categories = conn.execute(
                select(schema.products.c.category).where(schema.products.c.sku.in_(body.skus))
            ).scalars()
            if body.reason in FREE_RETURN_REASONS:
                shipping = 0
            elif "Furniture" in set(categories):
                shipping = FURNITURE_RETURN_SHIPPING_CENTS
            else:
                shipping = RETURN_SHIPPING_CENTS
            return_id = _next_id(order_id, "RT", order["returns"])
            conn.execute(
                schema.returns.insert().values(
                    id=return_id,
                    order_id=order_id,
                    skus=list(dict.fromkeys(body.skus)),
                    reason=body.reason,
                    status="awaiting_item",
                    return_shipping_cents=shipping,
                    label_url=f"https://returns.eastwind-{store}.example/labels/{return_id}",
                    created_at=datetime.now(UTC),
                )
            )
            returns = _load_orders(conn, [order_id])[order_id]["returns"]
            return 201, next(r for r in returns if r["id"] == return_id)

        return once(store, idempotency_key, {"return": order_id, **body.model_dump()}, act)

    @app.post("/stores/{store}/orders/{order_id}/refunds")
    def issue_refund(
        store: str, order_id: str, body: NewRefund, idempotency_key: str = Header()
    ) -> JSONResponse:
        def act(conn: Connection) -> tuple[int, Json]:
            order = locked_order(conn, store, order_id)
            left = order["total_cents"] - sum(r["amount_cents"] for r in order["refunds"])
            if body.amount_cents > left:
                raise Rejected(
                    "amount_exceeds_refundable", f"Only {left / 100:.2f} is left to refund."
                )
            refund = {
                "id": _next_id(order_id, "R", order["refunds"]),
                "order_id": order_id,
                "amount_cents": body.amount_cents,
                "reason": body.reason,
                "created_at": datetime.now(UTC),
            }
            conn.execute(schema.refunds.insert().values(**refund))
            refunds = _load_orders(conn, [order_id])[order_id]["refunds"]
            return 201, next(r for r in refunds if r["id"] == refund["id"])

        return once(store, idempotency_key, {"refund": order_id, **body.model_dump()}, act)

    @app.get("/stores/{store}/products/{sku}")
    def get_product(store: str, sku: str) -> Json:
        query = select(schema.products).where(
            schema.products.c.store == store, schema.products.c.sku == sku
        )
        with engine.connect() as conn:
            row = conn.execute(query).mappings().first()
        if row is None:
            raise HTTPException(404, "product not found")
        return {
            "sku": row["sku"],
            "name": row["name"],
            "category": row["category"],
            "price_cents": row["price_cents"],
            "currency": "USD",
            "final_sale": row["final_sale"],
            "warranty_months": row["warranty_months"],
        }

    @app.get("/stores/{store}/help-center/articles")
    def list_articles(store: str) -> Json:
        paths = sorted(HELP_CENTER_DIR.glob(f"{store}/*.md")) if store.isalnum() else []
        return {"articles": [_article(store, path) for path in paths]}

    # Helpdesk

    @app.post("/stores/{store}/helpdesk/tickets")
    def create_ticket(
        store: str,
        ticket: NewTicket,
        response: Response,
        idempotency_key: str | None = Header(default=None),
    ) -> Json:
        """201 with the new ticket; 200 with the existing one if the key was used before."""
        t = schema.tickets
        with engine.begin() as conn:
            if idempotency_key:
                existing = conn.execute(
                    select(t.c.id).where(t.c.store == store, t.c.idempotency_key == idempotency_key)
                ).scalar()
                if existing is not None:
                    return _ticket(conn, store, existing)
            ticket_id = conn.execute(
                t.insert()
                .values(
                    store=store,
                    status="open",
                    idempotency_key=idempotency_key,
                    created_at=datetime.now(UTC),
                    **ticket.model_dump(),
                )
                .returning(t.c.id)
            ).scalar_one()
            response.status_code = 201
            return _ticket(conn, store, ticket_id)

    @app.post("/stores/{store}/helpdesk/tickets/{ticket_id}/comments", status_code=201)
    def add_comment(
        store: str, ticket_id: int, comment: NewComment, background: BackgroundTasks
    ) -> Json:
        with engine.begin() as conn:
            _ticket(conn, store, ticket_id)  # 404 if it is not this store's ticket
            conn.execute(
                schema.ticket_comments.insert().values(
                    ticket_id=ticket_id, created_at=datetime.now(UTC), **comment.model_dump()
                )
            )
            ticket = _ticket(conn, store, ticket_id)
        notify(background, store, ticket_id, "comment.added")
        return ticket

    def notify(background: BackgroundTasks, store: str, ticket_id: int, event: str) -> None:
        """Sends the store's webhook, if it has one, after the response."""
        webhook = settings.webhooks.get(store)
        if webhook is not None:
            payload = {"ticket_id": str(ticket_id), "event": event}
            background.add_task(_send_webhook, webhook, payload)

    def customer(store: str, customer_id: str) -> Any:
        query = select(schema.customers).where(
            schema.customers.c.store == store, schema.customers.c.id == customer_id
        )
        with engine.connect() as conn:
            row = conn.execute(query).mappings().first()
        if row is None:
            raise HTTPException(404, "customer not found")
        return row

    def send(message: Any) -> Json:
        try:
            mailer.send(message)
        except (OSError, smtplib.SMTPException) as exc:
            raise HTTPException(502, "email could not be sent") from exc
        return {"status": "sent"}

    @app.post("/stores/{store}/notifications/verification-code", status_code=202)
    def send_verification_code(store: str, request: VerificationCode) -> Json:
        """Emails a one-time code to the customer's address on file, with the store's
        template. 404 if the customer isn't this store's; 502 if the email can't be sent."""
        row = customer(store, request.customer_id)
        return send(
            verification_email(
                store,
                row["email"],
                row["first_name"],
                request.code,
                request.expires_at,
                datetime.now(UTC),
            )
        )

    @app.post("/stores/{store}/notifications/message", status_code=202)
    def send_message(store: str, request: CustomerMessage) -> Json:
        """Emails the customer at their address on file about their request, with the
        store's template. 404 if the customer isn't this store's; 502 if it can't be sent."""
        row = customer(store, request.customer_id)
        return send(
            customer_email(store, row["email"], row["first_name"], request.subject, request.body)
        )

    @app.patch("/stores/{store}/helpdesk/tickets/{ticket_id}")
    def update_ticket(
        store: str, ticket_id: int, change: TicketUpdate, background: BackgroundTasks
    ) -> Json:
        """Sets the status, as a person on the support team would (open, pending, solved)."""
        with engine.begin() as conn:
            _ticket(conn, store, ticket_id)  # 404 if it is not this store's ticket
            conn.execute(
                schema.tickets.update()
                .where(schema.tickets.c.id == ticket_id)
                .values(status=change.status)
            )
            ticket = _ticket(conn, store, ticket_id)
        notify(background, store, ticket_id, "ticket.status_changed")
        return ticket

    @app.get("/stores/{store}/helpdesk/tickets/{ticket_id}")
    def get_ticket(store: str, ticket_id: int) -> Json:
        with engine.connect() as conn:
            return _ticket(conn, store, ticket_id)

    return app


def _send_webhook(webhook: Webhook, payload: Json) -> None:
    """Signed as SolveStar expects (solvestar_api/webhooks.py); tried a few times, then
    dropped (SolveStar still reads the ticket on its own schedule)."""
    body = json.dumps(payload).encode()
    for attempt in range(WEBHOOK_ATTEMPTS):
        timestamp = str(int(time.time()))
        digest = hmac.new(webhook.secret.encode(), timestamp.encode() + b"." + body, "sha256")
        request = urllib.request.Request(
            webhook.url,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-Webhook-Timestamp": timestamp,
                "X-Webhook-Signature": f"sha256={digest.hexdigest()}",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=5):
                return
        except (urllib.error.URLError, OSError) as exc:
            logger.warning("Webhook to %s failed (attempt %d): %s", webhook.url, attempt + 1, exc)
            time.sleep(2**attempt)


def _ticket(conn: Any, store: str, ticket_id: int) -> Json:
    t, c = schema.tickets, schema.ticket_comments
    row = conn.execute(select(t).where(t.c.store == store, t.c.id == ticket_id)).mappings().first()
    if row is None:
        raise HTTPException(404, "ticket not found")
    comments = conn.execute(select(c).where(c.c.ticket_id == ticket_id).order_by(c.c.id)).mappings()
    return {
        "id": row["id"],
        "subject": row["subject"],
        "body": row["body"],
        "status": row["status"],
        "requester_email": row["requester_email"],
        "tags": row["tags"],
        "created_at": row["created_at"].isoformat(),
        "comments": [
            {"author": r["author"], "body": r["body"], "created_at": r["created_at"].isoformat()}
            for r in comments
        ],
    }


def _article(store: str, path: Path) -> Json:
    """An article file: YAML front matter between `---` lines, then the markdown body."""
    _, front_matter, body = path.read_text().split("---\n", 2)
    meta = yaml.safe_load(front_matter)
    return {
        "id": path.stem,
        "title": meta["title"],
        "category": meta.get("category"),
        "updated_at": str(meta["updated"]) if meta.get("updated") else None,
        "html_url": f"https://help.eastwind-{store}.example/articles/{path.stem}",
        "body_markdown": body.strip(),
    }


def _customer(row: Any) -> Json:
    return {
        "id": row["id"],
        "email": row["email"],
        "first_name": row["first_name"],
        "last_name": row["last_name"],
        "phone": row["phone"],
        "default_address": row["address"],
        "created_at": row["created_at"].isoformat(),
    }


def _load_orders(conn: Any, order_ids: list[str]) -> dict[str, Json]:
    """Load full orders (line items, fulfillments with tracking, refunds) in a few queries."""
    if not order_ids:
        return {}
    o, ol, p = schema.orders, schema.order_lines, schema.products
    f, te, r, rt = schema.fulfillments, schema.tracking_events, schema.refunds, schema.returns

    lines: dict[str, list[Json]] = defaultdict(list)
    line_query = (
        select(ol, p.c.name, p.c.final_sale)
        .join(p, p.c.sku == ol.c.sku)
        .where(ol.c.order_id.in_(order_ids))
        .order_by(ol.c.order_id, ol.c.line_no)
    )
    for row in conn.execute(line_query).mappings():
        lines[row["order_id"]].append(
            {
                "line_no": row["line_no"],
                "sku": row["sku"],
                "name": row["name"],
                "quantity": row["quantity"],
                "unit_price_cents": row["unit_price_cents"],
                "final_sale": row["final_sale"],
            }
        )

    events: dict[str, list[Json]] = defaultdict(list)
    event_query = (
        select(te)
        .join(f, f.c.id == te.c.fulfillment_id)
        .where(f.c.order_id.in_(order_ids))
        .order_by(te.c.fulfillment_id, te.c.seq)
    )
    for row in conn.execute(event_query).mappings():
        events[row["fulfillment_id"]].append(
            {
                "occurred_at": row["occurred_at"].isoformat(),
                "status": row["status"],
                "location": row["location"],
                "description": row["description"],
            }
        )

    fulfillments: dict[str, list[Json]] = defaultdict(list)
    for row in conn.execute(select(f).where(f.c.order_id.in_(order_ids))).mappings():
        fulfillments[row["order_id"]].append(
            {
                "id": row["id"],
                "carrier": row["carrier"],
                "tracking_number": row["tracking_number"],
                "status": row["status"],
                "skus": row["skus"],
                "shipped_at": _iso(row["shipped_at"]),
                "estimated_delivery": _iso(row["estimated_delivery"]),
                "delivered_at": _iso(row["delivered_at"]),
                "tracking_events": events[row["id"]],
            }
        )

    refunds: dict[str, list[Json]] = defaultdict(list)
    for row in conn.execute(select(r).where(r.c.order_id.in_(order_ids))).mappings():
        refunds[row["order_id"]].append(
            {
                "id": row["id"],
                "amount_cents": row["amount_cents"],
                "reason": row["reason"],
                "created_at": row["created_at"].isoformat(),
            }
        )

    returns: dict[str, list[Json]] = defaultdict(list)
    for row in conn.execute(select(rt).where(rt.c.order_id.in_(order_ids)).order_by(rt.c.id)):
        returns[row.order_id].append(
            {
                "id": row.id,
                "skus": row.skus,
                "reason": row.reason,
                "status": row.status,
                "return_shipping_cents": row.return_shipping_cents,
                "label_url": row.label_url,
                "created_at": row.created_at.isoformat(),
            }
        )

    result = {}
    for row in conn.execute(select(o).where(o.c.id.in_(order_ids))).mappings():
        result[row["id"]] = {
            "id": row["id"],
            "customer_id": row["customer_id"],
            "status": row["status"],
            "placed_at": row["placed_at"].isoformat(),
            "currency": "USD",
            "subtotal_cents": row["subtotal_cents"],
            "shipping_cents": row["shipping_cents"],
            "tax_cents": row["tax_cents"],
            "total_cents": row["total_cents"],
            "shipping_address": row["shipping_address"],
            "cancelled_at": _iso(row["cancelled_at"]),
            "line_items": lines[row["id"]],
            "fulfillments": fulfillments[row["id"]],
            "refunds": refunds[row["id"]],
            "returns": returns[row["id"]],
        }
    return result


def _next_id(order_id: str, kind: str, existing: list[Json]) -> str:
    """The next id of a kind under an order: EO-100001-R1, EO-100001-R2, EO-100001-RT1."""
    return f"{order_id}-{kind}{len(existing) + 1}"


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


telemetry.setup("eastwind-mock")
app = create_app()
