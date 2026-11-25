"""SolveStar's own tables (DESIGN.md §12). Every tenant-owned row carries tenant_id.

Status-like columns are plain strings validated in application code, so adding a value
does not need a migration.
"""

import json
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    Computed,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    LargeBinary,
    MetaData,
    Numeric,
    String,
    TypeDecorator,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from solvestar_pii import crypto

# Must match the dimensions of the gateway's embed route (config/gateway/routes.yaml).
EMBEDDING_DIMENSIONS = 1024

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


class EncryptedJSON(TypeDecorator[Any]):
    """JSON stored encrypted with the PII key (solvestar_pii.crypto, DESIGN.md §15). Values
    written before item 2.7 part B are plain JSON, and are read as they are."""

    impl = LargeBinary
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> bytes | None:
        return None if value is None else crypto.encrypt_json(value)

    def process_result_value(self, value: bytes | None, dialect: Dialect) -> Any:
        if value is None:
            return None
        if value[:1] in (b"[", b"{"):  # plain JSON, from before encryption
            return json.loads(value)
        return crypto.decrypt_json(value)


class Tenant(Base):
    __tablename__ = "tenants"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    name: Mapped[str]
    config_version: Mapped[int]
    status: Mapped[str] = mapped_column(server_default="active")
    created_at: Mapped[datetime] = _created_at()
    # The chat widget's look, set by the store's admins in the console (item 2.6).
    widget_color: Mapped[str | None]  # "#rrggbb"
    widget_logo_url: Mapped[str | None]


class PolicyVersion(Base):
    """A version of a tenant's policy saved in the console (DESIGN.md §8, item 2.6), as the
    YAML an admin wrote. The policy in use is the highest version here or in the tenant's
    policy.yaml."""

    __tablename__ = "policies"
    __table_args__ = (UniqueConstraint("tenant_id", "version"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[str] = _tenant_fk()
    version: Mapped[int]
    source: Mapped[str]
    created_by: Mapped[str]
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
        # One open conversation per channel thread: after one is closed, the thread's next
        # message starts a new conversation (DESIGN.md §11).
        Index(
            "uq_conversations_open_thread",
            "tenant_id",
            "channel",
            "external_ref",
            unique=True,
            postgresql_where=text("closed_at IS NULL"),
        ),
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
    # The ticket created at escalation, or when the AI resolved the conversation.
    helpdesk_ticket_id: Mapped[str | None]
    started_at: Mapped[datetime] = _created_at()
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Shadow mode (item 5.1): set on the hidden twin in which the AI works a shadowed
    # conversation, to the real one. The twin holds the AI's own state (its verifications,
    # codes, transcript, and costs), apart from the real conversation, and is never listed.
    shadow_of: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("conversations.id"), index=True)


class Message(Base):
    __tablename__ = "messages"

    id: Mapped[uuid.UUID] = _uuid_pk()
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("conversations.id"), index=True)
    tenant_id: Mapped[str] = _tenant_fk()
    role: Mapped[str]
    # Prohibited data removed, and emails and phone numbers as placeholders ([EMAIL_1]) whose
    # values are in pii_tokens, encrypted (DESIGN.md §15). Read with the values restored.
    body: Mapped[str]
    pii_tokens: Mapped[dict[str, str] | None] = mapped_column(EncryptedJSON)
    created_at: Mapped[datetime] = _created_at()
    trace_id: Mapped[str | None]


