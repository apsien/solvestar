"""Reads and writes for the agent: conversations, messages, the model transcript, AI
decisions, and audit events (DESIGN.md §12). Every write is committed straight away, so a
crashed turn leaves a consistent record of the steps it completed.

The caller sets the tenant scope (solvestar_db.scope); every query sees only that tenant's
rows. `tenant_of` and `pending_approvals` look across tenants on purpose.

Messages reach the store with prohibited data already removed (the agent's turn, item 2.7).
Emails and phone numbers in them are stored as placeholders, with the values encrypted
(Message.pii_tokens), and are restored when read; in audit details they're masked for good
(DESIGN.md §15).
"""

import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from email.utils import make_msgid
from typing import Any

from sqlalchemy import String, cast, delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from solvestar_db.models import (
    Action,
    AgentMessage,
    AIDecision,
    Approval,
    AuditEvent,
    Conversation,
    CustomerRef,
    Email,
    KBDocument,
    KBVersion,
    Message,
    OrderVerification,
    ShadowAction,
    ShadowMessage,
    ShadowOutcome,
    Verification,
)
from solvestar_db.scope import system_scope
from solvestar_pii.personal import mask, restore, tokenize

# A conversation starts in production; its stage changes when its intent's rollout stage
# sends it to the team (item 5.1).
STAGE = "production"
# The ids of shadow mode's twins (Conversation.shadow_of), as audit subjects: counts across
# conversations leave the AI's shadow attempts out, so they never lock a real customer out.
_TWIN_SUBJECTS = select(cast(Conversation.id, String)).where(Conversation.shadow_of.is_not(None))
_TWINS = select(Conversation.id).where(Conversation.shadow_of.is_not(None))


class AlreadyAnswered(Exception):
    """The inbound email already has its reply (a retried step)."""

    def __init__(self, email_id: uuid.UUID):
        super().__init__(f"Email {email_id} is already answered")


