"""Shadow mode and rollout stages (item 5.1): the stage that applies, a shadowed conversation
handed to the team with nothing from the AI, the AI's turn in its twin (recorded, never
delivered, its actions not carried out), and its state kept apart from real conversations.
Model replies are scripted; without a worker, shadow turns run in the request."""

import asyncio
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from agent_fakes import (
    CUSTOMER,
    TRIAGE_OK,
    FakeCommerce,
    FakeSystems,
    ScriptedGateway,
    answer,
    calls,
    make_order,
    tool_use,
)
from alembic import command
from alembic.config import Config
from kb_fakes import FakeGateway, StaticHelpCenter, load_articles
from sqlalchemy import create_engine, select
from sqlalchemy import text as sql
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from solvestar_api.agent.agent import (
    ESCALATED_REPLY,
    STAGE_REASONS,
    TEAM_REPLIES,
    Agent,
    AgentEvent,
    Escalated,
    TurnDone,
)
from solvestar_api.agent.store import AgentStore
from solvestar_api.retrieval.ingest import ingest
from solvestar_api.retrieval.search import Retriever
from solvestar_api.rollout import Stages
from solvestar_api.settings import Settings
from solvestar_api.tenants.config import load_tenant_configs
from solvestar_db.models import (
    Action,
    AuditEvent,
    Conversation,
    ShadowAction,
    ShadowMessage,
    Verification,
)
from solvestar_db.scope import sessions, tenant_scope
from solvestar_domain.channels import InboundMessage
from solvestar_domain.models import OrderStatus

pytestmark = pytest.mark.anyio

REPO_ROOT = Path(__file__).parents[3]
ALEMBIC_INI = Path(__file__).parents[1] / "alembic.ini"
TENANT = "eastwind-outdoor"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def scope() -> Iterator[None]:
    with tenant_scope(TENANT):
        yield


@pytest.fixture(scope="module")
def database_url(make_database: Callable[[str], str]) -> str:
    url = make_database("solvestar_shadow_test")
    config = Config(ALEMBIC_INI)
    config.attributes["database_url"] = url
    command.upgrade(config, "head")
    sync_engine = create_engine(url)
    with sync_engine.begin() as conn:
        conn.execute(
            sql("INSERT INTO tenants (id, name, config_version) VALUES (:id, :id, 1)"),
            {"id": TENANT},
        )
    sync_engine.dispose()

    async def build() -> None:
        engine = create_async_engine(url)
        await ingest(
            engine, FakeGateway().client(), StaticHelpCenter(load_articles("outdoor")), TENANT
        )
        await engine.dispose()

    asyncio.run(build())
    return url


@pytest.fixture
async def engine(database_url: str) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(database_url)
    yield engine
    async with engine.begin() as conn:  # each test sets the stages it needs
        await conn.execute(sql("DELETE FROM rollout_stages"))
    await engine.dispose()


def _systems() -> tuple[FakeSystems, str, str]:
    """A customer of their own with a processing order (so it can be cancelled)."""
    suffix = uuid.uuid4().hex[:6]
    customer = CUSTOMER.model_copy(update={"id": f"C-{suffix}", "email": f"c.{suffix}@example.com"})
    order = make_order().model_copy(
        update={
            "id": f"EO-{suffix.upper()}",
            "customer_id": customer.id,
            "status": OrderStatus.PROCESSING,
            "shipments": [],
        }
    )
    commerce = FakeCommerce(orders={order.id: order}, customers=[customer])
    return FakeSystems(commerce_system=commerce), customer.email, order.id


def _agent(engine: AsyncEngine, gateway: ScriptedGateway, systems: FakeSystems) -> Agent:
    client = gateway.client()
    return Agent(
        engine,
        client,
        Retriever(engine, client, min_relevance=0.3),
        systems,
        {c.id: c for c in load_tenant_configs(REPO_ROOT / "config" / "tenants")},
        Settings(prompts_dir=REPO_ROOT / "config" / "prompts"),
    )


async def _turn(agent: Agent, ref: str, message: str) -> list[AgentEvent]:
    inbound = InboundMessage(tenant_id=TENANT, channel="chat", conversation_ref=ref, text=message)
    return [event async for event in agent.handle_message(inbound)]


def _ref() -> str:
    return f"test-{uuid.uuid4().hex[:8]}"


async def _all(engine: AsyncEngine, query: Any) -> list[Any]:
    async with engine.connect() as conn:
        return list((await conn.execute(query)).all())


