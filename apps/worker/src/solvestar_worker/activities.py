"""Activities: the steps workflows run that touch the database and the tenant's systems.
Each is safe to retry (DESIGN.md §11). The steps themselves are in solvestar_api.agent
(approvals.py, lifecycle.py) and solvestar_api.retrieval (ingest.py)."""

from collections.abc import Awaitable, Callable
from typing import Any

from temporalio import activity
from temporalio.exceptions import ApplicationError

from solvestar_api.agent.approvals import ApprovalSteps
from solvestar_api.agent.lifecycle import ConversationState, LifecycleSteps, TicketState
from solvestar_api.retrieval.ingest import (
    DocumentBuilt,
    IngestError,
    IngestResult,
    IngestSteps,
    NewVersion,
)
from solvestar_domain.errors import ActionRejected
from solvestar_worker.workflows import REFUSED


class ApprovalActivities:
    def __init__(self, steps: ApprovalSteps):
        self._steps = steps

    @activity.defn(name="decide")
    async def decide(self, approval_id: str, status: str, actor: str, note: str | None) -> bool:
        return await self._steps.decide(approval_id, status, actor, note)

    @activity.defn(name="execute")
    async def execute(self, approval_id: str) -> None:
        try:
            await self._steps.execute(approval_id)
        except ActionRejected as exc:
            raise ApplicationError(exc.message, type=REFUSED, non_retryable=True) from exc

    @activity.defn(name="finish")
    async def finish(self, approval_id: str, outcome: str, detail: str | None) -> None:
        await self._steps.finish(approval_id, outcome, detail)


class LifecycleActivities:
    def __init__(self, steps: LifecycleSteps):
        self._steps = steps

    @activity.defn(name="state")
    async def state(self, conversation_id: str) -> ConversationState:
        return await self._steps.state(conversation_id)

    @activity.defn(name="resolve_idle")
    async def resolve_idle(self, conversation_id: str) -> bool:
        return await self._steps.resolve_idle(conversation_id)

    @activity.defn(name="file_resolved")
    async def file_resolved(self, conversation_id: str) -> None:
        await self._steps.file_resolved(conversation_id)

    @activity.defn(name="ensure_ticket")
    async def ensure_ticket(self, conversation_id: str) -> str | None:
        return await self._steps.ensure_ticket(conversation_id)

    @activity.defn(name="ticket")
    async def ticket(self, conversation_id: str) -> TicketState:
        return await self._steps.ticket(conversation_id)

    @activity.defn(name="sla_missed")
    async def sla_missed(self, conversation_id: str) -> None:
        await self._steps.sla_missed(conversation_id)

    @activity.defn(name="ticket_solved")
    async def ticket_solved(self, conversation_id: str) -> bool:
        return await self._steps.ticket_solved(conversation_id)

    @activity.defn(name="close")
    async def close(self, conversation_id: str) -> bool:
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


class IngestionActivities:
    def __init__(self, steps: IngestSteps):
        self._steps = steps

    @activity.defn(name="start")
    async def start(self, tenant_id: str) -> NewVersion:
        return await _not_retried(self._steps.start(tenant_id))

    @activity.defn(name="build_document")
    async def build_document(
        self, tenant_id: str, version_id: str, article: dict[str, Any]
    ) -> DocumentBuilt:
        return await _not_retried(self._steps.build_document(tenant_id, version_id, article))

    @activity.defn(name="activate")
    async def activate(
        self, tenant_id: str, version_id: str, built: list[DocumentBuilt]
    ) -> IngestResult:
        return await _not_retried(self._steps.activate(tenant_id, version_id, built))

    @activity.defn(name="fail")
    async def fail(self, version_id: str, error: str) -> None:
        await self._steps.fail(version_id, error)

    def all(self) -> list[Callable[..., Any]]:
        return [self.start, self.build_document, self.activate, self.fail]


async def _not_retried[T](step: Awaitable[T]) -> T:
    """An IngestError (the build can't succeed) ends the build without retries."""
    try:
        return await step
    except IngestError as exc:
        raise ApplicationError(str(exc), type="IngestError", non_retryable=True) from exc
