"""The agent's turn: triage, the resolution loop, tools, limits, escalation, and what is
recorded. Model replies are scripted; searches run against the outdoor help center."""

import asyncio
import uuid
from collections.abc import AsyncIterator, Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from agent_fakes import TRIAGE_OK, Reply, ScriptedGateway, answer, calls, text, thinking, tool_use
from alembic import command
from alembic.config import Config
from kb_fakes import FakeGateway, StaticHelpCenter, load_articles
from sqlalchemy import create_engine, select
from sqlalchemy import text as sql
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from solvestar_api.agent.agent import (
    ESCALATED_REPLY,
    HANDOFF_REPLY,
    Agent,
    AgentEvent,
    Escalated,
    TextDelta,
    ToolFinished,
    TurnDone,
)
from solvestar_api.retrieval.ingest import ingest
from solvestar_api.retrieval.search import Retriever
from solvestar_api.settings import Settings
from solvestar_api.tenants.config import load_tenant_configs
from solvestar_db.models import AgentMessage, AIDecision, AuditEvent, Conversation, Message

pytestmark = pytest.mark.anyio

REPO_ROOT = Path(__file__).parents[3]
ALEMBIC_INI = Path(__file__).parents[1] / "alembic.ini"
TENANT = "eastwind-outdoor"
RETURN_POLICY = "https://help.eastwind-outdoor.example/articles/return-policy"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="module")
def database_url(make_database: Callable[[str], str]) -> str:
    url = make_database("solvestar_agent_test")
    config = Config(ALEMBIC_INI)
    config.attributes["database_url"] = url
    command.upgrade(config, "head")
    sync_engine = create_engine(url)
    with sync_engine.begin() as conn:
        for tenant_id in ("eastwind-outdoor", "eastwind-home"):
            conn.execute(
                sql("INSERT INTO tenants (id, name, config_version) VALUES (:id, :id, 1)"),
                {"id": tenant_id},
            )
    sync_engine.dispose()

    async def build() -> None:
        engine = create_async_engine(url)
        help_center = StaticHelpCenter(load_articles("outdoor"))
        await ingest(engine, FakeGateway().client(), help_center, TENANT)
        await engine.dispose()

    asyncio.run(build())
    return url


@pytest.fixture
async def engine(database_url: str) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(database_url)
    yield engine
    await engine.dispose()


def _agent(engine: AsyncEngine, gateway: ScriptedGateway, **settings: Any) -> Agent:
    client = gateway.client()
    return Agent(
        engine,
        client,
        Retriever(engine, client, min_relevance=0.3),
        {config.id: config for config in load_tenant_configs(REPO_ROOT / "config" / "tenants")},
        Settings(prompts_dir=REPO_ROOT / "config" / "prompts", **settings),
    )


async def _turn(agent: Agent, ref: str, message: str) -> list[AgentEvent]:
    return [event async for event in agent.handle_message(TENANT, "chat", ref, message)]


def _done(events: list[AgentEvent]) -> TurnDone:
    done = events[-1]
    assert isinstance(done, TurnDone)
    return done


def _ref() -> str:
    return f"test-{uuid.uuid4().hex[:8]}"


async def _rows(engine: AsyncEngine, model: Any, conversation_id: uuid.UUID) -> list[Any]:
    column = model.subject if model is AuditEvent else model.conversation_id
    value = str(conversation_id) if model is AuditEvent else conversation_id
    async with engine.connect() as conn:
        return list((await conn.execute(select(model).where(column == value))).all())


