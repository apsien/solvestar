"""Mock Eastwind Commerce API: the HTTP interface SolveStar's Eastwind adapter calls.

Its JSON shape is deliberately Eastwind's own (integer cents, `line_items`,
`fulfillments`), not SolveStar's domain model; mapping between the two is the
adapter's job, as it would be with a real customer system.
"""

import asyncio
import random
import smtplib
from collections import defaultdict
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import Engine, create_engine, func, select

from eastwind_mock import schema
from eastwind_mock.mail import Mailer, verification_email
from eastwind_mock.settings import Settings

Json = dict[str, Any]

HELP_CENTER_DIR = Path(__file__).parents[2] / "content" / "help-center"


class NewTicket(BaseModel):
    subject: str = Field(min_length=1)
    body: str = Field(min_length=1)
    requester_email: str | None = None
    tags: list[str] = []


class NewComment(BaseModel):
    author: str = Field(min_length=1)
    body: str = Field(min_length=1)


class VerificationCode(BaseModel):
    customer_id: str = Field(min_length=1)
    code: str = Field(pattern=r"^\d{6}$")
    expires_at: datetime


def create_app(settings: Settings | None = None, engine: Engine | None = None) -> FastAPI:
    settings = settings or Settings()
    engine = engine or create_engine(settings.database_url, pool_pre_ping=True)
    app = FastAPI(title="Eastwind Commerce API (mock)")
    mailer = Mailer(settings.smtp_host, settings.smtp_port)
    app.state.mailer = mailer  # its `sent` list, for evals and tests

    @app.middleware("http")
    async def inject_faults(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if request.url.path != "/healthz":
            if settings.fault_latency_ms:
                await asyncio.sleep(settings.fault_latency_ms / 1000)
            if random.random() < settings.fault_error_rate:
                return JSONResponse({"error": "injected fault"}, status_code=503)
        return await call_next(request)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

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
    def add_comment(store: str, ticket_id: int, comment: NewComment) -> Json:
        with engine.begin() as conn:
            _ticket(conn, store, ticket_id)  # 404 if it is not this store's ticket
            conn.execute(
                schema.ticket_comments.insert().values(
                    ticket_id=ticket_id, created_at=datetime.now(UTC), **comment.model_dump()
                )
            )
            return _ticket(conn, store, ticket_id)

    @app.post("/stores/{store}/notifications/verification-code", status_code=202)
    def send_verification_code(store: str, request: VerificationCode) -> Json:
        """Emails a one-time code to the customer's address on file, with the store's
        template. 404 if the customer isn't this store's; 502 if the email can't be sent."""
        query = select(schema.customers).where(
            schema.customers.c.store == store, schema.customers.c.id == request.customer_id
        )
        with engine.connect() as conn:
            row = conn.execute(query).mappings().first()
        if row is None:
            raise HTTPException(404, "customer not found")
        message = verification_email(
            store,
            row["email"],
            row["first_name"],
            request.code,
            request.expires_at,
            datetime.now(UTC),
        )
        try:
            mailer.send(message)
        except (OSError, smtplib.SMTPException) as exc:
            raise HTTPException(502, "email could not be sent") from exc
        return {"status": "sent"}

    @app.get("/stores/{store}/helpdesk/tickets/{ticket_id}")
    def get_ticket(store: str, ticket_id: int) -> Json:
        with engine.connect() as conn:
            return _ticket(conn, store, ticket_id)

    return app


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
    f, te, r = schema.fulfillments, schema.tracking_events, schema.refunds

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
        }
    return result


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


app = create_app()
