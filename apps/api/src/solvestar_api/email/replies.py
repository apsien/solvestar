"""Answering email (DESIGN.md §4.3, item 3.2): the steps the conversation's workflow runs
as activities, one email at a time, in the order they arrived.

- answer: the agent's turn on the customer's email, as in chat but not streamed; its reply
  becomes an email waiting to be sent, threaded on the customer's. A notice comes first if
  prohibited data was removed from the email. No reply if a person has the conversation.
- send: the reply rendered and handed to the EmailSender. The workflow retries it while
  that fails, for up to a day, with the same Message-ID.
- answer_failed, send_failed: the turn kept failing, or the email couldn't be sent: the
  conversation goes to the support team.

Replies a person writes in the console become emails waiting to be sent in the same way.
"""

import logging
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, cast

import solvestar_telemetry as telemetry
from solvestar_api.agent.agent import AgentEvent, TurnDone, removed_notice
from solvestar_api.agent.store import AgentStore, AlreadyAnswered
from solvestar_api.email.render import render_reply
from solvestar_api.tenants.config import TenantConfig
from solvestar_db.models import Conversation, Email
from solvestar_domain.channels import InboundMessage
from solvestar_domain.ports import EmailSender
from solvestar_pii.prohibited import Kind
from solvestar_telemetry import METER, TRACER

logger = logging.getLogger(__name__)
# From an email's arrival to its answer: the reply written, or the email handed to the team
# or waiting for an approval (the email SLO, p95 < 5 min; Project Plan §3.3).
_ANSWER_LATENCY = METER.create_histogram(
    "email.answer.latency",
    unit="s",
    explicit_bucket_boundaries_advisory=[10, 30, 60, 120, 300, 600, 1800, 3600],
)

NOT_ANSWERED = "The AI couldn't answer an email in this conversation."
NOT_SENT = "The reply email couldn't be sent for a day."


@dataclass
class EmailWork:
    kind: Literal["answer", "send", "none"]
    email_id: str = ""


class EmailSteps:
    def __init__(
        self,
        store: AgentStore,
        tenants: dict[str, TenantConfig],
        sender: EmailSender,
        handle_message: Callable[[InboundMessage], AsyncIterator[AgentEvent]],
        hand_over: Callable[[Conversation, str, str, str], Awaitable[str | None]],
    ):
        self._store = store
        self._tenants = tenants
        self._sender = sender
        self._handle_message = handle_message
        self._hand_over = hand_over

    async def next_work(self, conversation_id: str) -> EmailWork:
        work = await self._store.email_work(uuid.UUID(conversation_id))
        if work is None:
            return EmailWork("none")
        kind, email_id = work
        return EmailWork(kind, str(email_id))  # type: ignore[arg-type]

    async def answer(self, email_id: str) -> None:
        email = await self._store.email(uuid.UUID(email_id))
        if email.answered_at is not None:
            return
        # In the trace the email arrived in, so one trace follows it from the endpoint.
        with TRACER.start_as_current_span(
            "email.answer", context=telemetry.continued(email.trace_context)
        ):
            await self._answer(email)
        waited = (datetime.now(UTC) - email.received_at).total_seconds()
        _ANSWER_LATENCY.record(waited, {"tenant": email.tenant_id})

    async def _answer(self, email: Email) -> None:
        conversation = await self._store.get(email.conversation_id)
        kinds = frozenset(cast(list[Kind], email.removed))
        notice = removed_notice(kinds, "email") if kinds else None
        # The model sees who wrote: it verifies with that address (DESIGN.md §14.2).
        sender = email.sender
        named = (
            f"{sender['name']} <{sender['address']}>" if sender.get("name") else sender["address"]
        )
        message = InboundMessage(
            tenant_id=conversation.tenant_id,
            channel="email",
            conversation_ref=conversation.external_ref,
            text=f"From: {named}\n\n{email.body or ''}",
            recorded=True,
        )
        events = [event async for event in self._handle_message(message)]
        done = events[-1]
        assert isinstance(done, TurnDone)
        if not done.text:  # a person has the conversation: they answer
            await self._store.mark_answered(email.id)
            return
        if notice:
            await self._store.add_message(conversation, "assistant", notice)
        body = f"{notice}\n\n{done.text}" if notice else done.text
        try:
            await self._store.add_reply_email(
                conversation, email, body, store_address(self._tenants, conversation), True
            )
        except AlreadyAnswered:
            logger.warning("Email %s was answered twice; the first reply is sent", email.id)

    async def send(self, email_id: str) -> None:
        """Raises UpstreamError if the email can't be handed over (the workflow retries)."""
        email = await self._store.email(uuid.UUID(email_id))
        if email.status != "pending":
            return
        quoted = await self._store.email_by_message_id(email.in_reply_to or "")
        tenant = self._tenants[email.tenant_id]
        with TRACER.start_as_current_span(
            "email.send", context=telemetry.continued(quoted.trace_context if quoted else None)
        ):
            await self._send(email, quoted, tenant)
        await self._store.email_sent(email.id)

    async def _send(self, email: Email, quoted: Email | None, tenant: TenantConfig) -> None:
        assert email.recipient is not None
        await self._sender.send(
            render_reply(
                message_id=email.message_id,
                subject=email.subject,
                sender=email.sender,
                recipient=email.recipient,
                in_reply_to=email.in_reply_to or "",
                references=email.references,
                body=email.body or "",
                store_name=tenant.name,
                quoted=quoted.body if quoted else None,
                quoted_at=quoted.received_at if quoted else None,
            )
        )

    async def answer_failed(self, email_id: str) -> None:
        email = await self._store.email(uuid.UUID(email_id))
        await self._store.mark_answered(email.id)
        await self._to_the_team(email.conversation_id, NOT_ANSWERED)

    async def send_failed(self, email_id: str) -> None:
        email = await self._store.email(uuid.UUID(email_id))
        await self._store.email_failed(email)
        await self._to_the_team(email.conversation_id, NOT_SENT)

    async def _to_the_team(self, conversation_id: uuid.UUID, reason: str) -> None:
        conversation = await self._store.get(conversation_id)
        if conversation.status == "escalated":
            return
        summary = f"{reason} Reply to the customer from the helpdesk; the conversation is below."
        await self._hand_over(conversation, "system", reason, summary)


async def queue_reply(
    store: AgentStore, tenants: dict[str, TenantConfig], conversation: Conversation, text: str
) -> uuid.UUID | None:
    """A person's reply in the console, to the customer's latest email: waits to be sent
    (the conversation's workflow sends it). None if there's no email to reply to."""
    latest = await store.latest_inbound_email(conversation.id)
    if latest is None:
        return None
    return await store.add_reply_email(
        conversation, latest, text, store_address(tenants, conversation), answered=False
    )


def store_address(tenants: dict[str, TenantConfig], conversation: Conversation) -> dict[str, str]:
    tenant = tenants[conversation.tenant_id]
    assert tenant.email is not None, f"{tenant.id} has no email address"
    return {"address": tenant.email.address, "name": tenant.name}
