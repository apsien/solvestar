"""Reads and writes for the agent: conversations, messages, the model transcript, AI
decisions, and audit events (DESIGN.md §12). Every write is committed straight away, so a
crashed turn leaves a consistent record of the steps it completed.

Messages and transcripts are stored as written until PII masking arrives (item 2.7).
"""

import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from solvestar_db.models import (
    AgentMessage,
    AIDecision,
    AuditEvent,
    Conversation,
    KBDocument,
    KBVersion,
    Message,
)

# Phase 1 runs every conversation in production mode; rollout stages arrive in item 5.1.
STAGE = "production"


class AgentStore:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]):
        self._sessions = sessions

    async def conversation(self, tenant_id: str, channel: str, external_ref: str) -> Conversation:
        """The conversation for this channel thread, created on first contact."""
        query = select(Conversation).where(
            Conversation.tenant_id == tenant_id,
            Conversation.channel == channel,
            Conversation.external_ref == external_ref,
        )
        async with self._sessions.begin() as session:
            conversation = await session.scalar(query.with_for_update())
            if conversation is None:
                conversation = Conversation(
                    id=uuid.uuid4(),
                    tenant_id=tenant_id,
                    channel=channel,
                    external_ref=external_ref,
                    status="active",
                    stage=STAGE,
                )
                session.add(conversation)
        return conversation

    async def add_message(self, conversation: Conversation, role: str, body: str) -> None:
        async with self._sessions.begin() as session:
            session.add(
                Message(
                    conversation_id=conversation.id,
                    tenant_id=conversation.tenant_id,
                    role=role,
                    body=body,
                )
            )

    async def history(self, conversation_id: uuid.UUID) -> list[tuple[str, str]]:
        """(role, body) of every message, oldest first."""
        query = (
            select(Message.role, Message.body)
            .where(Message.conversation_id == conversation_id)
            .order_by(Message.created_at, Message.id)
        )
        async with self._sessions() as session:
            return [(role, body) for role, body in await session.execute(query)]

    async def transcript(self, conversation_id: uuid.UUID) -> list[dict[str, Any]]:
        """The model transcript as Messages API messages, oldest first."""
        query = (
            select(AgentMessage.role, AgentMessage.content)
            .where(AgentMessage.conversation_id == conversation_id)
            .order_by(AgentMessage.seq)
        )
        async with self._sessions() as session:
            return [
                {"role": role, "content": content} for role, content in await session.execute(query)
            ]

    async def append_transcript(
        self, conversation: Conversation, role: str, content: list[dict[str, Any]]
    ) -> None:
        async with self._sessions.begin() as session:
            last = await session.scalar(
                select(func.max(AgentMessage.seq)).where(
                    AgentMessage.conversation_id == conversation.id
                )
            )
            session.add(
                AgentMessage(
                    conversation_id=conversation.id,
                    tenant_id=conversation.tenant_id,
                    seq=(last or 0) + 1,
                    role=role,
                    content=content,
                )
            )

    async def record_decision(
        self,
        conversation: Conversation,
        step: str,
        prompt_version: str,
        call: dict[str, Any],
        triage: dict[str, Any] | None = None,
    ) -> None:
        """One model call, from the gateway's call summary."""
        usage = call["usage"]
        async with self._sessions.begin() as session:
            session.add(
                AIDecision(
                    conversation_id=conversation.id,
                    tenant_id=conversation.tenant_id,
                    step=step,
                    route=call["route"],
                    model=call["model"],
                    call_id=uuid.UUID(call["call_id"]),
                    triage=triage,
                    prompt_version=prompt_version,
                    input_tokens=usage["input_tokens"]
                    + usage["cache_creation_input_tokens"]
                    + usage["cache_read_input_tokens"],
                    output_tokens=usage["output_tokens"],
                    cost_usd=Decimal(call["cost_usd"]),
                    latency_ms=call["latency_ms"],
                )
            )

    async def cost(self, conversation_id: uuid.UUID) -> Decimal:
        async with self._sessions() as session:
            total = await session.scalar(
                select(func.sum(AIDecision.cost_usd)).where(
                    AIDecision.conversation_id == conversation_id
                )
            )
        return total or Decimal(0)

    async def set_intent(self, conversation: Conversation, intent: str) -> None:
        async with self._sessions.begin() as session:
            await session.execute(
                update(Conversation).where(Conversation.id == conversation.id).values(intent=intent)
            )

    async def escalate(
        self, conversation: Conversation, actor: str, reason: str, summary: str
    ) -> None:
        """Hand the conversation to a person: status, audit record, and a notice message."""
        async with self._sessions.begin() as session:
            await session.execute(
                update(Conversation)
                .where(Conversation.id == conversation.id)
                .values(status="escalated")
            )
            session.add(
                AuditEvent(
                    tenant_id=conversation.tenant_id,
                    actor=actor,
                    event="conversation.escalated",
                    subject=str(conversation.id),
                    details={"reason": reason, "summary": summary},
                )
            )
            session.add(
                Message(
                    conversation_id=conversation.id,
                    tenant_id=conversation.tenant_id,
                    role="system",
                    body=f"Handed to the support team: {reason}",
                )
            )

    async def help_center_urls(self, tenant_id: str) -> set[str]:
        """URLs of the articles in the tenant's active knowledge base."""
        query = (
            select(KBDocument.url)
            .join(KBVersion, KBVersion.id == KBDocument.kb_version_id)
            .where(KBVersion.tenant_id == tenant_id, KBVersion.status == "active")
        )
        async with self._sessions() as session:
            return set(await session.scalars(query))