async def test_answers_from_the_help_center_and_records_everything(engine: AsyncEngine) -> None:
    gateway = ScriptedGateway(
        replies=[
            calls(thinking(), tool_use("search_knowledge_base", {"query": "return used tent"})),
            answer(
                "Unused tents can be returned within 30 days. "
                f"See [Return policy]({RETURN_POLICY})."
            ),
        ]
    )

    events = await _turn(_agent(engine, gateway), _ref(), "Can I return a tent I used once?")

    done = _done(events)
    assert done.citations == [RETURN_POLICY]
    assert not done.escalated
    assert "".join(e.text for e in events if isinstance(e, TextDelta)) == done.text
    assert gateway.routes() == ["triage", "resolution", "resolution"]
    search = next(e for e in events if isinstance(e, ToolFinished))
    assert (search.name, search.is_error) == ("search_knowledge_base", False)

    messages = await _rows(engine, Message, done.conversation_id)
    assert [(m.role, m.body) for m in messages] == [
        ("customer", "Can I return a tent I used once?"),
        ("assistant", done.text),
    ]
    transcript = await _rows(engine, AgentMessage, done.conversation_id)
    assert [(m.seq, m.role) for m in transcript] == [
        (1, "user"),
        (2, "assistant"),
        (3, "user"),
        (4, "assistant"),
    ]
    assert transcript[1].content[0] == thinking()  # thinking kept exactly, signature included
    result = transcript[2].content[0]
    assert result["type"] == "tool_result" and RETURN_POLICY in result["content"]

    decisions = await _rows(engine, AIDecision, done.conversation_id)
    assert [(d.step, d.prompt_version) for d in decisions] == [
        ("triage", "triage/v1"),
        ("resolution", "resolution/v1"),
        ("resolution", "resolution/v1"),
    ]
    assert decisions[0].triage == TRIAGE_OK
    assert all(d.call_id is not None for d in decisions)
    assert decisions[1].input_tokens == 150  # uncached + cache read
    async with engine.connect() as conn:
        conversation = (
            await conn.execute(select(Conversation).where(Conversation.id == done.conversation_id))
        ).one()
    assert (conversation.status, conversation.intent) == ("active", "returns_refunds")


