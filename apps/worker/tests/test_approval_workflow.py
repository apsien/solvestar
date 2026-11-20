"""ApprovalWorkflow in Temporal's time-skipping test environment (no real waiting), with
activities that record their calls. The activities themselves are tested against the
database in apps/api/tests/test_actions.py."""

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import timedelta

import pytest
from temporalio import activity
from temporalio.client import Client, WorkflowHandle
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from solvestar_api.agent.approvals import DECIDE_SIGNAL, ApprovalInput, Decision
from solvestar_worker.workflows import REFUSED, ApprovalWorkflow

# A hung test (Temporal's test server, a worker that doesn't shut down) fails with a stack
# dump instead of blocking the run; each takes a few seconds.
# "thread": a hang inside the Temporal SDK's native code is stopped too, with every
# thread's stack printed.
pytestmark = [pytest.mark.anyio, pytest.mark.timeout(60, method="thread")]

QUEUE = "test-approvals"
SLA = timedelta(hours=24)


@pytest.fixture(scope="module")
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="module")
async def env() -> AsyncIterator[WorkflowEnvironment]:
    async with await WorkflowEnvironment.start_time_skipping() as env:
        yield env


@pytest.fixture(scope="module")
async def real_server() -> AsyncIterator[WorkflowEnvironment]:
    """Temporal's dev server: a real server, for stopping a worker (the time-skipping test
    server isn't told a worker stopped, so the worker's shutdown can wait over a minute for
    its last poll)."""
    async with await WorkflowEnvironment.start_local() as env:
        yield env


@dataclass
class Steps:
    """Activities by the workflow's names; `execute` fails as told."""

    refuse: bool = False
    unanswered: int = 0  # the next n executions don't get an answer
    calls: list[tuple[str, ...]] = field(default_factory=list)

    @activity.defn(name="decide")
    async def decide(self, approval_id: str, status: str, actor: str, note: str | None) -> bool:
        self.calls.append(("decide", status, actor, note or ""))
        return True

    @activity.defn(name="execute")
    async def execute(self, approval_id: str) -> None:
        self.calls.append(("execute",))
        if self.refuse:
            raise ApplicationError("Only 20.00 is left.", type=REFUSED, non_retryable=True)
        if self.unanswered:
            self.unanswered -= 1
            raise RuntimeError("the store didn't answer")

    @activity.defn(name="finish")
    async def finish(self, approval_id: str, outcome: str, detail: str | None) -> None:
        self.calls.append(("finish", outcome, detail or ""))


def _worker(client: Client, steps: Steps) -> Worker:
    return Worker(
        client,
        task_queue=QUEUE,
        workflows=[ApprovalWorkflow],
        activities=[steps.decide, steps.execute, steps.finish],
    )


async def _start(client: Client) -> WorkflowHandle[ApprovalWorkflow, str]:
    approval_id = str(uuid.uuid4())
    return await client.start_workflow(
        ApprovalWorkflow.run,
        ApprovalInput(approval_id, SLA.total_seconds()),
        id=f"approval-{approval_id}",
        task_queue=QUEUE,
    )


async def test_an_approved_change_is_made_and_the_customer_told(env: WorkflowEnvironment) -> None:
    steps = Steps()
    async with _worker(env.client, steps):
        handle = await _start(env.client)
        await handle.signal(DECIDE_SIGNAL, Decision(approved=True, by="sam"))
        await handle.signal(DECIDE_SIGNAL, Decision(approved=False, by="alex"))  # too late

        assert await handle.result() == "done"
    assert steps.calls == [("decide", "approved", "sam", ""), ("execute",), ("finish", "done", "")]


async def test_a_rejection_is_recorded_and_told(env: WorkflowEnvironment) -> None:
    steps = Steps()
    async with _worker(env.client, steps):
        handle = await _start(env.client)
        await handle.signal(DECIDE_SIGNAL, Decision(approved=False, by="sam", note="Unclear."))

        assert await handle.result() == "rejected"
    assert steps.calls == [("decide", "rejected", "sam", "Unclear."), ("finish", "rejected", "")]


async def test_no_decision_within_the_sla_expires(env: WorkflowEnvironment) -> None:
    steps = Steps()
    async with _worker(env.client, steps):
        handle = await _start(env.client)

        assert await handle.result() == "expired"  # the test server skips the 24 hours
    assert steps.calls == [("decide", "expired", "system", ""), ("finish", "expired", "")]


async def test_a_refusal_is_not_retried(env: WorkflowEnvironment) -> None:
    steps = Steps(refuse=True)
    async with _worker(env.client, steps):
        handle = await _start(env.client)
        await handle.signal(DECIDE_SIGNAL, Decision(approved=True, by="sam"))

        assert await handle.result() == "refused"
    assert steps.calls[1:] == [("execute",), ("finish", "refused", "Only 20.00 is left.")]


async def test_no_answer_is_retried_then_handed_over(env: WorkflowEnvironment) -> None:
    answered_late, never = Steps(unanswered=3), Steps(unanswered=100)
    for steps, outcome in ((answered_late, "done"), (never, "no_answer")):
        async with _worker(env.client, steps):
            handle = await _start(env.client)
            await handle.signal(DECIDE_SIGNAL, Decision(approved=True, by="sam"))

            assert await handle.result() == outcome
    assert answered_late.calls.count(("execute",)) == 4
    assert never.calls.count(("execute",)) == 10  # CHANGE_RETRY's attempts
    assert never.calls[-1] == ("finish", "no_answer", "")


async def test_a_waiting_approval_survives_a_restart(real_server: WorkflowEnvironment) -> None:
    before, after = Steps(), Steps()
    client = real_server.client
    async with _worker(client, before):
        handle = await _start(client)
    # The worker is gone; the workflow waits in Temporal. A new worker picks it up.
    async with _worker(client, after):
        await handle.signal(DECIDE_SIGNAL, Decision(approved=True, by="sam"))

        assert await handle.result() == "done"
    assert before.calls == []
    assert after.calls == [("decide", "approved", "sam", ""), ("execute",), ("finish", "done", "")]
