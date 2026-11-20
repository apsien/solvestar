"""ConversationWorkflow in Temporal's time-skipping test environment, with activities that
play the database: they keep the conversation's status and record their calls. The steps
themselves are tested against the database in apps/api/tests/test_lifecycle.py."""

import asyncio
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import pytest
from temporalio import activity
from temporalio.client import Client, WorkflowHandle
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from solvestar_api.agent.lifecycle import ConversationState, TicketState
from solvestar_api.agent.workflows import ConversationInput
from solvestar_worker.workflows import ConversationWorkflow

# "thread": a hang inside the Temporal SDK's native code is stopped too, with every
# thread's stack printed.
pytestmark = [pytest.mark.anyio, pytest.mark.timeout(60, method="thread")]

QUEUE = "test-conversations"
IDLE = timedelta(hours=24).total_seconds()
REOPEN = timedelta(days=7).total_seconds()


@pytest.fixture(scope="module")
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="module")
async def env() -> AsyncIterator[WorkflowEnvironment]:
    async with await WorkflowEnvironment.start_time_skipping() as env:
        yield env


@dataclass
class Conversation:
    """The conversation as the activities see it."""

    status: str = "active"
    ticket_failures: int = 0  # ensure_ticket fails this often first
    helpdesk: bool = True
    tickets: list[TicketState] = field(default_factory=list)  # what `ticket` returns, in turn
    calls: list[str] = field(default_factory=list)

    def activities(self) -> list[Callable[..., Any]]:
        @activity.defn(name="state")
        async def state(conversation_id: str) -> ConversationState:
            self.calls.append(f"state:{self.status}")
            wait = REOPEN if self.status == "resolved" else IDLE
            return ConversationState(self.status, wait)

        @activity.defn(name="resolve_idle")
        async def resolve_idle(conversation_id: str) -> bool:
            self.calls.append("resolve_idle")
            if self.status != "active":
                return False
            self.status = "resolved"
            return True

        @activity.defn(name="file_resolved")
        async def file_resolved(conversation_id: str) -> None:
            self.calls.append("file_resolved")

        @activity.defn(name="ensure_ticket")
        async def ensure_ticket(conversation_id: str) -> str | None:
            self.calls.append("ensure_ticket")
            if self.ticket_failures:
                self.ticket_failures -= 1
                raise RuntimeError("the helpdesk didn't answer")
            return "5001" if self.helpdesk else None

        @activity.defn(name="ticket")
        async def ticket(conversation_id: str) -> TicketState:
            state = self.tickets.pop(0)
            self.calls.append(f"ticket:{state.status}")
            return state

        @activity.defn(name="sla_missed")
        async def sla_missed(conversation_id: str) -> None:
            self.calls.append("sla_missed")

        @activity.defn(name="ticket_solved")
        async def ticket_solved(conversation_id: str) -> bool:
            self.calls.append("ticket_solved")
            self.status = "resolved"
            return True

        @activity.defn(name="close")
        async def close(conversation_id: str) -> bool:
            self.calls.append("close")
            self.status = "closed"
            return True

        return [
            state,
            resolve_idle,
            file_resolved,
            ensure_ticket,
            ticket,
            sla_missed,
            ticket_solved,
            close,
        ]

    async def read(self) -> None:
        """Waits until the workflow has read the status (it is then waiting)."""
        while not self.calls:
            await asyncio.sleep(0.05)


def _worker(client: Client, conversation: Conversation) -> Worker:
    return Worker(
        client,
        task_queue=QUEUE,
        workflows=[ConversationWorkflow],
        activities=conversation.activities(),
    )


async def _start(client: Client, signal: str = "message") -> WorkflowHandle[Any, str]:
    conversation_id = str(uuid.uuid4())
    return await client.start_workflow(
        ConversationWorkflow.run,
        ConversationInput(conversation_id),
        id=f"conversation-{conversation_id}",
        task_queue=QUEUE,
        start_signal=signal,
    )


def _open(replied: bool = False, due_in: float | None = 3600, missed: bool = False) -> TicketState:
    return TicketState("open", replied, due_in, missed)


