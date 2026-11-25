"""ShadowWorkflow in Temporal's time-skipping test environment, with activities that play the
database: the customer messages without a shadow reply, oldest first. The shadow turn
itself is tested against the database in apps/api/tests/test_shadow.py."""

import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import pytest
from temporalio import activity
from temporalio.client import Client
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from solvestar_api.agent.workflows import SHADOW_WORKFLOW, ConversationInput
from solvestar_worker.workflows import ShadowWorkflow

pytestmark = [pytest.mark.anyio, pytest.mark.timeout(60, method="thread")]

QUEUE = "test-shadow"


@pytest.fixture(scope="module")
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="module")
async def env() -> AsyncIterator[WorkflowEnvironment]:
    async with await WorkflowEnvironment.start_time_skipping() as env:
        yield env


@dataclass
class Messages:
    """The conversation's customer messages as the activities see them."""

    waiting: list[str] = field(default_factory=list)  # without a shadow reply, oldest first
    failing: set[str] = field(default_factory=set)  # their turns always fail
    calls: list[str] = field(default_factory=list)

    def activities(self) -> list[Callable[..., Any]]:
        @activity.defn(name="next_shadowed")
        async def next_shadowed(conversation_id: str) -> str | None:
            return self.waiting[0] if self.waiting else None

        @activity.defn(name="shadow_turn")
        async def shadow_turn(conversation_id: str, message_id: str) -> None:
            self.calls.append(f"turn:{message_id}")
            if message_id in self.failing:
                raise RuntimeError("the model didn't answer")
            self.waiting.remove(message_id)

        @activity.defn(name="shadow_failed")
        async def shadow_failed(conversation_id: str, message_id: str, reason: str) -> None:
            self.calls.append(f"failed:{message_id}")
            self.waiting.remove(message_id)

        return [next_shadowed, shadow_turn, shadow_failed]


async def _start(client: Client, conversation_id: str) -> Any:
    return await client.start_workflow(
        SHADOW_WORKFLOW,
        ConversationInput(conversation_id),
        id=f"shadow-{conversation_id}",
        task_queue=QUEUE,
        start_signal="message",
    )


async def test_works_each_message_in_turn_and_records_a_turn_that_fails(
    env: WorkflowEnvironment,
) -> None:
    messages = Messages(waiting=["m1", "m2", "m3"], failing={"m2"})
    conversation_id = str(uuid.uuid4())
    async with Worker(
        env.client, task_queue=QUEUE, workflows=[ShadowWorkflow], activities=messages.activities()
    ):
        handle = await _start(env.client, conversation_id)
        result = await handle.result()

    assert result == "idle"  # a day without a new message
    assert messages.calls == ["turn:m1", "turn:m2", "turn:m2", "failed:m2", "turn:m3"]
    assert messages.waiting == []


async def test_a_new_message_wakes_it(env: WorkflowEnvironment) -> None:
    messages = Messages(waiting=["m1"])
    conversation_id = str(uuid.uuid4())
    async with Worker(
        env.client, task_queue=QUEUE, workflows=[ShadowWorkflow], activities=messages.activities()
    ):
        handle = await _start(env.client, conversation_id)
        await env.sleep(timedelta(hours=1))
        messages.waiting.append("m2")
        await _start(env.client, conversation_id)  # signal-with-start, as the api sends it
        await handle.result()

    assert messages.calls == ["turn:m1", "turn:m2"]