class AgentStore:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]):
        self._sessions = sessions

    @property
    def sessions(self) -> async_sessionmaker[AsyncSession]:
        return self._sessions

    async def conversation(self, tenant_id: str, channel: str, external_ref: str) -> Conversation:
        """The thread's open conversation, created on first contact and after the last one
        was closed. Two first contacts at the same moment (an email delivered twice) get the
        same one: the second finds the conversation the first created."""
        query = select(Conversation).where(
            Conversation.tenant_id == tenant_id,
            Conversation.channel == channel,
            Conversation.external_ref == external_ref,
            Conversation.closed_at.is_(None),
        )
        try:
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
        except IntegrityError:  # created meanwhile (uq_conversations_open_thread)
            async with self._sessions() as session:
                conversation = await session.scalar(query)
            assert conversation is not None
        return conversation

    async def find(self, tenant_id: str, channel: str, external_ref: str) -> Conversation | None:
        """The thread's open conversation, if any."""
        query = select(Conversation).where(
            Conversation.tenant_id == tenant_id,
            Conversation.channel == channel,
            Conversation.external_ref == external_ref,
            Conversation.closed_at.is_(None),
        )
        async with self._sessions() as session:
            return await session.scalar(query)

    async def with_ticket(self, ticket_id: str) -> Conversation | None:
        """The latest conversation with this helpdesk ticket, if any."""
        query = (
            select(Conversation)
            .where(Conversation.helpdesk_ticket_id == ticket_id)
            .order_by(Conversation.started_at.desc())
            .limit(1)
        )
        async with self._sessions() as session:
            return await session.scalar(query)

    async def get(self, conversation_id: uuid.UUID) -> Conversation:
        """Raises LookupError if there's none in the tenant's scope."""
        async with self._sessions() as session:
            conversation = await session.get(Conversation, conversation_id)
        if conversation is None:
            raise LookupError(f"No conversation {conversation_id}")
        return conversation

    async def add_message(self, conversation: Conversation, role: str, body: str) -> None:
        async with self._sessions.begin() as session:
            session.add(_message(conversation.id, conversation.tenant_id, role, body))

    async def email_thread(self, message_ids: list[str]) -> str | None:
        """The thread of the first of these emails SolveStar has, if any."""
        query = select(Email.message_id, Email.thread_id).where(Email.message_id.in_(message_ids))
        async with self._sessions() as session:
            threads = {message_id: thread for message_id, thread in await session.execute(query)}
        return next((threads[i] for i in message_ids if i in threads), None)

    async def email_known(self, message_id: str) -> uuid.UUID | None:
        """The conversation of the email with this Message-ID, if SolveStar has it."""
        query = select(Email.conversation_id).where(Email.message_id == message_id)
        async with self._sessions() as session:
            return await session.scalar(query)

    async def add_email(
        self, conversation: Conversation, fields: dict[str, Any], body: str, removed: list[str]
    ) -> bool:
        """Records an inbound email (`fields` are Email columns) and its text as the
        customer's message, once per Message-ID: False if it was already recorded, by a
        delivery before or at the same time. `removed`: the kinds of prohibited data taken
        out of the text, audited."""
        async with self._sessions.begin() as session:
            recorded = await session.scalar(
                insert(Email)
                .values(
                    id=uuid.uuid4(),
                    tenant_id=conversation.tenant_id,
                    conversation_id=conversation.id,
                    direction="inbound",
                    **fields,
                )
                .on_conflict_do_nothing(index_elements=["tenant_id", "message_id"])
                .returning(Email.id)
            )
            if recorded is None:
                return False
            session.add(_message(conversation.id, conversation.tenant_id, "customer", body))
            if removed:
                session.add(_audit(conversation, "system", "pii.removed", {"kinds": removed}))
        return True

    async def email_work(self, conversation_id: uuid.UUID) -> tuple[str, uuid.UUID] | None:
        """The conversation's next email to deal with: ("send", id) for a reply not sent yet,
        else ("answer", id) for the oldest inbound email not answered yet; None if neither."""
        unsent = (
            select(Email.id)
            .where(Email.conversation_id == conversation_id, Email.status == "pending")
            .order_by(Email.received_at)
            .limit(1)
        )
        unanswered = (
            select(Email.id)
            .where(
                Email.conversation_id == conversation_id,
                Email.direction == "inbound",
                Email.answered_at.is_(None),
            )
            .order_by(Email.received_at)
            .limit(1)
        )
        async with self._sessions() as session:
            if (email_id := await session.scalar(unsent)) is not None:
                return "send", email_id
            if (email_id := await session.scalar(unanswered)) is not None:
                return "answer", email_id
        return None

    async def email(self, email_id: uuid.UUID) -> Email:
        async with self._sessions() as session:
            email = await session.get(Email, email_id)
        if email is None:
            raise LookupError(f"No email {email_id}")
        return email

    async def email_by_message_id(self, message_id: str) -> Email | None:
        async with self._sessions() as session:
            return await session.scalar(select(Email).where(Email.message_id == message_id))

    async def latest_inbound_email(self, conversation_id: uuid.UUID) -> Email | None:
        query = (
            select(Email)
            .where(Email.conversation_id == conversation_id, Email.direction == "inbound")
            .order_by(Email.received_at.desc())
            .limit(1)
        )
        async with self._sessions() as session:
            return await session.scalar(query)

    async def add_reply_email(
        self,
        conversation: Conversation,
        replying_to: Email,
        body: str,
        sender: dict[str, str],
        answered: bool,
    ) -> uuid.UUID:
        """A reply to `replying_to` in its thread, waiting to be sent: the email the store
        sends, from `sender` (its support address). `answered`: it answers that email, which
        is marked answered with it, once."""
        email_id = uuid.uuid4()
        subject = replying_to.subject
        if not subject.lower().startswith("re:"):
            subject = f"Re: {subject}".strip()
        domain = sender["address"].rsplit("@", 1)[-1]
        async with self._sessions.begin() as session:
            if answered:
                marked = await session.execute(
                    update(Email)
                    .where(Email.id == replying_to.id, Email.answered_at.is_(None))
                    .values(answered_at=func.now())
                )
                if not marked.rowcount:  # type: ignore[attr-defined]
                    raise AlreadyAnswered(replying_to.id)
            session.add(
                Email(
                    id=email_id,
                    tenant_id=conversation.tenant_id,
                    conversation_id=conversation.id,
                    direction="outbound",
                    message_id=make_msgid(domain=domain),
                    thread_id=replying_to.thread_id,
                    in_reply_to=replying_to.message_id,
                    references=[*replying_to.references, replying_to.message_id][-20:],
                    subject=subject,
                    sender=sender,
                    recipient=replying_to.sender,
                    body=body,
                    status="pending",
                )
            )
        return email_id

    async def mark_answered(self, email_id: uuid.UUID) -> None:
        """Answered without a reply email (a person has the conversation's chat)."""
        async with self._sessions.begin() as session:
            await session.execute(
                update(Email)
                .where(Email.id == email_id, Email.answered_at.is_(None))
                .values(answered_at=func.now())
            )

    async def email_sent(self, email_id: uuid.UUID) -> None:
        async with self._sessions.begin() as session:
            await session.execute(
                update(Email).where(Email.id == email_id).values(status="sent", sent_at=func.now())
            )

    async def email_failed(self, email: Email) -> None:
        """Sending gave up: recorded, for the support team."""
        async with self._sessions.begin() as session:
            await session.execute(update(Email).where(Email.id == email.id).values(status="failed"))
            conversation = await session.get(Conversation, email.conversation_id)
            assert conversation is not None
            session.add(
                _audit(conversation, "system", "email.failed", {"message_id": email.message_id})
            )

    async def history(self, conversation_id: uuid.UUID) -> list[tuple[str, str]]:
        """(role, body) of every message, oldest first, as written."""
        query = (
            select(Message.role, Message.body, Message.pii_tokens)
            .where(Message.conversation_id == conversation_id)
            .order_by(Message.created_at, Message.id)
        )
        async with self._sessions() as session:
            return [
                (role, restore(body, values)) for role, body, values in await session.execute(query)
            ]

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
                _audit(
                    conversation,
                    actor,
                    "conversation.escalated",
                    {"reason": reason, "summary": summary},
                )
            )
            session.add(_notice(conversation, f"Handed to the support team: {reason}"))

    async def audit(
        self, conversation: Conversation, actor: str, event: str, details: dict[str, Any]
    ) -> None:
        async with self._sessions.begin() as session:
            session.add(_audit(conversation, actor, event, details))

    async def action(self, idempotency_key: str) -> Action | None:
        async with self._sessions() as session:
            return await session.scalar(
                select(Action).where(Action.idempotency_key == idempotency_key)
            )

    async def record_action(
        self, conversation: Conversation, idempotency_key: str, actor: str = "ai", **fields: Any
    ) -> None:
        """Creates or updates the action's row with this attempt, and audits the attempt as
        `action.<status>` by `actor`. `fields` are Action columns; `attempts` is added to the
        count."""
        async with self._sessions.begin() as session:
            action = await session.scalar(
                select(Action).where(Action.idempotency_key == idempotency_key).with_for_update()
            )
            attempts = fields.pop("attempts", 0)
            if action is None:
                action = Action(
                    tenant_id=conversation.tenant_id,
                    conversation_id=conversation.id,
                    idempotency_key=idempotency_key,
                    attempts=0,
                )
                session.add(action)
            for name, value in fields.items():
                setattr(action, name, value)
            action.attempts += attempts
            session.add(
                _audit(
                    conversation,
                    actor,
                    f"action.{action.status}",
                    {
                        "tool": action.tool,
                        "order_id": action.order_id,
                        "idempotency_key": idempotency_key,
                        "mode": action.mode,
                        "policy_outcome": action.policy_outcome,
                        "rule_ids": action.rule_ids,
                        "policy_version": action.policy_version,
                        "error_code": action.error_code,
                        "attempts": attempts,
                    },
                )
            )

    async def request_approval(
        self, conversation: Conversation, idempotency_key: str, due_at: datetime, what: str
    ) -> Approval:
        """An approval for the action with this key: the conversation waits for it."""
        approval_id = uuid.uuid4()
        async with self._sessions.begin() as session:
            action = await session.scalar(
                select(Action).where(Action.idempotency_key == idempotency_key)
            )
            assert action is not None
            approval = Approval(
                id=approval_id,
                tenant_id=conversation.tenant_id,
                action_id=action.id,
                conversation_id=conversation.id,
                workflow_id=f"approval-{approval_id}",
                status="pending",
                due_at=due_at,
            )
            session.add(approval)
            await session.execute(
                update(Conversation)
                .where(Conversation.id == conversation.id)
                .values(status="pending_approval")
            )
            session.add(
                _audit(
                    conversation,
                    "ai",
                    "approval.requested",
                    {"approval_id": str(approval_id), "action_id": str(action.id)},
                )
            )
            session.add(_notice(conversation, f"Sent for approval: {what}"))
        return approval

    async def approval_not_started(self, approval: Approval) -> None:
        """The workflow couldn't be started: the conversation stops waiting for it."""
        async with self._sessions.begin() as session:
            await session.execute(
                update(Approval).where(Approval.id == approval.id).values(status="not_started")
            )
            await _stop_waiting(session, approval.conversation_id)

    async def approval_for(self, action_id: uuid.UUID) -> Approval | None:
        async with self._sessions() as session:
            return await session.scalar(select(Approval).where(Approval.action_id == action_id))

    async def pending_approval(self, conversation_id: uuid.UUID) -> Approval | None:
        query = select(Approval).where(
            Approval.conversation_id == conversation_id, Approval.status == "pending"
        )
        async with self._sessions() as session:
            return await session.scalar(query)

    async def pending_approval_for_order(
        self, tenant_id: str, order_id: str, tool: str
    ) -> Approval | None:
        """A pending approval for the same action on this order, from any conversation."""
        query = (
            select(Approval)
            .join(Action, Action.id == Approval.action_id)
            .where(
                Approval.tenant_id == tenant_id,
                Approval.status == "pending",
                Action.order_id == order_id,
                Action.tool == tool,
            )
            .limit(1)
        )
        async with self._sessions() as session:
            return await session.scalar(query)

    async def approval(self, approval_id: uuid.UUID) -> tuple[Approval, Action, Conversation]:
        async with self._sessions() as session:
            approval = await session.get(Approval, approval_id)
            assert approval is not None, f"no approval {approval_id}"
            action = await session.get(Action, approval.action_id)
            conversation = await session.get(Conversation, approval.conversation_id)
        assert action is not None and conversation is not None
        return approval, action, conversation

    async def tenant_of(
        self, model: type[Conversation | Approval | Email], record_id: uuid.UUID
    ) -> str:
        """The tenant a conversation, approval, or email belongs to, looked up across
        tenants, so the worker can work in that tenant's scope. Raises LookupError if there's
        none."""
        with system_scope():
            async with self._sessions() as session:
                tenant_id = await session.scalar(
                    select(model.tenant_id).where(model.id == record_id)
                )
        if tenant_id is None:
            raise LookupError(f"No {model.__name__} {record_id}")
        return tenant_id

    async def pending_approvals(self) -> list[tuple[Approval, Action]]:
        """Every tenant's."""
        query = (
            select(Approval, Action)
            .join(Action, Action.id == Approval.action_id)
            .where(Approval.status == "pending")
            .order_by(Approval.created_at)
        )
        with system_scope():
            async with self._sessions() as session:
                rows = await session.execute(query)
                return [(approval, action) for approval, action in rows]

    async def decide_approval(
        self, approval_id: uuid.UUID, status: str, actor: str, note: str | None
    ) -> bool:
        """Records the decision (approved, rejected, or expired) on a pending approval.
        False if it was already decided, so a retried call records it once."""
        async with self._sessions.begin() as session:
            approval = await session.get(Approval, approval_id, with_for_update=True)
            assert approval is not None
            if approval.status != "pending":
                return False
            approval.status, approval.note = status, note
            approval.decided_by, approval.decided_at = actor, datetime.now(UTC)
            conversation = await session.get(Conversation, approval.conversation_id)
            assert conversation is not None
            session.add(
                _audit(
                    conversation,
                    actor,
                    f"approval.{status}",
                    {"approval_id": str(approval_id), "note": note},
                )
            )
        return True

    async def tell_outcome(self, approval_id: uuid.UUID, message: str) -> bool:
        """Adds the outcome to the conversation for the customer, and the conversation stops
        waiting. False if it was already told, so a retried call adds it once."""
        async with self._sessions.begin() as session:
            approval = await session.get(Approval, approval_id, with_for_update=True)
            assert approval is not None
            if approval.outcome_message is not None:
                return False
            approval.outcome_message = message
            session.add(
                _message(approval.conversation_id, approval.tenant_id, "assistant", message)
            )
            await _stop_waiting(session, approval.conversation_id)
        return True

    async def outcomes_for_the_model(self, conversation_id: uuid.UUID) -> list[str]:
        """Outcomes the customer was told since the model's last turn; marked as told."""
        async with self._sessions.begin() as session:
            approvals = (
                await session.scalars(
                    select(Approval)
                    .where(
                        Approval.conversation_id == conversation_id,
                        Approval.outcome_message.is_not(None),
                        Approval.model_told_at.is_(None),
                    )
                    .order_by(Approval.decided_at)
                    .with_for_update()
                )
            ).all()
            for approval in approvals:
                approval.model_told_at = datetime.now(UTC)
            return [approval.outcome_message or "" for approval in approvals]

    async def action_links(self, conversation_id: uuid.UUID) -> set[str]:
        """Return labels from the conversation's returns, which replies may link to."""
        query = select(Action.result["label_url"].astext).where(
            Action.conversation_id == conversation_id,
            Action.tool == "create_return",
            Action.status == "succeeded",
        )
        async with self._sessions() as session:
            return {url for url in await session.scalars(query) if url}

    async def is_verified(self, conversation_id: uuid.UUID, order_id: str) -> bool:
        query = select(OrderVerification.id).where(
            OrderVerification.conversation_id == conversation_id,
            OrderVerification.order_id == order_id,
        )
        async with self._sessions() as session:
            return await session.scalar(query) is not None

    async def verification_failures(self, conversation_id: uuid.UUID) -> int:
        query = select(func.count()).where(
            AuditEvent.event == "verification.failed", AuditEvent.subject == str(conversation_id)
        )
        async with self._sessions() as session:
            return await session.scalar(query) or 0

    async def order_verification_failures(
        self, tenant_id: str, order_id: str, window: timedelta
    ) -> int:
        """Failed verifications of this order in any conversation within the window."""
        query = select(func.count()).where(
            AuditEvent.tenant_id == tenant_id,
            AuditEvent.event == "verification.failed",
            AuditEvent.details["order_id"].astext == order_id,
            AuditEvent.created_at >= datetime.now(UTC) - window,
            AuditEvent.subject.not_in(_TWIN_SUBJECTS),
        )
        async with self._sessions() as session:
            return await session.scalar(query) or 0

    async def record_verification(
        self, conversation: Conversation, order_id: str, customer_id: str, email: str
    ) -> None:
        """Order-level proof for this conversation; also identifies the customer."""
        async with self._sessions.begin() as session:
            if not await session.scalar(
                select(OrderVerification.id).where(
                    OrderVerification.conversation_id == conversation.id,
                    OrderVerification.order_id == order_id,
                )
            ):
                session.add(
                    OrderVerification(
                        conversation_id=conversation.id,
                        tenant_id=conversation.tenant_id,
                        order_id=order_id,
                    )
                )
            await _identify(session, conversation, customer_id, _hash(email), "order")
            session.add(
                _audit(conversation, "system", "verification.succeeded", {"order_id": order_id})
            )

    async def add_code(
        self,
        conversation: Conversation,
        verification_id: uuid.UUID,
        email: str,
        customer_id: str | None,
        code_hash: str,
        expires_at: datetime,
    ) -> None:
        """A one-time code sent (or, for an email on no account, not sent) in this
        conversation. The audit record doesn't say which, nor carry the address."""
        async with self._sessions.begin() as session:
            session.add(
                Verification(
                    id=verification_id,
                    conversation_id=conversation.id,
                    tenant_id=conversation.tenant_id,
                    method="email_code",
                    target_hash=_hash(email),
                    external_customer_id=customer_id,
                    code_hash=code_hash,
                    status="pending",
                    attempts=0,
                    expires_at=expires_at,
                )
            )
            session.add(_audit(conversation, "system", "verification.code_sent", {}))

    async def codes_sent(self, conversation_id: uuid.UUID) -> int:
        query = select(func.count()).where(Verification.conversation_id == conversation_id)
        async with self._sessions() as session:
            return await session.scalar(query) or 0

    async def codes_sent_to(self, tenant_id: str, email: str, window: timedelta) -> int:
        """Codes for this email address in any conversation within the window."""
        query = select(func.count()).where(
            Verification.tenant_id == tenant_id,
            Verification.target_hash == _hash(email),
            Verification.created_at >= datetime.now(UTC) - window,
            Verification.conversation_id.not_in(_TWINS),
        )
        async with self._sessions() as session:
            return await session.scalar(query) or 0

    async def latest_code(self, conversation_id: uuid.UUID) -> Verification | None:
        query = (
            select(Verification)
            .where(Verification.conversation_id == conversation_id)
            .order_by(Verification.created_at.desc())
            .limit(1)
        )
        async with self._sessions() as session:
            return await session.scalar(query)

    async def code_failed(
        self, conversation: Conversation, verification: Verification, status: str
    ) -> None:
        """A wrong code: one attempt used; `status` is locked when none are left."""
        async with self._sessions.begin() as session:
            await session.execute(
                update(Verification)
                .where(Verification.id == verification.id)
                .values(attempts=Verification.attempts + 1, status=status)
            )
            session.add(
                _audit(conversation, "system", "verification.code_failed", {"status": status})
            )

    async def code_expired(self, verification: Verification) -> None:
        async with self._sessions.begin() as session:
            await session.execute(
                update(Verification)
                .where(Verification.id == verification.id)
                .values(status="expired")
            )

    async def code_verified(
        self, conversation: Conversation, verification: Verification, customer_id: str
    ) -> None:
        """Account-level proof for this conversation; also identifies the customer."""
        async with self._sessions.begin() as session:
            await session.execute(
                update(Verification)
                .where(Verification.id == verification.id)
                .values(
                    attempts=Verification.attempts + 1,
                    status="verified",
                    verified_at=func.now(),
                )
            )
            await _identify(session, conversation, customer_id, verification.target_hash, "account")
            session.add(_audit(conversation, "system", "verification.code_verified", {}))

    async def account_customer_id(self, conversation_id: uuid.UUID) -> str | None:
        """The customer whose account is verified in this conversation, if any."""
        query = (
            select(Verification.external_customer_id)
            .where(
                Verification.conversation_id == conversation_id,
                Verification.status == "verified",
            )
            .order_by(Verification.verified_at.desc())
            .limit(1)
        )
        async with self._sessions() as session:
            return await session.scalar(query)

    async def escalation(self, conversation_id: uuid.UUID) -> dict[str, Any]:
        """Details (reason, summary) of the conversation's latest escalation."""
        query = (
            select(AuditEvent.details)
            .where(
                AuditEvent.event == "conversation.escalated",
                AuditEvent.subject == str(conversation_id),
            )
            .order_by(AuditEvent.id.desc())
            .limit(1)
        )
        async with self._sessions() as session:
            return await session.scalar(query) or {}

    async def customer_id(self, conversation_id: uuid.UUID) -> str | None:
        """The customer's id in the tenant's systems, once identified in this conversation."""
        query = (
            select(CustomerRef.external_customer_id)
            .join(Conversation, Conversation.customer_ref_id == CustomerRef.id)
            .where(Conversation.id == conversation_id)
        )
        async with self._sessions() as session:
            return await session.scalar(query)

    async def resolve(
        self, conversation_id: uuid.UUID, was: str, actor: str, reason: str
    ) -> Conversation | None:
        """Marks the conversation resolved if its status is still `was`. Returns it, or None
        if its status changed meanwhile (a new message, a handoff)."""
        async with self._sessions.begin() as session:
            conversation = await session.get(Conversation, conversation_id, with_for_update=True)
            if conversation is None:
                raise LookupError(f"No conversation {conversation_id}")
            if conversation.status != was:
                return None
            conversation.status, conversation.resolved_at = "resolved", datetime.now(UTC)
            session.add(_audit(conversation, actor, "conversation.resolved", {"reason": reason}))
            session.add(_notice(conversation, f"Resolved: {reason}"))
        return conversation

    async def reopen(self, conversation: Conversation) -> bool:
        """A resolved conversation the customer writes to again goes back to the AI."""
        async with self._sessions.begin() as session:
            reopened = await session.execute(
                update(Conversation)
                .where(Conversation.id == conversation.id, Conversation.status == "resolved")
                .values(status="active", resolved_at=None)
            )
            if not reopened.rowcount:  # type: ignore[attr-defined]
                return False
            session.add(_audit(conversation, "system", "conversation.reopened", {}))
            session.add(_notice(conversation, "Reopened: the customer wrote again."))
        conversation.status = "active"
        return True

    async def close(self, conversation_id: uuid.UUID, reopen_window: timedelta) -> bool:
        """Closes a conversation resolved longer ago than the window; False otherwise."""
        async with self._sessions.begin() as session:
            conversation = await session.get(Conversation, conversation_id, with_for_update=True)
            if conversation is None:
                raise LookupError(f"No conversation {conversation_id}")
            resolved_at = conversation.resolved_at
            if conversation.status != "resolved" or resolved_at is None:
                return False
            if datetime.now(UTC) - resolved_at < reopen_window:
                return False
            conversation.status, conversation.closed_at = "closed", datetime.now(UTC)
            session.add(_audit(conversation, "system", "conversation.closed", {}))
            session.add(_notice(conversation, "Closed: the reopen window passed."))
        return True

    async def take_over(self, conversation_id: uuid.UUID, person: str) -> tuple[Conversation, bool]:
        """A person on the support team takes the escalated conversation's chat (the first
        to ask gets it). Returns the conversation as it is now, and whether they have it."""
        async with self._sessions.begin() as session:
            conversation = await session.get(Conversation, conversation_id, with_for_update=True)
            if conversation is None:
                raise LookupError(f"No conversation {conversation_id}")
            if conversation.status != "escalated" or conversation.assigned_to not in (
                None,
                person,
            ):
                return conversation, False
            if conversation.assigned_to is None:
                conversation.assigned_to = person
                session.add(_audit(conversation, person, "conversation.taken_over", {}))
        return conversation, True

    async def release(self, conversation_id: uuid.UUID, person: str) -> Conversation:
        """The conversation goes back to the support team's queue (not to the AI)."""
        async with self._sessions.begin() as session:
            conversation = await session.get(Conversation, conversation_id, with_for_update=True)
            if conversation is None:
                raise LookupError(f"No conversation {conversation_id}")
            if conversation.assigned_to is not None:
                details = {"had": conversation.assigned_to}
                conversation.assigned_to = None
                session.add(_audit(conversation, person, "conversation.released", details))
        return conversation

    async def last_message_at(self, conversation_id: uuid.UUID) -> datetime | None:
        query = select(func.max(Message.created_at)).where(
            Message.conversation_id == conversation_id, Message.role.in_(("customer", "assistant"))
        )
        async with self._sessions() as session:
            return await session.scalar(query)

    async def event_at(self, conversation_id: uuid.UUID, event: str) -> datetime | None:
        """When the conversation's latest audit event of this kind happened."""
        query = select(func.max(AuditEvent.created_at)).where(
            AuditEvent.subject == str(conversation_id), AuditEvent.event == event
        )
        async with self._sessions() as session:
            return await session.scalar(query)

    async def set_ticket(self, conversation: Conversation, ticket_id: str) -> None:
        async with self._sessions.begin() as session:
            await session.execute(
                update(Conversation)
                .where(Conversation.id == conversation.id)
                .values(helpdesk_ticket_id=ticket_id)
            )
            session.add(_audit(conversation, "system", "ticket.created", {"ticket_id": ticket_id}))

    # --- Shadow mode (item 5.1) ---------------------------------------------------------

    async def to_shadow(self, conversation: Conversation, stage: str) -> None:
        """The conversation goes to the team for its rollout stage (off or shadow), from its
        latest customer message, which shadow mode answers first."""
        async with self._sessions.begin() as session:
            await session.execute(
                update(Conversation).where(Conversation.id == conversation.id).values(stage=stage)
            )
            first = await session.scalar(_latest_customer_message(conversation.id))
            session.add(
                _audit(
                    conversation,
                    "system",
                    "rollout.stage_applied",
                    {"stage": stage, "from_message": str(first) if first else None},
                )
            )

    async def twin(self, conversation: Conversation) -> Conversation:
        """The hidden conversation in which the AI works this shadowed one, created on first
        use. Its own state (verifications, codes, transcript, costs) stays apart."""
        query = select(Conversation).where(Conversation.shadow_of == conversation.id)
        async with self._sessions.begin() as session:
            twin = await session.scalar(query)
            if twin is None:
                twin = Conversation(
                    id=uuid.uuid4(),
                    tenant_id=conversation.tenant_id,
                    channel=conversation.channel,
                    external_ref=f"shadow:{conversation.id}",
                    status="active",
                    stage="shadow",
                    intent=conversation.intent,
                    shadow_of=conversation.id,
                )
                session.add(twin)
        return twin

    async def next_shadowed(self, conversation_id: uuid.UUID) -> uuid.UUID | None:
        """The conversation's oldest customer message, since it went to shadow mode, that
        has no shadow reply yet."""
        async with self._sessions() as session:
            applied = await session.scalar(
                select(AuditEvent.details["from_message"].astext)
                .where(
                    AuditEvent.subject == str(conversation_id),
                    AuditEvent.event == "rollout.stage_applied",
                    AuditEvent.details["stage"].astext == "shadow",
                )
                .order_by(AuditEvent.created_at)
                .limit(1)
            )
            if applied is None:
                return None
            since = await session.scalar(
                select(Message.created_at).where(Message.id == uuid.UUID(applied))
            )
            return await session.scalar(
                select(Message.id)
                .where(
                    Message.conversation_id == conversation_id,
                    Message.role == "customer",
                    Message.created_at >= since,
                    Message.id.not_in(select(ShadowMessage.message_id)),
                )
                .order_by(Message.created_at, Message.id)
                .limit(1)
            )

    async def history_until(
        self, conversation_id: uuid.UUID, message_id: uuid.UUID
    ) -> list[tuple[str, str]]:
        """(role, body) of the messages up to and including this one, as written."""
        async with self._sessions() as session:
            until = await session.scalar(select(Message.created_at).where(Message.id == message_id))
            query = (
                select(Message.role, Message.body, Message.pii_tokens)
                .where(Message.conversation_id == conversation_id, Message.created_at <= until)
                .order_by(Message.created_at, Message.id)
            )
            return [
                (role, restore(body, values)) for role, body, values in await session.execute(query)
            ]

    async def reset_transcript(
        self, conversation: Conversation, messages: list[dict[str, Any]]
    ) -> None:
        """Replaces a twin's model transcript: each shadow turn starts from the real
        conversation as it is."""
        assert conversation.shadow_of is not None, "only a twin's transcript is replaced"
        async with self._sessions.begin() as session:
            await session.execute(
                delete(AgentMessage).where(AgentMessage.conversation_id == conversation.id)
            )
            for seq, message in enumerate(messages, start=1):
                session.add(
                    AgentMessage(
                        conversation_id=conversation.id,
                        tenant_id=conversation.tenant_id,
                        seq=seq,
                        role=message["role"],
                        content=message["content"],
                    )
                )

    async def record_shadow_action(
        self,
        twin: Conversation,
        tool: str,
        order_id: str,
        args: dict[str, Any],
        policy_outcome: str,
        rule_ids: list[str],
        policy_version: int,
    ) -> None:
        assert twin.shadow_of is not None
        async with self._sessions.begin() as session:
            session.add(
                ShadowAction(
                    tenant_id=twin.tenant_id,
                    conversation_id=twin.shadow_of,
                    tool=tool,
                    order_id=order_id,
                    args=args,
                    policy_outcome=policy_outcome,
                    rule_ids=rule_ids,
                    policy_version=policy_version,
                )
            )

    async def forget_unfinished_shadow_turn(self, conversation_id: uuid.UUID) -> None:
        """Actions of a shadow turn that didn't finish (a retried step) are dropped."""
        async with self._sessions.begin() as session:
            await session.execute(
                delete(ShadowAction).where(
                    ShadowAction.conversation_id == conversation_id,
                    ShadowAction.shadow_message_id.is_(None),
                )
            )

    async def record_shadow_reply(
        self,
        conversation: Conversation,
        message_id: uuid.UUID,
        body: str,
        handed_over: bool,
        handover_reason: str | None,
        trace_id: str | None = None,
    ) -> None:
        """What the AI would have replied to this customer message, with the turn's actions.
        Once per message: a repeat (a retried step) is ignored."""
        masked, values = tokenize(body)
        reply_id = uuid.uuid4()
        statement = (
            insert(ShadowMessage)
            .values(
                id=reply_id,
                tenant_id=conversation.tenant_id,
                conversation_id=conversation.id,
                message_id=message_id,
                body=masked,
                pii_tokens=values or None,
                handed_over=handed_over,
                handover_reason=handover_reason,
                trace_id=trace_id,
            )
            .on_conflict_do_nothing(index_elements=[ShadowMessage.message_id])
            .returning(ShadowMessage.id)
        )
        async with self._sessions.begin() as session:
            if await session.scalar(statement) is None:
                return
            await session.execute(
                update(ShadowAction)
                .where(
                    ShadowAction.conversation_id == conversation.id,
                    ShadowAction.shadow_message_id.is_(None),
                )
                .values(shadow_message_id=reply_id)
            )

    async def shadow_replies(
        self, conversation_id: uuid.UUID
    ) -> list[tuple[ShadowMessage, list[ShadowAction]]]:
        """The AI's would-be replies in a shadowed conversation, oldest first, each with its
        would-be actions; bodies with their values restored."""
        async with self._sessions() as session:
            replies = list(
                await session.scalars(
                    select(ShadowMessage)
                    .where(ShadowMessage.conversation_id == conversation_id)
                    .order_by(ShadowMessage.created_at)
                )
            )
            actions = list(
                await session.scalars(
                    select(ShadowAction)
                    .where(ShadowAction.conversation_id == conversation_id)
                    .order_by(ShadowAction.created_at)
                )
            )
        for reply in replies:
            reply.body = restore(reply.body, reply.pii_tokens)
        return [(r, [a for a in actions if a.shadow_message_id == r.id]) for r in replies]

    async def twin_intent(self, conversation_id: uuid.UUID) -> str | None:
        """The intent the AI found in a shadowed conversation (its twin's), if it worked it."""
        query = select(Conversation.intent).where(Conversation.shadow_of == conversation_id)
        async with self._sessions() as session:
            return await session.scalar(query)

    async def finish_shadowed(
        self,
        conversation_id: uuid.UUID,
        person: str,
        outcome: dict[str, Any],
        details: dict[str, Any],
        reason: str,
    ) -> Conversation | None:
        """A staff member finishes a shadowed conversation they have: their outcome and its
        comparison (`outcome`, the shadow_outcomes columns) recorded, replacing an earlier
        one, and audited (`shadow.finished`, with `details`); then the conversation is
        resolved. None if it isn't escalated and theirs."""
        async with self._sessions.begin() as session:
            conversation = await session.get(Conversation, conversation_id, with_for_update=True)
            if conversation is None:
                raise LookupError(f"No conversation {conversation_id}")
            if conversation.status != "escalated" or conversation.assigned_to != person:
                return None
            values = {**outcome, "finished_by": person, "finished_at": func.now()}
            await session.execute(
                insert(ShadowOutcome)
                .values(conversation_id=conversation.id, tenant_id=conversation.tenant_id, **values)
                .on_conflict_do_update(index_elements=["conversation_id"], set_=values)
            )
            session.add(_audit(conversation, person, "shadow.finished", details))
            conversation.status, conversation.resolved_at = "resolved", datetime.now(UTC)
            session.add(_audit(conversation, person, "conversation.resolved", {"reason": reason}))
            session.add(_notice(conversation, f"Resolved: {reason}"))
        return conversation

    async def shadow_outcome(self, conversation_id: uuid.UUID) -> ShadowOutcome | None:
        async with self._sessions() as session:
            return await session.get(ShadowOutcome, conversation_id)

    async def help_center_urls(self, tenant_id: str) -> set[str]:
        """URLs of the articles in the tenant's active knowledge base."""
        query = (
            select(KBDocument.url)
            .join(KBVersion, KBVersion.id == KBDocument.kb_version_id)
            .where(KBVersion.tenant_id == tenant_id, KBVersion.status == "active")
        )
        async with self._sessions() as session:
            return set(await session.scalars(query))

    async def article_titles(self, tenant_id: str, urls: list[str]) -> dict[str, str]:
        """Titles of these articles in the tenant's active knowledge base, by URL."""
        query = (
            select(KBDocument.url, KBDocument.title)
            .join(KBVersion, KBVersion.id == KBDocument.kb_version_id)
            .where(
                KBVersion.tenant_id == tenant_id,
                KBVersion.status == "active",
                KBDocument.url.in_(urls),
            )
        )
        async with self._sessions() as session:
            return {url: title for url, title in await session.execute(query)}