SOLVED = TicketState("solved", True, None, False)


async def test_quiet_for_a_day_is_resolved_then_closed_after_a_week(
    env: WorkflowEnvironment,
) -> None:
    conversation = Conversation()
    async with _worker(env.client, conversation):
        handle = await _start(env.client)

        assert await handle.result() == "closed"
    assert conversation.calls == [
        "state:active",
        "resolve_idle",
        "file_resolved",
        "state:resolved",
        "close",
        "state:closed",
    ]


async def test_a_message_while_resolved_reopens_and_the_idle_wait_starts_again(
    env: WorkflowEnvironment,
) -> None:
    conversation = Conversation(status="resolved")
    async with _worker(env.client, conversation):
        handle = await _start(env.client)
        await conversation.read()
        conversation.status = "active"  # the agent reopens it on the customer's message
        await handle.signal("message")

        assert await handle.result() == "closed"
    assert conversation.calls[0] == "state:resolved"
    assert conversation.calls[1:] == [
        "state:active",
        "resolve_idle",
        "file_resolved",
        "state:resolved",
        "close",
        "state:closed",
    ]


async def test_waiting_for_approval_is_not_resolved(env: WorkflowEnvironment) -> None:
    conversation = Conversation(status="pending_approval")
    async with _worker(env.client, conversation):
        handle = await _start(env.client)
        await conversation.read()
        conversation.status = "active"  # decided, with no message: idle from here
        await handle.signal("message")

        assert await handle.result() == "closed"
    assert conversation.calls[:3] == ["state:pending_approval", "state:active", "resolve_idle"]


async def test_an_escalation_follows_its_ticket_until_solved(env: WorkflowEnvironment) -> None:
    # The handoff couldn't create the ticket; no reply by the deadline; then solved.
    conversation = Conversation(
        status="escalated",
        ticket_failures=2,
        tickets=[_open(due_in=3600), _open(due_in=-1), _open(missed=True), SOLVED],
    )
    async with _worker(env.client, conversation):
        handle = await _start(env.client, "escalated")

        assert await handle.result() == "closed"
    assert conversation.calls == [
        "state:escalated",
        "ensure_ticket",
        "ensure_ticket",
        "ensure_ticket",
        "ticket:open",
        "ticket:open",
        "sla_missed",
        "ticket:open",
        "ticket:solved",
        "ticket_solved",
        "state:resolved",
        "close",
        "state:closed",
    ]


async def test_a_reply_by_the_deadline_is_not_a_missed_deadline(env: WorkflowEnvironment) -> None:
    conversation = Conversation(
        status="escalated", tickets=[_open(replied=True, due_in=-100), SOLVED]
    )
    async with _worker(env.client, conversation):
        handle = await _start(env.client, "escalated")

        assert await handle.result() == "closed"
    assert "sla_missed" not in conversation.calls


async def test_without_a_helpdesk_an_escalation_ends_the_workflow(
    env: WorkflowEnvironment,
) -> None:
    conversation = Conversation(status="escalated", helpdesk=False)
    async with _worker(env.client, conversation):
        handle = await _start(env.client, "escalated")

        assert await handle.result() == "no_helpdesk"


async def test_a_ticket_change_has_the_ticket_read_straight_away(
    env: WorkflowEnvironment,
) -> None:
    # A reply came, so nothing is due: the next read would be in 15 minutes. Time only
    # skips ahead while a test waits for a result, so here it doesn't: the ticket is read
    # again only because of the signal (a helpdesk webhook).
    conversation = Conversation(
        status="escalated", tickets=[_open(replied=True, due_in=None), SOLVED]
    )
    async with _worker(env.client, conversation):
        handle = await _start(env.client, "escalated")
        while "ticket:open" not in conversation.calls:
            await asyncio.sleep(0.05)

        await handle.signal("ticket_changed")
        async with asyncio.timeout(10):
            while "ticket_solved" not in conversation.calls:
                await asyncio.sleep(0.05)

        await handle.terminate()