async def test_the_stage_is_the_intents_else_the_stores_default(engine: AsyncEngine) -> None:
    stages = Stages(sessions(engine))
    assert await stages.stage(TENANT, "returns_refunds") == "production"  # nothing set
    assert await stages.ai_answers(TENANT)

    await stages.set(TENANT, "*", "shadow", "ada")
    await stages.set(TENANT, "order_status", "production", "ada")
    assert await stages.stage(TENANT, "returns_refunds") == "shadow"
    assert await stages.stage(TENANT, None) == "shadow"
    assert await stages.stage(TENANT, "order_status") == "production"
    assert await stages.ai_answers(TENANT)  # order status questions

    await stages.set(TENANT, "order_status", None, "sam")  # the default again
    assert await stages.stage(TENANT, "order_status") == "shadow"
    assert not await stages.ai_answers(TENANT)
    with pytest.raises(ValueError, match="Unknown stage"):
        await stages.set(TENANT, "*", "canary", "ada")

    changes = await _all(
        engine,
        select(AuditEvent.actor, AuditEvent.details)
        .where(AuditEvent.event == "rollout.stage_changed")
        .order_by(AuditEvent.id),
    )
    assert changes == [
        ("ada", {"intent": "*", "from": None, "to": "shadow"}),
        ("ada", {"intent": "order_status", "from": None, "to": "production"}),
        ("sam", {"intent": "order_status", "from": "production", "to": None}),
    ]


async def test_a_shadowed_conversation_gets_only_the_team_and_the_ais_turn_is_recorded(
    engine: AsyncEngine,
) -> None:
    systems, email, order_id = _systems()
    await Stages(sessions(engine)).set(TENANT, "*", "shadow", "ada")
    gateway = ScriptedGateway(
        replies=[
            calls(tool_use("send_verification_code", {"email": email}, "toolu_s")),
            calls(tool_use("cancel_order", {"order_id": order_id, "reason": "changed my mind"})),
            answer("Done: I've cancelled your order."),
        ]
    )
    agent = _agent(engine, gateway, systems)

    events = await _turn(agent, _ref(), f"Please cancel {order_id}, my email is {email}")

    done = events[-1]
    assert isinstance(done, TurnDone)
    assert (done.text, done.escalated) == (TEAM_REPLIES["chat"], True)
    assert any(isinstance(e, Escalated) and e.kind == "rollout" for e in events)
    # Triage here, then the AI's whole turn in the twin: its triage and three steps.
    assert gateway.routes() == ["triage", "triage", "resolution", "resolution", "resolution"]

    store = AgentStore(sessions(engine))
    real = await store.get(done.conversation_id)
    assert (real.status, real.stage, real.shadow_of) == ("escalated", "shadow", None)
    assert real.helpdesk_ticket_id is not None  # in the team's queue, as a handover is
    assert await store.history(real.id) == [
        ("customer", f"Please cancel {order_id}, my email is {email}"),
        ("system", f"Handed to the support team: {STAGE_REASONS['shadow']}"),
        ("assistant", TEAM_REPLIES["chat"]),
    ]

    [(reply, actions)] = await store.shadow_replies(real.id)
    assert (reply.body, reply.handed_over, reply.handover_reason) == (
        "Done: I've cancelled your order.",
        False,
        None,
    )
    assert [(a.tool, a.order_id, a.policy_outcome) for a in actions] == [
        ("cancel_order", order_id, "allow")
    ]
    assert systems.commerce_system.changes == []  # nothing done in the store
    assert await _all(engine, select(Action.id)) == []
    twin = await store.twin(real)
    assert twin.shadow_of == real.id and twin.status == "active"


async def test_the_ais_context_is_the_conversation_as_it_went(engine: AsyncEngine) -> None:
    systems, _, _ = _systems()
    await Stages(sessions(engine)).set(TENANT, "*", "shadow", "ada")
    gateway = ScriptedGateway(
        replies=[answer("Could you tell me your order number?"), answer("You're welcome!")]
    )
    agent = _agent(engine, gateway, systems)
    ref = _ref()
    events = await _turn(agent, ref, "Where is my tent?")
    conversation_id = events[-1].conversation_id  # type: ignore[attr-defined]
    store = AgentStore(sessions(engine))
    real = await store.get(conversation_id)
    await store.add_message(real, "agent", "It shipped yesterday; here's the tracking link.")

    events = await _turn(agent, ref, "Great, thanks!")

    done = events[-1]
    assert isinstance(done, TurnDone) and done.text == ESCALATED_REPLY  # the team has it
    second = gateway.resolution_requests()[-1]["messages"]
    assert [(m["role"], m["content"][0]["text"]) for m in second] == [
        ("user", "Where is my tent?"),
        ("assistant", "It shipped yesterday; here's the tracking link."),
        ("user", "Great, thanks!"),
    ]
    replies = [reply.body for reply, _ in await store.shadow_replies(real.id)]
    assert replies == ["Could you tell me your order number?", "You're welcome!"]