class Email(Base):
    """An email in a conversation's thread (DESIGN.md §4.3), one row per Message-ID per
    tenant, so a repeated delivery is stored once: the customer's (inbound) and the store's
    replies (outbound, item 3.2). Its text is also the conversation's message; this keeps
    what threading and sending need. The raw email isn't kept (in AWS it stays in S3).
    """

    __tablename__ = "email_messages"
    __table_args__ = (UniqueConstraint("tenant_id", "message_id"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[str] = _tenant_fk()
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("conversations.id"), index=True)
    direction: Mapped[str]  # inbound, outbound
    message_id: Mapped[str]
    # The Message-ID of the thread's first email: the conversation's external_ref.
    thread_id: Mapped[str]
    in_reply_to: Mapped[str | None]
    references: Mapped[list[str]] = mapped_column(JSONB, server_default="[]")
    subject: Mapped[str]
    # {"address": …, "name": …}, encrypted: personal data (§15). An outbound email's
    # sender is the store's support address; its recipient, the customer.
    sender: Mapped[dict[str, str]] = mapped_column(EncryptedJSON)
    recipient: Mapped[dict[str, str] | None] = mapped_column(EncryptedJSON)
    # The text: inbound, what the customer wrote (quoted in the reply); outbound, what's
    # sent. Encrypted, as JSON text. Empty for inbound emails stored before item 3.2.
    body: Mapped[str | None] = mapped_column(EncryptedJSON)
    # Inbound: the sender passed SPF and DKIM, as the delivery reported (item 3.2 part B);
    # None for emails stored before.
    authenticated: Mapped[bool | None]
    # Inbound: the kinds of prohibited data removed from it, for the reply's notice.
    removed: Mapped[list[str]] = mapped_column(JSONB, server_default="[]")
    attachments: Mapped[list[str]] = mapped_column(JSONB, server_default="[]")  # file names
    # Inbound: the trace it arrived in (W3C traceparent), which answering it continues.
    trace_context: Mapped[dict[str, str] | None] = mapped_column(JSONB)
    received_at: Mapped[datetime] = _created_at()  # outbound: when it was written
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # inbound
    # Outbound: pending until sent, then sent; failed when sending gave up.
    status: Mapped[str | None]
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class OrderVerification(Base):
    """Proof, in one conversation, that the customer placed an order (order number and the
    order's email matched; DESIGN.md §14.2). Order tools check it in code. It never carries
    over to another conversation. Account-level verification is in `verifications`.
    """

    __tablename__ = "order_verifications"
    __table_args__ = (UniqueConstraint("conversation_id", "order_id"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("conversations.id"))
    tenant_id: Mapped[str] = _tenant_fk()
    order_id: Mapped[str]
    verified_at: Mapped[datetime] = _created_at()


class Verification(Base):
    """A one-time code sent in a conversation, for account-level verification (DESIGN.md
    §14.2). Only the latest code in a conversation counts. The code itself is never stored,
    only its hash; the email it went to is stored as a hash too, for the per-address limit.
    `external_customer_id` is empty when the email is not on any account: no code is sent
    then, but the row exists so the conversation behaves exactly as if one had been.
    """

    __tablename__ = "verifications"
    __table_args__ = (
        Index(
            "ix_verifications_tenant_id_target_hash_created_at",
            "tenant_id",
            "target_hash",
            "created_at",
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("conversations.id"), index=True)
    tenant_id: Mapped[str] = _tenant_fk()
    method: Mapped[str]  # email_code
    target_hash: Mapped[str]  # hash of the normalized email address
    external_customer_id: Mapped[str | None]
    code_hash: Mapped[str]
    status: Mapped[str]  # pending, verified, expired, locked
    attempts: Mapped[int] = mapped_column(server_default="0")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created_at()


class Action(Base):
    """A change to the tenant's systems the agent asked for, one row per idempotency key
    (DESIGN.md §9): the latest attempt's policy decision, mode, and outcome. Every attempt
    also writes an audit event. Arguments are encrypted, since they can hold an address.
    """

    __tablename__ = "actions"

    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[str] = _tenant_fk()
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("conversations.id"), index=True)
    tool: Mapped[str]
    order_id: Mapped[str]
    args: Mapped[dict[str, Any]] = mapped_column(EncryptedJSON)
    idempotency_key: Mapped[str] = mapped_column(unique=True)
    # succeeded, denied, pending_approval, rejected (by the system), failed (no answer, so
    # the outcome is unknown), handed_over (dry run)
    status: Mapped[str]
    mode: Mapped[str]  # live, dry_run
    policy_outcome: Mapped[str | None]  # allow, require_approval, deny; None if not reached
    rule_ids: Mapped[list[str]] = mapped_column(JSONB, server_default="[]")
    policy_version: Mapped[int | None]
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)  # what the system returned
    error_code: Mapped[str | None]  # the system's refusal code, or why it wasn't attempted
    attempts: Mapped[int] = mapped_column(server_default="0")  # calls to the system
    approved_by: Mapped[str | None]  # who approved it, for an action that needed approval
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class Approval(Base):
    """A person's decision on an action the policy sends for approval (DESIGN.md §9, §11),
    one per action. Its ApprovalWorkflow waits for the decision, makes the change if it's
    approved, and tells the customer."""

    __tablename__ = "approvals"

    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[str] = _tenant_fk()
    action_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("actions.id"), unique=True)
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("conversations.id"), index=True)
    workflow_id: Mapped[str]
    # pending; approved, rejected (by a person); expired (no decision in time);
    # not_started (the workflow couldn't be started, so it was handed to the team)
    status: Mapped[str]
    decided_by: Mapped[str | None]
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    note: Mapped[str | None]
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # What the customer was told of the outcome, and when the model was told it (with the
    # customer's next message, since its transcript can't take a turn of its own).
    outcome_message: Mapped[str | None]
    model_told_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created_at()


