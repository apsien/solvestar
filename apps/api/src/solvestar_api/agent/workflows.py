"""The api's side of the worker's workflows (DESIGN.md §11): starting an ApprovalWorkflow,
telling a conversation's ConversationWorkflow what happened (signal-with-start, so the
first event starts it), and a shadowed conversation's ShadowWorkflow that it has a new
message for the AI to work (item 5.1).

Temporal being down never fails a chat turn: starting an approval raises, and the executor
hands the conversation to the support team instead; a conversation event that can't be sent
is logged, and the conversation then stays as it is (not resolved or closed on its own; a
handoff's ticket is retried on the customer's next message, as before).
"""

import asyncio
import logging
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Literal, Protocol

from temporalio.client import Client
from temporalio.contrib.opentelemetry import TracingInterceptor

from solvestar_api.agent.actions import ApprovalStarter
from solvestar_api.agent.approvals import DECIDE_SIGNAL, ApprovalInput, Decision
from solvestar_api.agent.approvals import WORKFLOW as APPROVAL_WORKFLOW
from solvestar_db.models import Approval

logger = logging.getLogger(__name__)

CONVERSATION_WORKFLOW = "ConversationWorkflow"
# message: the AI answered a turn (the idle timer starts again); escalated: handed to the
# support team (its ticket and first-response deadline are followed); ticket_changed: the
# helpdesk says its ticket changed (read it now rather than at the next poll); email: an
# email to answer, or a reply to send (item 3.2).
Event = Literal["message", "escalated", "ticket_changed", "email"]


@dataclass
class ConversationInput:
    conversation_id: str


def conversation_workflow_id(conversation_id: uuid.UUID | str) -> str:
    return f"conversation-{conversation_id}"


SHADOW_WORKFLOW = "ShadowWorkflow"


def shadow_workflow_id(conversation_id: uuid.UUID | str) -> str:
    return f"shadow-{conversation_id}"


class Workflows(ApprovalStarter, Protocol):
    async def conversation_event(self, conversation_id: uuid.UUID, event: Event) -> None:
        """Never raises."""
        ...

    async def shadow_event(self, conversation_id: uuid.UUID) -> None:
        """A new message in a shadowed conversation, for the AI's shadow turn. Never raises:
        a message missed here is worked with the conversation's next one."""
        ...


class TemporalWorkflows:
    """Connects on first use, with a short timeout."""

    TIMEOUT = timedelta(seconds=3)

    def __init__(self, address: str, namespace: str, task_queue: str):
        self._address, self._namespace, self._task_queue = address, namespace, task_queue
        self._client: Client | None = None

    async def client(self) -> Client:
        if self._client is None:
            self._client = await asyncio.wait_for(
                Client.connect(
                    self._address,
                    namespace=self._namespace,
                    interceptors=[TracingInterceptor()],
                ),
                self.TIMEOUT.total_seconds(),
            )
        return self._client

    async def start(self, approval: Approval, sla: timedelta) -> None:
        client = await self.client()
        await asyncio.wait_for(
            client.start_workflow(
                APPROVAL_WORKFLOW,
                ApprovalInput(str(approval.id), sla.total_seconds()),
                id=approval.workflow_id,
                task_queue=self._task_queue,
            ),
            self.TIMEOUT.total_seconds(),
        )

    async def decide(self, workflow_id: str, decision: Decision) -> None:
        """A person's decision for an approval's workflow (the console, `make approve`).
        Raises if Temporal can't be reached."""
        client = await self.client()
        await asyncio.wait_for(
            client.get_workflow_handle(workflow_id).signal(DECIDE_SIGNAL, decision),
            self.TIMEOUT.total_seconds(),
        )

    async def email_arrived(self, conversation_id: uuid.UUID) -> None:
        """An email for the conversation to answer (email/routes.py). Raises if Temporal
        can't be reached, so the delivery is tried again."""
        client = await self.client()
        await asyncio.wait_for(
            client.start_workflow(
                CONVERSATION_WORKFLOW,
                ConversationInput(str(conversation_id)),
                id=conversation_workflow_id(conversation_id),
                task_queue=self._task_queue,
                start_signal="email",
            ),
            self.TIMEOUT.total_seconds(),
        )

    async def conversation_event(self, conversation_id: uuid.UUID, event: Event) -> None:
        try:
            client = await self.client()
            await asyncio.wait_for(
                client.start_workflow(
                    CONVERSATION_WORKFLOW,
                    ConversationInput(str(conversation_id)),
                    id=conversation_workflow_id(conversation_id),
                    task_queue=self._task_queue,
                    start_signal=event,
                ),
                self.TIMEOUT.total_seconds(),
            )
        except Exception:
            logger.warning(
                "Couldn't send %s to conversation %s", event, conversation_id, exc_info=True
            )

    async def shadow_event(self, conversation_id: uuid.UUID) -> None:
        try:
            client = await self.client()
            await asyncio.wait_for(
                client.start_workflow(
                    SHADOW_WORKFLOW,
                    ConversationInput(str(conversation_id)),
                    id=shadow_workflow_id(conversation_id),
                    task_queue=self._task_queue,
                    start_signal="message",
                ),
                self.TIMEOUT.total_seconds(),
            )
        except Exception:
            logger.warning(
                "Couldn't start the shadow turn for conversation %s",
                conversation_id,
                exc_info=True,
            )
