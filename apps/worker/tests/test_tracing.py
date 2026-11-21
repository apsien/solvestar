"""Tracing through Temporal (item 4.1): with the tracing interceptor on the client, a
workflow started inside a span, and its activities, are in that span's trace, the
sandboxed workflow included."""

import uuid
from collections.abc import AsyncIterator
from datetime import timedelta

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from temporalio import activity
from temporalio.client import Client
from temporalio.contrib.opentelemetry import TracingInterceptor
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from solvestar_api.agent.approvals import DECIDE_SIGNAL, ApprovalInput, Decision
from solvestar_telemetry import TRACER
from solvestar_worker.workflows import ApprovalWorkflow

pytestmark = pytest.mark.anyio

QUEUE = "test-tracing"


@pytest.fixture(scope="module")
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="module")
async def env() -> AsyncIterator[WorkflowEnvironment]:
    async with await WorkflowEnvironment.start_time_skipping() as env:
        yield env


async def test_a_workflow_and_its_activities_are_in_the_callers_trace(
    env: WorkflowEnvironment, spans: InMemorySpanExporter
) -> None:
    seen: list[tuple[str, int]] = []  # (activity, trace id)

    @activity.defn(name="decide")
    async def decide(approval_id: str, status: str, actor: str, note: str | None) -> bool:
        seen.append(("decide", trace.get_current_span().get_span_context().trace_id))
        return True

    @activity.defn(name="finish")
    async def finish(approval_id: str, outcome: str, detail: str | None) -> None:
        seen.append(("finish", trace.get_current_span().get_span_context().trace_id))

    config = env.client.config()
    config["interceptors"] = [TracingInterceptor()]
    client = Client(**config)
    approval_id = str(uuid.uuid4())
    async with Worker(
        client, task_queue=QUEUE, workflows=[ApprovalWorkflow], activities=[decide, finish]
    ):
        with TRACER.start_as_current_span("POST /console/approvals") as request:
            handle = await client.start_workflow(
                ApprovalWorkflow.run,
                ApprovalInput(approval_id, timedelta(hours=24).total_seconds()),
                id=f"approval-{approval_id}",
                task_queue=QUEUE,
            )
            await handle.signal(DECIDE_SIGNAL, Decision(approved=False, by="sam"))
        assert await handle.result() == "rejected"

    trace_id = request.get_span_context().trace_id
    assert seen == [("decide", trace_id), ("finish", trace_id)]
    names = {span.name for span in spans.get_finished_spans()}
    assert {"StartWorkflow:ApprovalWorkflow", "RunWorkflow:ApprovalWorkflow"} <= names
    assert "RunActivity:decide" in names