class AgentMessage(Base):
    """The resolution model's transcript, one row per model turn (DESIGN.md §5.2).

    Content blocks are stored exactly as sent and received (text, tool use, tool results,
    thinking with signatures) and only ever appended: the model checks that earlier turns
    are unchanged when thinking blocks are replayed, and an edited history also loses the
    prompt cache. `messages` holds what the customer saw; this holds what the model saw.
    Encrypted as a whole (DESIGN.md §15): placeholders would change what's replayed.
    """

    __tablename__ = "agent_messages"
    __table_args__ = (UniqueConstraint("conversation_id", "seq"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("conversations.id"))
    tenant_id: Mapped[str] = _tenant_fk()
    seq: Mapped[int]
    role: Mapped[str]  # user, assistant
    content: Mapped[list[dict[str, Any]]] = mapped_column(EncryptedJSON)
    created_at: Mapped[datetime] = _created_at()


class AIDecision(Base):
    __tablename__ = "ai_decisions"

    id: Mapped[uuid.UUID] = _uuid_pk()
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("conversations.id"), index=True)
    tenant_id: Mapped[str] = _tenant_fk()
    step: Mapped[str]
    route: Mapped[str]
    model: Mapped[str]
    # The gateway's call id, which is the call's metering.id. No foreign key: the gateway
    # writes metering rows on its own schedule.
    call_id: Mapped[uuid.UUID | None]
    triage: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    prompt_version: Mapped[str]
    input_tokens: Mapped[int]
    output_tokens: Mapped[int]
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6))
    latency_ms: Mapped[int]
    created_at: Mapped[datetime] = _created_at()
    trace_id: Mapped[str | None]


class RolloutStage(Base):
    """A store's rollout stage (DESIGN.md §10, item 5.1): for one intent, or `*` for the
    store's default. off: the AI doesn't answer; shadow: it works the conversation without
    delivering anything, while a person answers; production: it answers."""

    __tablename__ = "rollout_stages"

    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), primary_key=True)
    intent: Mapped[str] = mapped_column(primary_key=True)
    stage: Mapped[str]
    updated_by: Mapped[str]
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class ShadowMessage(Base):
    """What the AI would have replied to a customer's message in a shadowed conversation
    (item 5.1), never delivered."""

    __tablename__ = "shadow_messages"

    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[str] = _tenant_fk()
    # The real conversation, and the customer's message this answers.
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("conversations.id"), index=True)
    message_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("messages.id"), unique=True)
    body: Mapped[str]
    pii_tokens: Mapped[dict[str, str] | None] = mapped_column(EncryptedJSON)
    # It would have handed the conversation to a person, and why.
    handed_over: Mapped[bool]
    handover_reason: Mapped[str | None]
    created_at: Mapped[datetime] = _created_at()
    trace_id: Mapped[str | None]


class ShadowAction(Base):
    """An action the AI would have taken in a shadowed conversation (item 5.1), checked
    against verification and the policy as live, then not carried out."""

    __tablename__ = "shadow_actions"

    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[str] = _tenant_fk()
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("conversations.id"), index=True)
    # The reply it was part of; None until the turn's reply is recorded.
    shadow_message_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("shadow_messages.id"), index=True
    )
    tool: Mapped[str]
    order_id: Mapped[str]
    args: Mapped[dict[str, Any]] = mapped_column(EncryptedJSON)
    policy_outcome: Mapped[str]  # allow, require_approval, deny
    rule_ids: Mapped[list[str]] = mapped_column(JSONB, server_default="[]")
    policy_version: Mapped[int]
    created_at: Mapped[datetime] = _created_at()


