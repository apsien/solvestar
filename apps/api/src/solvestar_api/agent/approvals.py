"""Approvals (DESIGN.md §9, §11): what happens after the policy sends an action for a
person's decision.

The executor records the approval and starts an ApprovalWorkflow in the worker
(TemporalApprovals). The workflow waits for a decision (`make approve` or `make reject`),
then runs the steps here as activities: record the decision, make an approved change once
(with the action's original key), and tell the customer the outcome in the chat and by
email. A refusal, no answer, or no decision in time hands the conversation to the support
team. Messages to the customer are templates, not model output.
"""

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from temporalio.client import Client

from solvestar_api.agent.orders import Systems
from solvestar_api.agent.store import AgentStore
from solvestar_db.models import Action, Approval, Conversation
from solvestar_domain.errors import UpstreamError

WORKFLOW = "ApprovalWorkflow"
DECIDE_SIGNAL = "decide"

# Hands the conversation to the support team: (conversation, actor, reason, summary), and
# returns the email address the team will reply to, if known (Agent.hand_over).
HandOver = Callable[[Conversation, str, str, str], Awaitable[str | None]]


@dataclass
class ApprovalInput:
    approval_id: str
    sla_seconds: float


@dataclass
class Decision:
    approved: bool
    by: str
    note: str | None = None


class TemporalApprovals:
    """Starts ApprovalWorkflows (ApprovalStarter). Connects on first use; raises if Temporal
    can't be reached, and the executor then hands the conversation to the support team."""

    CONNECT_TIMEOUT = timedelta(seconds=3)

    def __init__(self, address: str, namespace: str, task_queue: str):
        self._address, self._namespace, self._task_queue = address, namespace, task_queue
        self._client: Client | None = None

    async def client(self) -> Client:
        if self._client is None:
            self._client = await asyncio.wait_for(
                Client.connect(self._address, namespace=self._namespace),
                self.CONNECT_TIMEOUT.total_seconds(),
            )
        return self._client

    async def start(self, approval: Approval, sla: timedelta) -> None:
        client = await self.client()
        await asyncio.wait_for(
            client.start_workflow(
                WORKFLOW,
                ApprovalInput(str(approval.id), sla.total_seconds()),
                id=approval.workflow_id,
                task_queue=self._task_queue,
            ),
            self.CONNECT_TIMEOUT.total_seconds(),
        )


def describe(action: Action) -> str:
    """The change, for the customer: "refund $234.95 on order EO-101966"."""
    args = action.args
    match action.tool:
        case "cancel_order":
            return f"cancel order {action.order_id}"
        case "update_shipping_address":
            return f"change the shipping address of order {action.order_id}"
        case "create_return":
            return f"return items from order {action.order_id}"
        case "issue_refund":
            return f"refund ${args['amount']} on order {action.order_id}"
    return f"change order {action.order_id}"


def _done(action: Action, result: dict[str, Any]) -> str:
    match action.tool:
        case "cancel_order":
            return f"order {action.order_id} is cancelled and refunded in full"
        case "update_shipping_address":
            return f"the shipping address of order {action.order_id} is updated"
        case "create_return":
            return (
                f"the return for order {action.order_id} is started. Your return label: "
                f"{result.get('label_url')}"
            )
        case "issue_refund":
            return (
                f"${action.args['amount']} is refunded to your original payment method for "
                f"order {action.order_id}"
            )
    return f"order {action.order_id} is updated"


class ApprovalSteps:
    """The ApprovalWorkflow's activities, run in the worker."""

    def __init__(
        self,
        store: AgentStore,
        systems: Systems,
        execute: Callable[[Action, Conversation, str], Awaitable[dict[str, Any]]],
        hand_over: HandOver,
    ):
        self._store = store
        self._systems = systems
        self._execute = execute
        self._hand_over = hand_over

    async def decide(self, approval_id: str, status: str, actor: str, note: str | None) -> bool:
        """Records approved, rejected, or expired; False if already decided."""
        return await self._store.decide_approval(uuid.UUID(approval_id), status, actor, note)

    async def execute(self, approval_id: str) -> dict[str, Any]:
        """Makes the approved change. Raises ActionRejected or UpstreamError."""
        approval, action, conversation = await self._store.approval(uuid.UUID(approval_id))
        assert approval.decided_by is not None
        return await self._execute(action, conversation, approval.decided_by)

    async def finish(self, approval_id: str, outcome: str, detail: str | None = None) -> None:
        """Tells the customer the outcome, and hands the conversation to the support team if
        it isn't done. `outcome`: done, rejected, refused (by the store), no_answer, expired.
        Safe to retry: the conversation gets the message once."""
        approval, action, conversation = await self._store.approval(uuid.UUID(approval_id))
        what = describe(action)
        team = "I've passed it to our support team, who will reply by email."
        match outcome:
            case "done":
                result = action.result or {}
                message = (
                    "Good news: the store's team approved your request, and "
                    f"{_done(action, result)}."
                )
            case "rejected":
                message = (
                    f"The store's team reviewed your request to {what} and couldn't approve it."
                    + (f" Their note: {approval.note}" if approval.note else "")
                    + " If you have questions, reply here."
                )
            case "refused":
                message = (
                    f"Your request to {what} was approved, but the store's system couldn't "
                    f"complete it: {detail} {team}"
                )
            case "no_answer":
                message = (
                    f"Your request to {what} was approved, but we couldn't confirm that it "
                    f"went through, so we're checking. {team}"
                )
            case _:  # expired
                message = f"Your request to {what} is taking longer than expected to review. {team}"
        if outcome in ("refused", "no_answer", "expired") and conversation.status != "escalated":
            reasons = {
                "refused": f"An approved change couldn't be made: {detail}",
                "no_answer": "An approved change wasn't confirmed by the store's system.",
                "expired": "An approval wasn't decided in time.",
            }
            summary = (
                f"The customer asked to {what}, which needed approval (action {action.id}, "
                f"approval {approval.id}, status {approval.status}). {reasons[outcome]}"
            )
            await self._hand_over(conversation, "system", reasons[outcome][:500], summary)
        if await self._store.tell_outcome(approval.id, message):
            await self._email(conversation, action, message)

    async def _email(self, conversation: Conversation, action: Action, message: str) -> None:
        notifications = self._systems.notifications(conversation.tenant_id)
        customer_id = await self._store.customer_id(conversation.id)
        if notifications is None or customer_id is None:
            return
        subject = f"Your request about order {action.order_id}"
        try:
            await notifications.send_message(customer_id, subject, message)
        except UpstreamError:
            # The customer sees it in the chat; the email isn't retried, so it can't be sent
            # twice. Recorded for the team.
            await self._store.audit(
                conversation, "system", "approval.email_failed", {"order_id": action.order_id}
            )
