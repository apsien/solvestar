"""Activities: the steps workflows run that touch the database and the tenant's systems.
Each is safe to retry (DESIGN.md §11), and works in its record's tenant scope. The steps
themselves are in solvestar_api.agent (approvals.py, lifecycle.py),
solvestar_api.email (replies.py), and solvestar_api.retrieval (ingest.py)."""

import uuid
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager
from typing import Any, Protocol

from temporalio import activity
from temporalio.exceptions import ApplicationError

from solvestar_api.agent.approvals import ApprovalSteps
from solvestar_api.agent.lifecycle import ConversationState, LifecycleSteps, TicketState
from solvestar_api.agent.store import AgentStore
from solvestar_api.email.replies import EmailSteps, EmailWork
from solvestar_api.retrieval.ingest import (
    DocumentBuilt,
    IngestError,
    IngestResult,
    IngestSteps,
    NewVersion,
)
from solvestar_db.models import Approval, Conversation, Email
from solvestar_db.scope import tenant_scope
from solvestar_domain.errors import ActionRejected
from solvestar_worker.workflows import REFUSED


class ShadowAgent(Protocol):
    async def next_shadowed(self, conversation_id: uuid.UUID) -> uuid.UUID | None: ...

    async def shadow_turn(self, conversation_id: uuid.UUID, message_id: uuid.UUID) -> None: ...


class ApprovalActivities:
    """Each works in its approval's tenant scope."""

    def __init__(self, steps: ApprovalSteps, store: AgentStore):
        self._steps = steps
        self._store = store

    async def _scope(self, approval_id: str) -> AbstractContextManager[None]:
        return tenant_scope(await self._store.tenant_of(Approval, uuid.UUID(approval_id)))

    @activity.defn(name="decide")
    async def decide(self, approval_id: str, status: str, actor: str, note: str | None) -> bool:
        with await self._scope(approval_id):
            return await self._steps.decide(approval_id, status, actor, note)

    @activity.defn(name="execute")
    async def execute(self, approval_id: str) -> None:
        with await self._scope(approval_id):
            try:
                await self._steps.execute(approval_id)
            except ActionRejected as exc:
                raise ApplicationError(exc.message, type=REFUSED, non_retryable=True) from exc

    @activity.defn(name="finish")
    async def finish(self, approval_id: str, outcome: str, detail: str | None) -> None:
        with await self._scope(approval_id):
            await self._steps.finish(approval_id, outcome, detail)

    def all(self) -> list[Callable[..., Any]]:
        return [self.decide, self.execute, self.finish]


class LifecycleActivities:
    """Each works in its conversation's tenant scope."""

    def __init__(self, steps: LifecycleSteps, store: AgentStore):
        self._steps = steps
        self._store = store

    async def _scope(self, conversation_id: str) -> AbstractContextManager[None]:
        return tenant_scope(await self._store.tenant_of(Conversation, uuid.UUID(conversation_id)))

    @activity.defn(name="state")
    async def state(self, conversation_id: str) -> ConversationState:
        with await self._scope(conversation_id):
            return await self._steps.state(conversation_id)

    @activity.defn(name="resolve_idle")
    async def resolve_idle(self, conversation_id: str) -> bool:
        with await self._scope(conversation_id):
            return await self._steps.resolve_idle(conversation_id)

    @activity.defn(name="file_resolved")
    async def file_resolved(self, conversation_id: str) -> None:
        with await self._scope(conversation_id):
            await self._steps.file_resolved(conversation_id)

    @activity.defn(name="ensure_ticket")
    async def ensure_ticket(self, conversation_id: str) -> str | None:
        with await self._scope(conversation_id):
            return await self._steps.ensure_ticket(conversation_id)

    @activity.defn(name="ticket")
    async def ticket(self, conversation_id: str) -> TicketState:
        with await self._scope(conversation_id):
            return await self._steps.ticket(conversation_id)

    @activity.defn(name="sla_missed")
    async def sla_missed(self, conversation_id: str) -> None:
        with await self._scope(conversation_id):
            await self._steps.sla_missed(conversation_id)

    @activity.defn(name="ticket_solved")
    async def ticket_solved(self, conversation_id: str) -> bool:
        with await self._scope(conversation_id):
            return await self._steps.ticket_solved(conversation_id)

    @activity.defn(name="close")
    async def close(self, conversation_id: str) -> bool:
        with await self._scope(conversation_id):
            return await self._steps.close(conversation_id)

    def all(self) -> list[Callable[..., Any]]:
        return [
            self.state,
            self.resolve_idle,
            self.file_resolved,
            self.ensure_ticket,
            self.ticket,
            self.sla_missed,
            self.ticket_solved,
            self.close,
        ]


