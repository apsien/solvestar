"""ConversationWorkflow in Temporal's time-skipping test environment, with activities that
play the database: they keep the conversation's status and record their calls. The steps
themselves are tested against the database in apps/api/tests/test_lifecycle.py."""

import asyncio
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from temporalio import activity
from temporalio.client import Client, WorkflowHandle, WorkflowHistory
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker

from solvestar_api.agent.lifecycle import ConversationState, TicketState
from solvestar_api.agent.workflows import ConversationInput
from solvestar_api.email.replies import EmailWork
from solvestar_worker.workflows import ConversationWorkflow

# "thread": a hang inside the Temporal SDK's native code is stopped too, with every
# thread's stack printed.
pytestmark = [pytest.mark.anyio, pytest.mark.timeout(60, method="thread")]

HISTORIES = Path(__file__).parent / "histories"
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
    # Emails to answer, by id, oldest first; an answered one's reply is then sent.
    emails: list[EmailWork] = field(default_factory=list)
    answer_failures: int = 0  # answer_email fails this often first
    # Called while the workflow reads the status (as an email arrives meanwhile).
    on_state: Callable[[], Any] | None = None
    send_failures: int = 0  # send_email fails this often first

    def activities(self) -> list[Callable[..., Any]]:
        @activity.defn(name="state")
        async def state(conversation_id: str) -> ConversationState:
            self.calls.append(f"state:{self.status}")
            if self.on_state is not None:
                callback, self.on_state = self.on_state, None
                await callback()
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

        @activity.defn(name="next_email")
        async def next_email(conversation_id: str) -> EmailWork:
            return self.emails[0] if self.emails else EmailWork("none")

        @activity.defn(name="answer_email")
        async def answer_email(email_id: str) -> None:
            self.calls.append(f"answer:{email_id}")
            if self.answer_failures:
                self.answer_failures -= 1
                raise RuntimeError("the gateway didn't answer")
            self.emails[0] = EmailWork("send", f"{email_id}-reply")

        @activity.defn(name="send_email")
        async def send_email(email_id: str) -> None:
            self.calls.append(f"send:{email_id}")
            if self.send_failures:
                self.send_failures -= 1
                raise RuntimeError("SMTP didn't answer")
            self.emails.pop(0)

        @activity.defn(name="answer_failed")
        async def answer_failed(email_id: str) -> None:
            self.calls.append(f"answer_failed:{email_id}")
            self.emails.pop(0)

        @activity.defn(name="send_failed")
        async def send_failed(email_id: str) -> None:
            self.calls.append(f"send_failed:{email_id}")
            self.emails.pop(0)

        return [
            next_email,
            answer_email,
            send_email,
            answer_failed,
            send_failed,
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


async def test_emails_are_answered_in_order_and_their_replies_sent(
    env: WorkflowEnvironment,
) -> None:
    conversation = Conversation(emails=[EmailWork("answer", "e1"), EmailWork("answer", "e2")])
    async with _worker(env.client, conversation):
        handle = await _start(env.client, "email")

        assert await handle.result() == "closed"
    assert conversation.calls[:5] == [
        "answer:e1",
        "send:e1-reply",
        "answer:e2",
        "send:e2-reply",
        "state:active",
    ]


async def test_sending_is_retried_until_it_works(env: WorkflowEnvironment) -> None:
    conversation = Conversation(emails=[EmailWork("send", "r1")], send_failures=3)
    async with _worker(env.client, conversation):
        handle = await _start(env.client, "email")

        assert await handle.result() == "closed"
    assert conversation.calls[:5] == ["send:r1"] * 4 + ["state:active"]


async def test_a_reply_that_cant_be_sent_for_a_day_goes_to_the_team(
    env: WorkflowEnvironment,
) -> None:
    conversation = Conversation(emails=[EmailWork("send", "r1")], send_failures=10_000)
    async with _worker(env.client, conversation):
        handle = await _start(env.client, "email")

        assert await handle.result() == "closed"
    sends = conversation.calls.count("send:r1")
    assert 20 < sends < 40  # every 30 s at first, then at most hourly
    assert "send_failed:r1" in conversation.calls


async def test_an_email_the_agent_cant_answer_goes_to_the_team(env: WorkflowEnvironment) -> None:
    conversation = Conversation(emails=[EmailWork("answer", "e1")], answer_failures=5)
    async with _worker(env.client, conversation):
        handle = await _start(env.client, "email")

        assert await handle.result() == "closed"
    assert conversation.calls[:3] == ["answer:e1", "answer:e1", "answer_failed:e1"]


async def test_an_email_while_escalated_is_answered_and_the_ticket_followed_again(
    env: WorkflowEnvironment,
) -> None:
    conversation = Conversation(
        status="escalated", tickets=[_open(replied=True, due_in=None), SOLVED]
    )
    async with _worker(env.client, conversation):
        handle = await _start(env.client, "escalated")
        while "ticket:open" not in conversation.calls:
            await asyncio.sleep(0.05)

        conversation.emails.append(EmailWork("answer", "e1"))
        await handle.signal("email")
        async with asyncio.timeout(10):
            while "ticket_solved" not in conversation.calls:
                await asyncio.sleep(0.05)

        await handle.terminate()
    answered = conversation.calls.index("answer:e1")
    assert conversation.calls[answered : answered + 4] == [
        "answer:e1",
        "send:e1-reply",
        "state:escalated",
        "ensure_ticket",
    ]


async def test_a_workflow_from_before_email_replays_unchanged() -> None:
    # Recorded with the workflow as it was before item 3.2: escalated, a ticket change, the
    # ticket solved, then resolved and closed. Workflows running when the worker is
    # upgraded continue from histories like it.
    history = WorkflowHistory.from_json(
        "conversation-before-email",
        (HISTORIES / "conversation_before_email.json").read_text(),
    )

    await Replayer(workflows=[ConversationWorkflow]).replay_workflow(history)


async def test_an_email_that_arrives_while_the_status_is_read_is_answered(
    env: WorkflowEnvironment,
) -> None:
    # The email comes after the workflow found none waiting and before it starts its idle
    # wait: it must still be answered, not wait a day for the next signal.
    conversation = Conversation(emails=[EmailWork("answer", "e1")])
    handles: list[WorkflowHandle[Any, str]] = []

    async def arrives() -> None:
        conversation.emails.append(EmailWork("answer", "e2"))
        await handles[0].signal("email")

    async with _worker(env.client, conversation):
        handles.append(await _start(env.client, "email"))
        conversation.on_state = arrives
        async with asyncio.timeout(10):  # time doesn't skip here: no day-long wait
            while "send:e2-reply" not in conversation.calls:
                await asyncio.sleep(0.05)
        await handles[0].terminate()

    assert conversation.calls[:6] == [
        "answer:e1",
        "send:e1-reply",
        "state:active",
        "answer:e2",
        "send:e2-reply",
        "state:active",
    ]