async def test_each_request_extends_the_previous_one(engine: AsyncEngine) -> None:
    """Append-only history and a fixed prefix: what keeps thinking valid and the cache warm."""
    gateway = ScriptedGateway(
        replies=[
            calls(tool_use("search_knowledge_base", {"query": "return window"})),
            answer("Within 30 days."),
            answer("You're welcome!"),
        ]
    )
    agent = _agent(engine, gateway)
    ref = _ref()

    await _turn(agent, ref, "How long do I have to return something?")
    gateway.triage = {**TRIAGE_OK, "intent": "other"}
    done = _done(await _turn(agent, ref, "Thanks"))

    first, second, third = gateway.resolution_requests()
    for earlier, later in ((first, second), (second, third)):
        assert later["messages"][: len(earlier["messages"])] == earlier["messages"]
        assert (later["system"], later["tools"]) == (earlier["system"], earlier["tools"])
    assert first["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert first["cache_control"] == {"type": "ephemeral"}
    assert [tool["name"] for tool in first["tools"]] == [
        "escalate_to_human",
        "search_knowledge_base",
    ]
    async with engine.connect() as conn:
        intent = await conn.scalar(
            select(Conversation.intent).where(Conversation.id == done.conversation_id)
        )
    assert intent == "returns_refunds"  # "other" for the thanks does not replace it


async def test_parallel_tool_calls_return_together(engine: AsyncEngine) -> None:
    gateway = ScriptedGateway(
        replies=[
            calls(
                tool_use("search_knowledge_base", {"query": "return window"}, "toolu_a"),
                tool_use("search_knowledge_base", {"query": "warranty length"}, "toolu_b"),
            ),
            answer("Both answered."),
        ]
    )

    done = _done(await _turn(_agent(engine, gateway), _ref(), "Returns and warranty?"))

    results = (await _rows(engine, AgentMessage, done.conversation_id))[2].content
    assert [r["tool_use_id"] for r in results] == ["toolu_a", "toolu_b"]


async def test_invalid_tool_input_goes_back_to_the_model(engine: AsyncEngine) -> None:
    gateway = ScriptedGateway(
        replies=[
            calls(tool_use("search_knowledge_base", {"query": ""})),
            answer("Could you tell me more?"),
        ]
    )

    events = await _turn(_agent(engine, gateway), _ref(), "Help")

    finished = next(e for e in events if isinstance(e, ToolFinished))
    assert finished.is_error and "query" in finished.summary
    assert not _done(events).escalated
    sent = gateway.resolution_requests()[1]["messages"][-1]["content"][0]
    assert sent["is_error"] is True


async def test_made_up_links_are_removed(engine: AsyncEngine) -> None:
    gateway = ScriptedGateway(
        replies=[
            answer(
                f"See [Return policy]({RETURN_POLICY}) and [our deals](https://evil.example/x), "
                "or https://evil.example/y."
            )
        ]
    )

    done = _done(await _turn(_agent(engine, gateway), _ref(), "Returns?"))

    assert done.citations == [RETURN_POLICY]
    assert "evil.example" not in done.text
    assert "our deals" in done.text


async def test_customer_asking_for_a_person_is_handed_over_by_triage(engine: AsyncEngine) -> None:
    gateway = ScriptedGateway(triage={**TRIAGE_OK, "needs_human": True})
    agent = _agent(engine, gateway)
    ref = _ref()

    events = await _turn(agent, ref, "Let me talk to a human")

    done = _done(events)
    assert done.escalated and done.text == HANDOFF_REPLY
    assert gateway.routes() == ["triage", "handoff_summary"]
    audit = await _rows(engine, AuditEvent, done.conversation_id)
    assert [(a.actor, a.event) for a in audit] == [("system", "conversation.escalated")]
    assert audit[0].details["summary"].startswith("Customer wants:")

    # Once escalated, the AI only acknowledges further messages.
    later = _done(await _turn(agent, ref, "Hello?"))
    assert later.text == ESCALATED_REPLY
    assert gateway.routes() == ["triage", "handoff_summary"]


async def test_model_hands_over_with_its_own_summary(engine: AsyncEngine) -> None:
    gateway = ScriptedGateway(
        replies=[
            calls(
                tool_use(
                    "escalate_to_human",
                    {"reason": "Wants a refund", "summary": "Refund for order EO-1."},
                )
            ),
            answer("The support team will follow up with you."),
        ]
    )

    events = await _turn(_agent(engine, gateway), _ref(), "Refund my order EO-1 please")

    assert any(isinstance(e, Escalated) for e in events)
    done = _done(events)
    assert done.escalated
    assert "handoff_summary" not in gateway.routes()
    audit = await _rows(engine, AuditEvent, done.conversation_id)
    assert [(a.actor, a.details["summary"]) for a in audit] == [("ai", "Refund for order EO-1.")]


async def test_tool_call_limit_hands_over(engine: AsyncEngine) -> None:
    looping = [calls(tool_use("search_knowledge_base", {"query": f"q{i}"})) for i in range(3)]
    gateway = ScriptedGateway(replies=looping)

    done = _done(
        await _turn(_agent(engine, gateway, agent_max_tool_calls_per_turn=2), _ref(), "Hm")
    )

    assert done.escalated
    transcript = await _rows(engine, AgentMessage, done.conversation_id)
    assert transcript[-1].role == "user"  # every tool use has a result
    assert transcript[-1].content[0]["is_error"] is True


@pytest.mark.parametrize("stop_reason", ["refusal", "max_tokens"])
async def test_unfinished_replies_hand_over(engine: AsyncEngine, stop_reason: str) -> None:
    gateway = ScriptedGateway(replies=[Reply([text("I can")], stop_reason)])

    events = await _turn(_agent(engine, gateway), _ref(), "Something")

    done = _done(events)
    assert done.escalated
    assert done.text == f"I can\n\n{HANDOFF_REPLY}"
    transcript = await _rows(engine, AgentMessage, done.conversation_id)
    assert [m.role for m in transcript] == ["user"]  # the unfinished reply is not kept


async def test_model_unavailable_hands_over_with_a_template_summary(engine: AsyncEngine) -> None:
    gateway = ScriptedGateway(failing={"resolution", "handoff_summary"})

    done = _done(await _turn(_agent(engine, gateway), _ref(), "Where is my tent?"))

    assert done.escalated and done.text == HANDOFF_REPLY
    audit = await _rows(engine, AuditEvent, done.conversation_id)
    assert "No AI summary" in audit[0].details["summary"]


async def test_triage_failure_does_not_stop_the_answer(engine: AsyncEngine) -> None:
    gateway = ScriptedGateway(replies=[answer("Hello! How can I help?")], failing={"triage"})

    done = _done(await _turn(_agent(engine, gateway), _ref(), "Hi"))

    assert done.text == "Hello! How can I help?"
    decisions = await _rows(engine, AIDecision, done.conversation_id)
    assert [d.step for d in decisions] == ["resolution"]


async def test_repeated_tool_errors_hand_over(engine: AsyncEngine) -> None:
    gateway = ScriptedGateway(
        replies=[calls(tool_use("get_order", {"order_id": "EO-1"})) for _ in range(2)]
    )

    done = _done(await _turn(_agent(engine, gateway), _ref(), "Where is EO-1?"))

    assert done.escalated


async def test_budget_hands_over(engine: AsyncEngine) -> None:
    gateway = ScriptedGateway(replies=[answer("One"), answer("Two")])
    agent = _agent(engine, gateway, agent_conversation_budget_usd=Decimal("0.0015"))
    ref = _ref()

    first = _done(await _turn(agent, ref, "Hi"))  # triage + one answer: 0.002 spent
    second = _done(await _turn(agent, ref, "Hi again"))

    assert not first.escalated
    assert second.escalated
    assert gateway.routes().count("resolution") == 1
