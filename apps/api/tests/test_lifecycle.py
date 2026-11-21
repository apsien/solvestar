"""A conversation's life after its turns (DESIGN.md §11): the steps the worker's
ConversationWorkflow runs, against the database, and the agent's part (reopening, telling the
workflow). The workflow around the steps is tested in apps/worker."""

import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from agent_fakes import CUSTOMER, FakeSystems, ScriptedGateway, answer
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, select, update
from sqlalchemy import text as sql
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from solvestar_api.agent.agent import Agent, AgentEvent, TurnDone
from solvestar_api.agent.lifecycle import STILL_WITH_THE_TEAM, LifecycleSteps
from solvestar_api.agent.store import AgentStore
from solvestar_api.agent.support_hours import first_response_due
from solvestar_api.retrieval.search import Retriever
from solvestar_api.settings import Settings
from solvestar_api.tenants.config import load_tenant_configs
from solvestar_db.models import Approval, Conversation, Message
from solvestar_db.scope import sessions, tenant_scope
from solvestar_domain.channels import InboundMessage

pytestmark = pytest.mark.anyio

REPO_ROOT = Path(__file__).parents[3]
ALEMBIC_INI = Path(__file__).parents[1] / "alembic.ini"
TENANT = "eastwind-outdoor"
# Metrics (DESIGN.md §16.2): (attributes, value) pairs.
Points = Callable[[str], list[tuple[dict[str, Any], float]]]
TENANTS = {c.id: c for c in load_tenant_configs(REPO_ROOT / "config" / "tenants")}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def scope() -> Iterator[None]:
    """Each test works in the store's tenant scope, as a request or command for it does."""
    with tenant_scope(TENANT):
        yield


@pytest.fixture(scope="module")
def database_url(make_database: Callable[[str], str]) -> str:
    url = make_database("solvestar_lifecycle_test")
    config = Config(ALEMBIC_INI)
    config.attributes["database_url"] = url
    command.upgrade(config, "head")
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(
            sql("INSERT INTO tenants (id, name, config_version) VALUES (:id, :id, 1)"),
            {"id": TENANT},
        )
    engine.dispose()
    return url


@pytest.fixture
async def engine(database_url: str) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(database_url)
    yield engine
    await engine.dispose()


@dataclass
class FakeWorkflows:
    events: list[tuple[uuid.UUID, str]] = field(default_factory=list)

    async def start(self, approval: Approval, sla: timedelta) -> None:
        pass

    async def conversation_event(self, conversation_id: uuid.UUID, event: str) -> None:
        self.events.append((conversation_id, event))


@dataclass
class Setup:
    agent: Agent
    store: AgentStore
    steps: LifecycleSteps
    systems: FakeSystems
    gateway: ScriptedGateway
    workflows: FakeWorkflows


def _setup(engine: AsyncEngine) -> Setup:
    systems, gateway, workflows = FakeSystems(), ScriptedGateway(), FakeWorkflows()
    client = gateway.client()
    agent = Agent(
        engine,
        client,
        Retriever(engine, client, min_relevance=0.3),
        systems,
        TENANTS,
        Settings(prompts_dir=REPO_ROOT / "config" / "prompts"),
        workflows,
    )
    store = AgentStore(sessions(engine))
    steps = LifecycleSteps(store, systems, TENANTS, agent.ensure_ticket, agent.file_resolved)
    return Setup(agent, store, steps, systems, gateway, workflows)


async def _turn(setup: Setup, ref: str, text: str, reply: str = "Happy to help.") -> TurnDone:
    setup.gateway.replies.append(answer(reply))
    inbound = InboundMessage(tenant_id=TENANT, channel="chat", conversation_ref=ref, text=text)
    events: list[AgentEvent] = [e async for e in setup.agent.handle_message(inbound)]
    done = events[-1]
    assert isinstance(done, TurnDone)
    return done


def _ref() -> str:
    return f"test-{uuid.uuid4().hex[:8]}"


