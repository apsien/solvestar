"""A conversation's life after its turns (DESIGN.md §11): the steps the worker's
ConversationWorkflow runs as activities.

- Answered by the AI, then quiet for the tenant's idle_hours: resolved, and filed in the
  helpdesk as a solved ticket (ai_resolved).
- Handed to the support team: the ticket is created if the handoff couldn't; the ticket is
  read every few minutes; with no reply from a person by the first-response deadline (in
  support hours), the customer is told it's still with the team, and the ticket gets a note;
  a solved ticket resolves the conversation.
- Resolved: the customer can reopen it within reopen_days (the agent does, on their next
  message); after that it's closed, and the thread's next message starts a new conversation.

Each step reads the conversation as it is now and does nothing if it changed meanwhile, so
it is safe to retry and safe to race with the customer's messages.
"""

import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from solvestar_api.agent.orders import Systems
from solvestar_api.agent.store import AgentStore
from solvestar_api.agent.support_hours import first_response_due
from solvestar_api.tenants.config import TenantConfig
from solvestar_db.models import Conversation
from solvestar_domain.errors import UpstreamError
from solvestar_telemetry import METER

logger = logging.getLogger(__name__)
# The reason recorded when the team's solved ticket resolves a conversation.
TEAM_SOLVED = "the support team solved the ticket."
_RESOLUTIONS = METER.create_counter(
    "resolutions", description="Conversations resolved: by the AI (idle) or by the team"
)

# Comments by these authors aren't a person on the support team replying.
NOT_A_PERSON = ("customer", "solvestar")
# The helpdesk's clock and the database's differ; a reply this much "before" the handoff
# still counts. Safe: until the handoff, a ticket has only SolveStar's and the customer's
# comments.
CLOCK_SKEW = timedelta(minutes=1)
STILL_WITH_THE_TEAM = (
    "Sorry for the wait: your request is still with our support team, and they'll reply by "
    "email as soon as they can."
)


@dataclass
class ConversationState:
    status: str
    # active or pending_approval: idle time left before it's resolved; resolved: time left
    # to reopen it. Seconds; 0 or less when it's due.
    wait_seconds: float


@dataclass
class TicketState:
    status: str | None  # None: no ticket (or it can't be found)
    replied: bool  # a person on the team commented since the handoff
    due_in: float | None  # seconds to the first-response deadline; None: no deadline
    missed: bool  # the missed deadline was already handled