class EmailActivities:
    """Each works in its email's (or conversation's) tenant scope."""

    def __init__(self, steps: EmailSteps, store: AgentStore):
        self._steps = steps
        self._store = store

    async def _scope(self, email_id: str) -> AbstractContextManager[None]:
        return tenant_scope(await self._store.tenant_of(Email, uuid.UUID(email_id)))

    @activity.defn(name="next_email")
    async def next_email(self, conversation_id: str) -> EmailWork:
        tenant_id = await self._store.tenant_of(Conversation, uuid.UUID(conversation_id))
        with tenant_scope(tenant_id):
            return await self._steps.next_work(conversation_id)

    @activity.defn(name="answer_email")
    async def answer_email(self, email_id: str) -> None:
        with await self._scope(email_id):
            await self._steps.answer(email_id)

    @activity.defn(name="send_email")
    async def send_email(self, email_id: str) -> None:
        with await self._scope(email_id):
            await self._steps.send(email_id)

    @activity.defn(name="answer_failed")
    async def answer_failed(self, email_id: str) -> None:
        with await self._scope(email_id):
            await self._steps.answer_failed(email_id)

    @activity.defn(name="send_failed")
    async def send_failed(self, email_id: str) -> None:
        with await self._scope(email_id):
            await self._steps.send_failed(email_id)

    def all(self) -> list[Callable[..., Any]]:
        return [
            self.next_email,
            self.answer_email,
            self.send_email,
            self.answer_failed,
            self.send_failed,
        ]


class ShadowActivities:
    """Shadow mode's steps (item 5.1), each in its conversation's tenant scope."""

    def __init__(self, agent: ShadowAgent, store: AgentStore):
        self._agent = agent
        self._store = store

    async def _scope(self, conversation_id: str) -> AbstractContextManager[None]:
        return tenant_scope(await self._store.tenant_of(Conversation, uuid.UUID(conversation_id)))

    @activity.defn(name="next_shadowed")
    async def next_shadowed(self, conversation_id: str) -> str | None:
        with await self._scope(conversation_id):
            message_id = await self._agent.next_shadowed(uuid.UUID(conversation_id))
        return str(message_id) if message_id else None

    @activity.defn(name="shadow_turn")
    async def shadow_turn(self, conversation_id: str, message_id: str) -> None:
        with await self._scope(conversation_id):
            await self._agent.shadow_turn(uuid.UUID(conversation_id), uuid.UUID(message_id))

    @activity.defn(name="shadow_failed")
    async def shadow_failed(self, conversation_id: str, message_id: str, reason: str) -> None:
        with await self._scope(conversation_id):
            conversation = await self._store.get(uuid.UUID(conversation_id))
            await self._store.record_shadow_reply(
                conversation, uuid.UUID(message_id), "", False, f"The AI's turn failed: {reason}"
            )

    def all(self) -> list[Callable[..., Any]]:
        return [self.next_shadowed, self.shadow_turn, self.shadow_failed]


class IngestionActivities:
    def __init__(self, steps: IngestSteps):
        self._steps = steps

    # The tenant comes from the workflow's input; each step works in its scope.

    @activity.defn(name="start")
    async def start(self, tenant_id: str) -> NewVersion:
        with tenant_scope(tenant_id):
            return await _not_retried(self._steps.start(tenant_id))

    @activity.defn(name="build_document")
    async def build_document(
        self, tenant_id: str, version_id: str, article: dict[str, Any]
    ) -> DocumentBuilt:
        with tenant_scope(tenant_id):
            return await _not_retried(self._steps.build_document(tenant_id, version_id, article))

    @activity.defn(name="activate")
    async def activate(
        self, tenant_id: str, version_id: str, built: list[DocumentBuilt]
    ) -> IngestResult:
        with tenant_scope(tenant_id):
            return await _not_retried(self._steps.activate(tenant_id, version_id, built))

    @activity.defn(name="fail")
    async def fail(self, tenant_id: str, version_id: str, error: str) -> None:
        with tenant_scope(tenant_id):
            await self._steps.fail(tenant_id, version_id, error)

    def all(self) -> list[Callable[..., Any]]:
        return [self.start, self.build_document, self.activate, self.fail]


async def _not_retried[T](step: Awaitable[T]) -> T:
    """An IngestError (the build can't succeed) ends the build without retries."""
    try:
        return await step
    except IngestError as exc:
        raise ApplicationError(str(exc), type="IngestError", non_retryable=True) from exc
