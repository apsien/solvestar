"""Activities: the steps workflows run that touch the database and the tenant's systems.
Each is safe to retry (DESIGN.md §11)."""

from temporalio import activity
from temporalio.exceptions import ApplicationError

from solvestar_api.agent.approvals import ApprovalSteps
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
