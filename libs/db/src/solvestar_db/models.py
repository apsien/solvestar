"""SolveStar's own tables (DESIGN.md §12). Every tenant-owned row carries tenant_id.

Status-like columns are plain strings validated in application code, so adding a value
does not need a migration.
"""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    LargeBinary,
    MetaData,
    Numeric,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


def _uuid_pk() -> Mapped[uuid.UUID]:
    return mapped_column(primary_key=True, default=uuid.uuid4)


def _tenant_fk() -> Mapped[str]:
    return mapped_column(ForeignKey("tenants.id"), index=True)


def _created_at() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), server_default=func.now())


class Tenant(Base):
    __tablename__ = "tenants"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    name: Mapped[str]
    config_version: Mapped[int]
    status: Mapped[str] = mapped_column(server_default="active")
    created_at: Mapped[datetime] = _created_at()


class CustomerRef(Base):
    """Pointer to a customer in the tenant's own systems; no profile data is copied here."""

    __tablename__ = "customers_ref"
    __table_args__ = (UniqueConstraint("tenant_id", "external_customer_id"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[str] = _tenant_fk()
    external_customer_id: Mapped[str]
    email_hash: Mapped[str | None] = mapped_column(index=True)
    verification_state: Mapped[str] = mapped_column(server_default="none")
    created_at: Mapped[datetime] = _created_at()


class Conversation(Base):
    __tablename__ = "conversations"
    __table_args__ = (
        Index("ix_conversations_tenant_id_status", "tenant_id", "status"),
        UniqueConstraint("tenant_id", "channel", "external_ref"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[str] = _tenant_fk()
    channel: Mapped[str]
    # Channel thread id (chat session id, email thread id).
    external_ref: Mapped[str | None]
    customer_ref_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("customers_ref.id"), index=True
    )
    status: Mapped[str]
    intent: Mapped[str | None]
    stage: Mapped[str]
    assigned_to: Mapped[str | None]
    started_at: Mapped[datetime] = _created_at()
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Message(Base):
    __tablename__ = "messages"

    id: Mapped[uuid.UUID] = _uuid_pk()
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("conversations.id"), index=True)
    tenant_id: Mapped[str] = _tenant_fk()
    role: Mapped[str]
    body: Mapped[str]  # PII-masked once masking is enabled (DESIGN.md §15)
    pii_tokens: Mapped[bytes | None] = mapped_column(LargeBinary)  # encrypted placeholder map
    created_at: Mapped[datetime] = _created_at()
    trace_id: Mapped[str | None]


class AIDecision(Base):
    __tablename__ = "ai_decisions"

    id: Mapped[uuid.UUID] = _uuid_pk()
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("conversations.id"), index=True)
    tenant_id: Mapped[str] = _tenant_fk()
    step: Mapped[str]
    route: Mapped[str]
    model: Mapped[str]
    triage: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    prompt_version: Mapped[str]
    input_tokens: Mapped[int]
    output_tokens: Mapped[int]
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6))
    latency_ms: Mapped[int]
    created_at: Mapped[datetime] = _created_at()
    trace_id: Mapped[str | None]


class AuditEvent(Base):
    """Append-only; the migration installs a trigger rejecting UPDATE and DELETE."""

    __tablename__ = "audit_events"
    __table_args__ = (Index("ix_audit_events_tenant_id_created_at", "tenant_id", "created_at"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"))
    actor: Mapped[str]
    event: Mapped[str]
    subject: Mapped[str | None]
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default="{}")
    trace_id: Mapped[str | None]
    created_at: Mapped[datetime] = _created_at()


class Metering(Base):
    """One row per LLM gateway call, written by the gateway (DESIGN.md §6.6).

    Records the model that finally answered (or the last one tried), every attempt along
    the way, and the tokens and cost billed. conversation_id has no foreign key: the
    gateway also serves calls outside conversations (evals, ingestion) and must not depend
    on the api's write order.
    """

    __tablename__ = "metering"
    __table_args__ = (Index("ix_metering_tenant_id_created_at", "tenant_id", "created_at"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"))
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(index=True)
    route: Mapped[str]
    platform: Mapped[str]
    model: Mapped[str]
    outcome: Mapped[str]
    attempts: Mapped[int]
    fallback_path: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, server_default="[]")
    input_tokens: Mapped[int]
    output_tokens: Mapped[int]
    cache_creation_input_tokens: Mapped[int]
    cache_read_input_tokens: Mapped[int]
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6))
    latency_ms: Mapped[int]
    ttft_ms: Mapped[int | None]
    provider_request_id: Mapped[str | None]
    trace_id: Mapped[str | None]
    created_at: Mapped[datetime] = _created_at()