class LifecycleSteps:
    def __init__(
        self,
        store: AgentStore,
        systems: Systems,
        tenants: dict[str, TenantConfig],
        ensure_ticket: Callable[[uuid.UUID], Awaitable[str | None]],
        file_resolved: Callable[[Conversation, str], Awaitable[None]],
    ):
        self._store = store
        self._systems = systems
        self._tenants = tenants
        self._ensure_ticket = ensure_ticket
        self._file_resolved = file_resolved

    async def state(self, conversation_id: str) -> ConversationState:
        conversation = await self._store.get(uuid.UUID(conversation_id))
        settings = self._tenants[conversation.tenant_id].conversations
        now = datetime.now(UTC)
        match conversation.status:
            case "active" | "pending_approval":
                last = await self._store.last_message_at(conversation.id) or conversation.started_at
                left = timedelta(hours=settings.idle_hours) - (now - last)
            case "resolved":
                resolved_at = conversation.resolved_at or now
                left = timedelta(days=settings.reopen_days) - (now - resolved_at)
            case _:
                left = timedelta(0)
        return ConversationState(conversation.status, left.total_seconds())

    async def resolve_idle(self, conversation_id: str) -> bool:
        """Resolves an active conversation that's been quiet for idle_hours."""
        state = await self.state(conversation_id)
        if state.status != "active" or state.wait_seconds > 0:
            return False
        conversation = await self._store.get(uuid.UUID(conversation_id))
        hours = self._tenants[conversation.tenant_id].conversations.idle_hours
        reason = f"no message for {hours:g} hours after the AI's answer."
        if await self._store.resolve(conversation.id, "active", "system", reason) is None:
            return False
        _RESOLUTIONS.add(1, _labels(conversation, "ai"))
        return True

    async def file_resolved(self, conversation_id: str) -> None:
        """The helpdesk's record of a conversation the AI resolved. Raises UpstreamError."""
        conversation = await self._store.get(uuid.UUID(conversation_id))
        await self._file_resolved(conversation, "Resolved by the AI")

    async def ensure_ticket(self, conversation_id: str) -> str | None:
        """Raises UpstreamError while the helpdesk doesn't answer."""
        return await self._ensure_ticket(uuid.UUID(conversation_id))

    async def ticket(self, conversation_id: str) -> TicketState:
        conversation = await self._store.get(uuid.UUID(conversation_id))
        helpdesk = self._systems.helpdesk(conversation.tenant_id)
        if helpdesk is None or conversation.helpdesk_ticket_id is None:
            return TicketState(None, False, None, False)
        ticket = await helpdesk.get_ticket(conversation.helpdesk_ticket_id)
        if ticket is None:
            return TicketState(None, False, None, False)
        since = await self._store.event_at(conversation.id, "conversation.escalated")
        since = since or conversation.started_at
        replied = any(
            c.author not in NOT_A_PERSON and c.created_at >= since - CLOCK_SKEW
            for c in ticket.comments
        )
        support = self._tenants[conversation.tenant_id].support
        due_in = None
        if support is not None:
            due_in = (first_response_due(since, support) - datetime.now(UTC)).total_seconds()
        missed_at = await self._store.event_at(conversation.id, "escalation.sla_missed")
        missed = missed_at is not None and missed_at >= since
        return TicketState(ticket.status, replied, due_in, missed)

    async def sla_missed(self, conversation_id: str) -> None:
        """Tells the customer it's still with the team, and notes it on the ticket; once."""
        state = await self.ticket(conversation_id)
        if state.missed:
            return
        conversation = await self._store.get(uuid.UUID(conversation_id))
        await self._store.audit(conversation, "system", "escalation.sla_missed", {})
        await self._store.add_message(conversation, "assistant", STILL_WITH_THE_TEAM)
        await self._note(conversation)
        await self._email(conversation)

    async def ticket_solved(self, conversation_id: str) -> bool:
        resolved = await self._store.resolve(
            uuid.UUID(conversation_id), "escalated", "system", TEAM_SOLVED
        )
        if resolved is None:
            return False
        _RESOLUTIONS.add(1, _labels(resolved, "team"))
        return True

    async def close(self, conversation_id: str) -> bool:
        conversation = await self._store.get(uuid.UUID(conversation_id))
        days = self._tenants[conversation.tenant_id].conversations.reopen_days
        return await self._store.close(conversation.id, timedelta(days=days))

    async def _note(self, conversation: Conversation) -> None:
        helpdesk = self._systems.helpdesk(conversation.tenant_id)
        if helpdesk is None or conversation.helpdesk_ticket_id is None:
            return
        try:
            await helpdesk.add_comment(
                conversation.helpdesk_ticket_id,
                "First-response deadline missed: the customer was told it's still with the team.",
                "solvestar",
            )
        except UpstreamError:
            logger.warning("Couldn't note the missed deadline on %s", conversation.id)

    async def _email(self, conversation: Conversation) -> None:
        notifications = self._systems.notifications(conversation.tenant_id)
        customer_id = await self._store.customer_id(conversation.id)
        if notifications is None or customer_id is None:
            return
        try:
            await notifications.send_message(
                customer_id, "Your request is still with our team", STILL_WITH_THE_TEAM
            )
        except UpstreamError:
            logger.warning("Couldn't email the customer of %s", conversation.id)


def _labels(conversation: Conversation, by: str) -> dict[str, str]:
    return {"tenant": conversation.tenant_id, "channel": conversation.channel, "by": by}