class ShadowOutcome(Base):
    """A finished shadowed conversation (item 5.1): what the staff member did, what the AI
    would have done, and where they agreed, compared when it was finished (agreement.py).
    Finished again (the customer wrote again), the row is replaced."""

    __tablename__ = "shadow_outcomes"

    conversation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("conversations.id"), primary_key=True
    )
    tenant_id: Mapped[str] = _tenant_fk()
    # The staff member's: an intent, and none, a write tool, or handed_on.
    intent: Mapped[str]
    action: Mapped[str]
    order_id: Mapped[str | None]
    amount: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    finished_by: Mapped[str]
    finished_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    # The AI's: its intent, its last would-be action the policy didn't deny (none if no
    # such action), and whether it handed the conversation over.
    ai_intent: Mapped[str | None]
    ai_action: Mapped[str]
    ai_order_id: Mapped[str | None]
    ai_amount: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    ai_handed_over: Mapped[bool]
    intent_agrees: Mapped[bool]
    action_agrees: Mapped[bool]
    handover_agrees: Mapped[bool]
    agrees: Mapped[bool]  # all three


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


class KBVersion(Base):
    """One build of a tenant's knowledge base (DESIGN.md §7.1).

    Built as `building`, then switched to `active` in one transaction; the previous active
    version becomes `retired`. A build that fails is marked `failed` and never served.
    """

    __tablename__ = "kb_versions"
    __table_args__ = (
        UniqueConstraint("tenant_id", "version"),
        Index(
            "uq_kb_versions_tenant_id_active",
            "tenant_id",
            unique=True,
            postgresql_where=text("status = 'active'"),
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"))
    version: Mapped[int]
    status: Mapped[str]
    embedding_model: Mapped[str | None]  # set when the build finishes
    document_count: Mapped[int] = mapped_column(server_default="0")
    chunk_count: Mapped[int] = mapped_column(server_default="0")
    error: Mapped[str | None]
    created_at: Mapped[datetime] = _created_at()
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class KBDocument(Base):
    """A source article as ingested into one KB version."""

    __tablename__ = "kb_documents"
    __table_args__ = (UniqueConstraint("kb_version_id", "external_ref"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[str] = _tenant_fk()
    kb_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("kb_versions.id", ondelete="CASCADE")
    )
    external_ref: Mapped[str]  # the article's id in the source system
    title: Mapped[str]
    url: Mapped[str]
    category: Mapped[str | None]
    source_updated: Mapped[date | None]
    content_hash: Mapped[str]
    created_at: Mapped[datetime] = _created_at()


class KBChunk(Base):
    """A section of a document, with its search context, embedding, and keyword index."""

    __tablename__ = "kb_chunks"
    __table_args__ = (
        Index("ix_kb_chunks_tenant_id_kb_version_id", "tenant_id", "kb_version_id"),
        Index(
            "ix_kb_chunks_embedding",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
        Index("ix_kb_chunks_tsv", "tsv", postgresql_using="gin"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"))
    kb_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("kb_versions.id", ondelete="CASCADE")
    )
    document_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("kb_documents.id", ondelete="CASCADE"), index=True
    )
    ordinal: Mapped[int]
    heading_path: Mapped[str]  # e.g. "Return policy > Return shipping"
    text: Mapped[str]
    context: Mapped[str]  # LLM-written sentence placing the chunk within its document
    token_count: Mapped[int]
    embedding: Mapped[list[float]] = mapped_column(Vector(EMBEDDING_DIMENSIONS))
    # Keyword index: headings weigh most, then the context, then the text.
    tsv: Mapped[str] = mapped_column(
        TSVECTOR,
        Computed(
            "setweight(to_tsvector('english', heading_path), 'A') || "
            "setweight(to_tsvector('english', context), 'B') || "
            "setweight(to_tsvector('english', text), 'C')",
            persisted=True,
        ),
    )


class ContentGap(Base):
    """A knowledge-base search that found nothing relevant (DESIGN.md §7.3)."""

    __tablename__ = "content_gaps"
    __table_args__ = (Index("ix_content_gaps_tenant_id_created_at", "tenant_id", "created_at"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"))
    query: Mapped[str]  # the model's search, with emails and phone numbers masked (§15)
    kb_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("kb_versions.id", ondelete="SET NULL")
    )
    best_score: Mapped[float | None]
    conversation_id: Mapped[uuid.UUID | None]  # no foreign key, as for metering
    created_at: Mapped[datetime] = _created_at()
