"""Workflows (DESIGN.md §11). Workflow code is deterministic: it waits, decides, and calls
activities (activities.py), which do everything that touches the database or other systems.
"""

from contextlib import suppress
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError

with workflow.unsafe.imports_passed_through():
    from solvestar_api.agent.approvals import DECIDE_SIGNAL, WORKFLOW, ApprovalInput, Decision

STEP_TIMEOUT = timedelta(seconds=30)
# Making an approved change: retried with the same key while the store doesn't answer, for
# about half an hour; a refusal isn't retried.
CHANGE_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=5),
    backoff_coefficient=2,
    maximum_interval=timedelta(minutes=5),
    maximum_attempts=10,
    non_retryable_error_types=["ActionRejected"],
)
REFUSED = "ActionRejected"


@workflow.defn(name=WORKFLOW)
class ApprovalWorkflow:
    """Waits for a person's decision on an action the policy sent for approval, up to the
    tenant's SLA; makes an approved change; tells the customer the outcome. Returns the
    outcome: done, rejected, refused, no_answer, or expired."""

    def __init__(self) -> None:
        self._decision: Decision | None = None

    @workflow.signal(name=DECIDE_SIGNAL)
    def decide(self, decision: Decision) -> None:
        if self._decision is None:  # the first decision counts
            self._decision = decision

    @workflow.run
    async def run(self, request: ApprovalInput) -> str:
        approval_id = request.approval_id
        with suppress(TimeoutError):  # no decision before the SLA
            await workflow.wait_condition(
                lambda: self._decision is not None,
                timeout=timedelta(seconds=request.sla_seconds),
            )
        decision = self._decision
        if decision is None:
            await _step("decide", approval_id, "expired", "system", None)
            return await _finish(approval_id, "expired")
        status = "approved" if decision.approved else "rejected"
        await _step("decide", approval_id, status, decision.by, decision.note)
        if not decision.approved:
            return await _finish(approval_id, "rejected")
        try:
            await workflow.execute_activity(
                "execute",
                approval_id,
                start_to_close_timeout=STEP_TIMEOUT,
                retry_policy=CHANGE_RETRY,
            )
        except ActivityError as exc:
            cause = exc.cause
            if isinstance(cause, ApplicationError) and cause.type == REFUSED:
                return await _finish(approval_id, "refused", cause.message)
            return await _finish(approval_id, "no_answer")
        return await _finish(approval_id, "done")


async def _step(name: str, *args: object) -> None:
    await workflow.execute_activity(name, args=list(args), start_to_close_timeout=STEP_TIMEOUT)


async def _finish(approval_id: str, outcome: str, detail: str | None = None) -> str:
    await _step("finish", approval_id, outcome, detail)
    return outcome