LEVELS = ("none", "order", "account")


async def _identify(
    session: AsyncSession, conversation: Conversation, customer_id: str, email_hash: str, level: str
) -> None:
    """Links the conversation to the customer, raising their recorded verification level."""
    customer = await session.scalar(
        select(CustomerRef)
        .where(
            CustomerRef.tenant_id == conversation.tenant_id,
            CustomerRef.external_customer_id == customer_id,
        )
        .with_for_update()
    )
    if customer is None:
        customer = CustomerRef(
            id=uuid.uuid4(), tenant_id=conversation.tenant_id, external_customer_id=customer_id
        )
        session.add(customer)
    customer.email_hash = email_hash
    if LEVELS.index(customer.verification_state or "none") < LEVELS.index(level):
        customer.verification_state = level
    await session.flush()
    await session.execute(
        update(Conversation)
        .where(Conversation.id == conversation.id)
        .values(customer_ref_id=customer.id)
    )


def _hash(email: str) -> str:
    return hashlib.sha256(email.encode()).hexdigest()


async def _stop_waiting(session: AsyncSession, conversation_id: uuid.UUID) -> None:
    """A conversation waiting for an approval goes back to the AI (not one handed over)."""
    await session.execute(
        update(Conversation)
        .where(Conversation.id == conversation_id, Conversation.status == "pending_approval")
        .values(status="active")
    )


def _latest_customer_message(conversation_id: uuid.UUID) -> Any:
    return (
        select(Message.id)
        .where(Message.conversation_id == conversation_id, Message.role == "customer")
        .order_by(Message.created_at.desc(), Message.id.desc())
        .limit(1)
    )


def _message(conversation_id: uuid.UUID, tenant_id: str, role: str, body: str) -> Message:
    """A message with its emails and phone numbers as placeholders, the values encrypted."""
    masked, values = tokenize(body)
    return Message(
        conversation_id=conversation_id,
        tenant_id=tenant_id,
        role=role,
        body=masked,
        pii_tokens=values or None,
    )


def _notice(conversation: Conversation, body: str) -> Message:
    return _message(conversation.id, conversation.tenant_id, "system", body)


def _audit(
    conversation: Conversation, actor: str, event: str, details: dict[str, Any]
) -> AuditEvent:
    """Emails and phone numbers in the details (a handoff summary, an error) masked."""
    return AuditEvent(
        tenant_id=conversation.tenant_id,
        actor=actor,
        event=event,
        subject=str(conversation.id),
        details={
            name: mask(value) if isinstance(value, str) else value
            for name, value in details.items()
        },
    )