async def test_an_intents_stage_applies_once_triage_names_it(engine: AsyncEngine) -> None:
    await Stages(sessions(engine)).set(TENANT, "returns_refunds", "shadow", "ada")
    systems, _, _ = _systems()
    gateway = ScriptedGateway(replies=[answer("It's on its way.")])
    gateway.triage = {**TRIAGE_OK, "intent": "order_status"}
    agent = _agent(engine, gateway, systems)

    answered = (await _turn(agent, _ref(), "Where is my order?"))[-1]

    assert isinstance(answered, TurnDone)
    assert (answered.text, answered.escalated) == ("It's on its way.", False)

    gateway.triage = dict(TRIAGE_OK)  # returns_refunds
    gateway.replies.append(answer("Sure."))
    shadowed = (await _turn(agent, _ref(), "Can I return my tent?"))[-1]
    assert isinstance(shadowed, TurnDone) and shadowed.text == TEAM_REPLIES["chat"]


async def test_off_sends_it_to_the_team_and_the_ai_does_nothing_more(engine: AsyncEngine) -> None:
    await Stages(sessions(engine)).set(TENANT, "*", "off", "ada")
    systems, _, _ = _systems()
    gateway = ScriptedGateway()

    done = (await _turn(_agent(engine, gateway, systems), _ref(), "Hello?"))[-1]

    assert isinstance(done, TurnDone) and done.text == TEAM_REPLIES["chat"]
    assert gateway.routes() == ["triage"]  # routing only
    store = AgentStore(sessions(engine))
    real = await store.get(done.conversation_id)
    assert real.stage == "off"
    assert await store.shadow_replies(real.id) == []
    assert await store.next_shadowed(real.id) is None


async def test_the_ais_attempts_in_shadow_are_kept_apart(engine: AsyncEngine) -> None:
    """A code it sends is recorded, never sent, and the account counts as verified (the
    customer can't enter it); its failed verifications and codes don't count against the
    customer elsewhere."""
    systems, email, order_id = _systems()
    await Stages(sessions(engine)).set(TENANT, "*", "shadow", "ada")
    gateway = ScriptedGateway(
        replies=[
            calls(
                tool_use("verify_order", {"order_id": order_id, "email": "wrong@example.com"}),
                tool_use("send_verification_code", {"email": email}, "toolu_s"),
            ),
            answer("I've sent you a code."),
        ]
    )

    done = (await _turn(_agent(engine, gateway, systems), _ref(), "Help with my order"))[-1]

    assert systems.notifications_system.sent == []
    store = AgentStore(sessions(engine))
    real = await store.get(done.conversation_id)  # type: ignore[attr-defined]
    twin = await store.twin(real)
    assert await store.codes_sent(twin.id) == 1  # recorded in the twin
    assert (
        await _all(engine, select(Verification.id).where(Verification.conversation_id == real.id))
        == []
    )

    assert await store.order_verification_failures(TENANT, order_id, timedelta(hours=1)) == 0
    assert await store.codes_sent_to(TENANT, email, timedelta(hours=1)) == 0
    assert await store.verification_failures(twin.id) == 1
    assert await store.account_customer_id(twin.id) is not None
    assert await store.account_customer_id(real.id) is None


async def test_a_shadow_turn_is_recorded_once(engine: AsyncEngine) -> None:
    """A retried step records nothing twice, and drops the actions of a turn that didn't
    finish."""
    systems, _, _ = _systems()
    await Stages(sessions(engine)).set(TENANT, "*", "shadow", "ada")
    gateway = ScriptedGateway(replies=[answer("Hello!")])
    agent = _agent(engine, gateway, systems)
    done = (await _turn(agent, _ref(), "Hi"))[-1]
    store = AgentStore(sessions(engine))
    real = await store.get(done.conversation_id)  # type: ignore[attr-defined]
    [(reply, _)] = await store.shadow_replies(real.id)

    await store.record_shadow_reply(real, reply.message_id, "Again", False, None)

    assert [r.body for r, _ in await store.shadow_replies(real.id)] == ["Hello!"]
    twin = await store.twin(real)
    await store.record_shadow_action(twin, "cancel_order", "EO-1", {}, "allow", [], 1)
    await store.forget_unfinished_shadow_turn(real.id)
    assert (
        await _all(engine, select(ShadowAction.id).where(ShadowAction.conversation_id == real.id))
        == []
    )
    assert len(await _all(engine, select(ShadowMessage.id))) >= 1
    assert await _all(engine, select(Conversation.id).where(Conversation.shadow_of == real.id)) == [
        (twin.id,)
    ]