async def _age(engine: AsyncEngine, conversation_id: uuid.UUID, hours: float) -> None:
    """Moves the conversation's messages and resolution into the past (audit events are
    append-only)."""
    ago = timedelta(hours=hours)
    async with engine.begin() as conn:
        await conn.execute(
            update(Message)
            .where(Message.conversation_id == conversation_id)
            .values(created_at=Message.created_at - ago)
        )
        await conn.execute(
            update(Conversation)
            .where(Conversation.id == conversation_id, Conversation.resolved_at.is_not(None))
            .values(resolved_at=Conversation.resolved_at - ago)
        )


async def _bodies(engine: AsyncEngine, conversation_id: uuid.UUID) -> list[tuple[str, str]]:
    async with engine.connect() as conn:
        rows = await conn.execute(
            select(Message.role, Message.body)
            .where(Message.conversation_id == conversation_id)
            .order_by(Message.created_at, Message.id)
        )
        return [(role, body) for role, body in rows]


async def test_a_quiet_answered_conversation_is_resolved_and_filed(
    engine: AsyncEngine, metrics: Points
) -> None:
    setup = _setup(engine)
    done = await _turn(setup, _ref(), "How long do returns take?")
    cid = str(done.conversation_id)

    assert setup.workflows.events == [(done.conversation_id, "message")]
    state = await setup.steps.state(cid)
    # The database's clock and this one's can differ by a fraction of a second.
    assert state.status == "active" and 23.9 * 3600 < state.wait_seconds <= 24 * 3600 + 5
    assert not await setup.steps.resolve_idle(cid)  # not quiet long enough

    await _age(engine, done.conversation_id, 25)
    assert await setup.steps.resolve_idle(cid)
    assert not await setup.steps.resolve_idle(cid)  # already resolved
    assert metrics("resolutions") == [({"tenant": TENANT, "channel": "chat", "by": "ai"}, 1)]
    await setup.steps.file_resolved(cid)

    conversation = await setup.store.get(done.conversation_id)
    assert conversation.status == "resolved" and conversation.resolved_at is not None
    (ticket,) = setup.systems.helpdesk_system.tickets.values()
    assert ticket["status"] == "solved"
    assert "ai_resolved" in ticket["tags"] and "ai_escalated" not in ticket["tags"]
    assert "How long do returns take?" in ticket["body"]
    assert ("system", "Resolved: no message for 24 hours after the AI's answer.") in await _bodies(
        engine, done.conversation_id
    )


async def test_a_resolved_conversation_reopens_then_closes(engine: AsyncEngine) -> None:
    setup = _setup(engine)
    ref = _ref()
    first = await _turn(setup, ref, "Do you ship to Canada?")
    await _age(engine, first.conversation_id, 25)
    await setup.steps.resolve_idle(str(first.conversation_id))

    again = await _turn(setup, ref, "One more question")  # within the reopen window

    assert again.conversation_id == first.conversation_id
    assert (await setup.store.get(first.conversation_id)).status == "active"
    assert ("system", "Reopened: the customer wrote again.") in await _bodies(
        engine, first.conversation_id
    )
    cid = str(first.conversation_id)
    await _age(engine, first.conversation_id, 25)
    assert await setup.steps.resolve_idle(cid)
    assert not await setup.steps.close(cid)  # the window has just started
    await _age(engine, first.conversation_id, 8 * 24)
    assert (await setup.steps.state(cid)).wait_seconds < 0
    assert await setup.steps.close(cid)

    closed = await setup.store.get(first.conversation_id)
    assert (closed.status, closed.closed_at is not None) == ("closed", True)
    later = await _turn(setup, ref, "Hello again")  # the same thread: a new conversation
    assert later.conversation_id != first.conversation_id
    assert await setup.store.find(TENANT, "chat", ref) is not None


async def test_an_escalation_retries_its_ticket_and_follows_the_deadline(
    engine: AsyncEngine, metrics: Points
) -> None:
    setup = _setup(engine)
    helpdesk = setup.systems.helpdesk_system
    ref = _ref()
    await _turn(setup, ref, "Hi")
    conversation = await setup.store.find(TENANT, "chat", ref)
    assert conversation is not None
    cid = str(conversation.id)
    helpdesk.down = True
    await setup.agent.hand_over(conversation, "ai", "Customer asked for a person.", "Summary")
    assert (conversation.id, "escalated") in setup.workflows.events
    assert helpdesk.tickets == {}

    helpdesk.down = False
    ticket_id = await setup.steps.ensure_ticket(cid)
    assert ticket_id is not None and await setup.steps.ensure_ticket(cid) == ticket_id
    assert list(helpdesk.tickets) == [ticket_id]

    state = await setup.steps.ticket(cid)
    escalated_at = await setup.store.event_at(conversation.id, "conversation.escalated")
    assert escalated_at is not None and TENANTS[TENANT].support is not None
    due = first_response_due(escalated_at, TENANTS[TENANT].support)
    assert state.status == "open" and not state.replied and not state.missed
    assert state.due_in == pytest.approx((due - datetime.now(UTC)).total_seconds(), abs=5)

    # No reply by the deadline: the customer is told once, and the ticket gets a note.
    setup.systems.notifications_system.messages.clear()
    async with engine.begin() as conn:  # identify the customer, for the email
        customer = await conn.scalar(
            sql(
                "INSERT INTO customers_ref (id, tenant_id, external_customer_id, "
                "verification_state) VALUES (:id, :t, :c, 'order') RETURNING id"
            ),
            {"id": uuid.uuid4(), "t": TENANT, "c": CUSTOMER.id},
        )
        await conn.execute(
            update(Conversation)
            .where(Conversation.id == conversation.id)
            .values(customer_ref_id=customer)
        )
    await setup.steps.sla_missed(cid)
    await setup.steps.sla_missed(cid)
    bodies = await _bodies(engine, conversation.id)
    assert bodies.count(("assistant", STILL_WITH_THE_TEAM)) == 1
    assert [s for _, s, _ in setup.systems.notifications_system.messages] == [
        "Your request is still with our team"
    ]
    notes = [
        body for author, body in helpdesk.tickets[ticket_id]["comments"] if author == "solvestar"
    ]
    assert notes == [
        "First-response deadline missed: the customer was told it's still with the team."
    ]
    assert (await setup.steps.ticket(cid)).missed

    # A person replies, then solves it.
    await helpdesk.add_comment(ticket_id, "We're on it.", "agent")
    assert (await setup.steps.ticket(cid)).replied
    helpdesk.tickets[ticket_id]["status"] = "solved"
    assert (await setup.steps.ticket(cid)).status == "solved"
    assert await setup.steps.ticket_solved(cid)
    assert (await setup.store.get(conversation.id)).status == "resolved"
    assert metrics("resolutions") == [({"tenant": TENANT, "channel": "chat", "by": "team"}, 1)]


async def test_a_handoff_after_the_ai_resolved_reuses_its_ticket(engine: AsyncEngine) -> None:
    setup = _setup(engine)
    ref = _ref()
    done = await _turn(setup, ref, "Where is my order?")
    await _age(engine, done.conversation_id, 25)
    await setup.steps.resolve_idle(str(done.conversation_id))
    await setup.steps.file_resolved(str(done.conversation_id))
    await _turn(setup, ref, "It still hasn't come")  # reopened

    conversation = await setup.store.get(done.conversation_id)
    await setup.agent.hand_over(conversation, "ai", "Lost package.", "Summary")

    ((ticket_id, ticket),) = setup.systems.helpdesk_system.tickets.items()
    assert ticket["status"] == "open"
    assert "Reason for the handoff: Lost package." in ticket["comments"][-1][1]
    assert (await setup.store.get(done.conversation_id)).helpdesk_ticket_id == ticket_id


async def test_the_state_of_each_status(engine: AsyncEngine) -> None:
    setup = _setup(engine)
    done = await _turn(setup, _ref(), "Hi")
    async with engine.begin() as conn:
        await conn.execute(
            update(Conversation)
            .where(Conversation.id == done.conversation_id)
            .values(status="pending_approval")
        )

    state = await setup.steps.state(str(done.conversation_id))
    assert state.status == "pending_approval" and state.wait_seconds > 0
    assert not await setup.steps.resolve_idle(str(done.conversation_id))
