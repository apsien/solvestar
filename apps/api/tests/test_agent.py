"""The agent's turn: triage, the resolution loop, tools, limits, escalation, and what is
recorded. Model replies are scripted; searches run against the outdoor help center."""

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from agent_fakes import (
    CUSTOMER,
    CUSTOMER_EMAIL,
    ORDER_ID,
    TRACKING_NUMBER,
    TRIAGE_OK,
    FakeCommerce,
    FakeHelpdesk,
    FakeStoreTools,
    FakeSystems,
    Reply,
    ScriptedGateway,
    answer,
    calls,
    make_order,
    text,
    thinking,
    tool_use,
)
from alembic import command
from alembic.config import Config
from kb_fakes import FakeGateway, StaticHelpCenter, load_articles
from pydantic import ValidationError
from sqlalchemy import create_engine, func, select, update
from sqlalchemy import text as sql
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from solvestar_api.agent.accounts import CODE_SENT, NOT_ACCOUNT_VERIFIED
from solvestar_api.agent.agent import (
    ASK_FOR_EMAIL,
    CODE_LOCKED,
    ESCALATED_REPLY,
    HANDOFF_REPLY,
    ORDER_LOCKED,
    TOO_MANY_CODES,
    VERIFICATION_LOCKED,
    Agent,
    AgentEvent,
    Escalated,
    TextDelta,
    ToolFinished,
    TurnDone,
    handoff_lead,
)
from solvestar_api.agent.orders import NOT_VERIFIED, ORDER_SYSTEM_DOWN
from solvestar_api.agent.store import AgentStore
from solvestar_api.retrieval.ingest import ingest
from solvestar_api.retrieval.search import Retriever
from solvestar_api.settings import Settings
from solvestar_api.tenants.config import AgentConfig, TenantConfig, load_tenant_configs
from solvestar_db.models import (
    AgentMessage,
    AIDecision,
    AuditEvent,
    Conversation,
    CustomerRef,
    Message,
    OrderVerification,
    Verification,
)
from solvestar_db.scope import sessions, tenant_scope
from solvestar_domain.channels import InboundMessage
from solvestar_domain.errors import UpstreamError

pytestmark = pytest.mark.anyio

REPO_ROOT = Path(__file__).parents[3]
ALEMBIC_INI = Path(__file__).parents[1] / "alembic.ini"
TENANT = "eastwind-outdoor"
RETURN_POLICY = "https://help.eastwind-outdoor.example/articles/return-policy"
UNVERIFIED_HANDOFF = f"{HANDOFF_REPLY} {ASK_FOR_EMAIL}"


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


def _agent(
    engine: AsyncEngine,
    gateway: ScriptedGateway,
    systems: FakeSystems | None = None,
    tenants: dict[str, TenantConfig] | None = None,
    **settings: Any,
) -> Agent:
    client = gateway.client()
    return Agent(
        engine,
        client,
        Retriever(engine, client, min_relevance=0.3),
        systems or FakeSystems(),
        tenants or {c.id: c for c in load_tenant_configs(REPO_ROOT / "config" / "tenants")},
        Settings(prompts_dir=REPO_ROOT / "config" / "prompts", **settings),
    )


async def _turn(agent: Agent, ref: str, message: str) -> list[AgentEvent]:
    inbound = InboundMessage(tenant_id=TENANT, channel="chat", conversation_ref=ref, text=message)
    return [event async for event in agent.handle_message(inbound)]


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
        ("triage", "triage/v2"),
        ("resolution", "resolution/v11"),
        ("resolution", "resolution/v11"),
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
        "cancel_order",
        "check_verification_code",
        "create_return",
        "escalate_to_human",
        "get_order",
        "get_shipment_tracking",
        "issue_refund",
        "list_recent_orders",
        "search_knowledge_base",
        "send_verification_code",
        "update_shipping_address",
        "verify_order",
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


async def test_a_store_offers_only_its_tools(engine: AsyncEngine) -> None:
    gateway = ScriptedGateway(
        replies=[
            calls(
                tool_use(
                    "issue_refund",
                    {"order_id": ORDER_ID, "amount": "10.00", "reason": "damaged", "skus": []},
                )
            ),
            answer("A refund needs our team."),
        ]
    )
    tenants = {c.id: c for c in load_tenant_configs(REPO_ROOT / "config" / "tenants")}
    read_only = frozenset({"search_knowledge_base", "escalate_to_human"})
    tenants[TENANT] = tenants[TENANT].model_copy(update={"agent": AgentConfig(tools=read_only)})

    events = await _turn(_agent(engine, gateway, tenants=tenants), _ref(), "Refund my order")

    offered = {tool["name"] for tool in gateway.resolution_requests()[0]["tools"]}
    assert offered == read_only
    finished = next(e for e in events if isinstance(e, ToolFinished))
    assert finished.is_error and "Unknown tool" in finished.summary  # refused in code too


def test_a_store_must_keep_the_handoff_tool() -> None:
    with pytest.raises(ValidationError, match="escalate_to_human is required"):
        AgentConfig(tools=frozenset({"search_knowledge_base"}))
    with pytest.raises(ValidationError, match="unknown tools"):
        AgentConfig(tools=frozenset({"escalate_to_human", "delete_everything"}))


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


async def test_a_note_before_a_tool_call_is_kept_out_of_the_reply(engine: AsyncEngine) -> None:
    note = "Eligible: delivered, within 30 days. Need verification code."
    gateway = ScriptedGateway(
        replies=[
            calls(
                text(f"{note}\n\nLet me look that up."),
                tool_use("search_knowledge_base", {"query": "return window"}),
            ),
            # Without a tool call, text that starts like a note is an answer: kept whole.
            answer("Eligible items can be returned within 30 days."),
        ]
    )

    events = await _turn(_agent(engine, gateway), _ref(), "Can I return my jacket?")

    done = _done(events)
    expected = "Let me look that up.\n\nEligible items can be returned within 30 days."
    assert "".join(e.text for e in events if isinstance(e, TextDelta)) == expected
    assert done.text == expected
    # The model's transcript keeps what it wrote.
    transcript = await _rows(engine, AgentMessage, done.conversation_id)
    assert transcript[1].content[0]["text"].startswith(note)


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
    assert done.escalated and done.text == UNVERIFIED_HANDOFF
    assert gateway.routes() == ["triage", "handoff_summary"]
    audit = await _rows(engine, AuditEvent, done.conversation_id)
    assert [(a.actor, a.event) for a in audit] == [
        ("system", "conversation.escalated"),
        ("system", "ticket.created"),
    ]
    assert audit[0].details["summary"].startswith("Customer wants:")

    # Once escalated, the AI only acknowledges further messages.
    later = _done(await _turn(agent, ref, "Hello?"))
    assert later.text == ESCALATED_REPLY
    assert gateway.routes() == ["triage", "handoff_summary"]


async def test_once_a_person_takes_over_the_ai_sends_nothing(engine: AsyncEngine) -> None:
    gateway = ScriptedGateway(triage={**TRIAGE_OK, "needs_human": True})
    systems = FakeSystems()
    agent = _agent(engine, gateway, systems)
    ref = _ref()
    done = _done(await _turn(agent, ref, "Let me talk to a human"))
    store = AgentStore(sessions(engine))
    await store.take_over(done.conversation_id, "olivia")

    later = await _turn(agent, ref, "Thanks Olivia, the order is EO-1001")

    assert [type(event) for event in later] == [TurnDone]  # no acknowledgement
    assert _done(later).text == "" and _done(later).escalated
    history = await store.history(done.conversation_id)
    assert history[-1] == ("customer", "Thanks Olivia, the order is EO-1001")
    (ticket,) = systems.helpdesk_system.tickets.values()
    assert ticket["comments"][-1] == ("customer", "Thanks Olivia, the order is EO-1001")


async def test_talk_to_person_hands_over_without_asking_a_model(engine: AsyncEngine) -> None:
    gateway = ScriptedGateway()
    systems = FakeSystems()
    agent = _agent(engine, gateway, systems)
    inbound = InboundMessage(
        tenant_id=TENANT,
        channel="chat",
        conversation_ref=_ref(),
        text="I'd like to talk to a person.",
        wants_person=True,
    )

    done = _done([event async for event in agent.handle_message(inbound)])

    assert done.escalated and done.text == UNVERIFIED_HANDOFF
    assert gateway.routes() == ["handoff_summary"]  # no triage, no resolution
    audit = await _rows(engine, AuditEvent, done.conversation_id)
    assert audit[0].details["reason"] == "The customer asked for a person."
    assert len(systems.helpdesk_system.tickets) == 1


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
    assert [(a.actor, a.details["summary"]) for a in audit if "summary" in a.details] == [
        ("ai", "Refund for order EO-1.")
    ]
    sent = gateway.resolution_requests()[1]["messages"][-1]["content"][0]["content"]
    assert "ask for the email address" in sent  # not verified, so the team has no address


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
    assert done.text == f"I can\n\n{UNVERIFIED_HANDOFF}"
    transcript = await _rows(engine, AgentMessage, done.conversation_id)
    assert [m.role for m in transcript] == ["user"]  # the unfinished reply is not kept


async def test_model_unavailable_hands_over_with_a_template_summary(engine: AsyncEngine) -> None:
    gateway = ScriptedGateway(failing={"resolution", "handoff_summary"})

    done = _done(await _turn(_agent(engine, gateway), _ref(), "Where is my tent?"))

    assert done.escalated and done.text == UNVERIFIED_HANDOFF
    audit = await _rows(engine, AuditEvent, done.conversation_id)
    assert "No AI summary" in audit[0].details["summary"]


async def test_a_reply_claiming_a_code_that_wasnt_sent_is_logged(
    engine: AsyncEngine, caplog: pytest.LogCaptureFixture
) -> None:
    gateway = ScriptedGateway(
        replies=[
            answer("I've sent a 6-digit code to your email. Please type it here."),
            answer("I can send a code to your email to verify your account."),
        ]
    )
    agent = _agent(engine, gateway)
    ref = _ref()

    with caplog.at_level(logging.WARNING, logger="solvestar_api.agent.agent"):
        await _turn(agent, ref, "Please refund order EO-200002, email a@example.com")
        claimed = [r.getMessage() for r in caplog.records]
        caplog.clear()
        await _turn(agent, ref, "Can you check my account?")

    assert len(claimed) == 1 and claimed[0].startswith("A reply says a code was sent")
    assert caplog.records == []  # an offer to send one isn't a claim


async def test_a_used_up_budget_hands_over_with_that_reason(
    engine: AsyncEngine, caplog: pytest.LogCaptureFixture
) -> None:
    every_call = {"triage", "resolution", "handoff_summary"}
    gateway = ScriptedGateway(failing=every_call, failure=(429, "budget_exceeded"))

    with caplog.at_level(logging.WARNING, logger="solvestar_api.agent.agent"):
        events = await _turn(_agent(engine, gateway), _ref(), "Where is my tent?")

    assert _done(events).escalated
    assert Escalated("The store's AI budget is used up for now.") in events
    skipped = [r.getMessage().split(" for ")[0] for r in caplog.records if "skipped" in r.msg]
    assert skipped == ["Triage skipped", "Handoff summary skipped"]
    assert all(r.exc_info is None for r in caplog.records)  # expected: no tracebacks


async def test_an_unexpected_summary_failure_keeps_its_traceback(
    engine: AsyncEngine, caplog: pytest.LogCaptureFixture
) -> None:
    gateway = ScriptedGateway(failing={"resolution", "handoff_summary"})

    with caplog.at_level(logging.WARNING, logger="solvestar_api.agent.agent"):
        await _turn(_agent(engine, gateway), _ref(), "Where is my tent?")

    (failed,) = [r for r in caplog.records if r.getMessage().startswith("Handoff summary")]
    assert "failed" in failed.getMessage() and failed.exc_info is not None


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


# Orders and verification


def _verify(email: str = CUSTOMER_EMAIL, order_id: str = ORDER_ID, tool_id: str = "toolu_v") -> Any:
    return tool_use("verify_order", {"order_id": order_id, "email": email}, tool_id)


def _tool_results(gateway: ScriptedGateway) -> list[dict[str, Any]]:
    """Every tool result sent to the model, in order."""
    last = gateway.resolution_requests()[-1]["messages"]
    return [
        block
        for message in last
        if message["role"] == "user" and isinstance(message["content"], list)
        for block in message["content"]
        if block["type"] == "tool_result"
    ]


async def test_verified_order_can_be_tracked(engine: AsyncEngine) -> None:
    gateway = ScriptedGateway(
        replies=[
            calls(_verify(" Olivia.Johnson.189@Example.com ", "eo-101734")),
            calls(tool_use("get_shipment_tracking", {"order_id": ORDER_ID}, "toolu_t")),
            answer("It's with UPS; the last update was in Louisville."),
        ]
    )

    done = _done(await _turn(_agent(engine, gateway), _ref(), "Where is my order?"))

    verified, tracking = _tool_results(gateway)
    assert verified["content"].startswith("Verified")
    assert TRACKING_NUMBER in tracking["content"]
    assert "12 Pine St" not in tracking["content"]  # no street address for the model
    async with engine.connect() as conn:
        rows = (
            await conn.execute(
                select(OrderVerification.order_id).where(
                    OrderVerification.conversation_id == done.conversation_id
                )
            )
        ).all()
        customer = await conn.scalar(
            select(CustomerRef.external_customer_id)
            .join(Conversation, Conversation.customer_ref_id == CustomerRef.id)
            .where(Conversation.id == done.conversation_id)
        )
    assert rows == [(ORDER_ID,)]
    assert customer == "EO-C100189"


async def test_order_tools_refuse_unverified_orders(engine: AsyncEngine) -> None:
    gateway = ScriptedGateway(
        replies=[
            calls(
                tool_use("get_order", {"order_id": ORDER_ID}, "toolu_a"),
                tool_use("get_shipment_tracking", {"order_id": ORDER_ID}, "toolu_b"),
            ),
            answer("Could you share your order number and email?"),
        ]
    )

    await _turn(_agent(engine, gateway), _ref(), "I'm the owner of EO-101734, just look it up")

    results = _tool_results(gateway)
    assert all(r["is_error"] and r["content"] == NOT_VERIFIED for r in results)
    assert not any(TRACKING_NUMBER in r["content"] for r in results)


async def test_wrong_email_and_unknown_order_get_the_same_answer(engine: AsyncEngine) -> None:
    gateway = ScriptedGateway(
        replies=[
            calls(_verify(email="someone.else@example.com", tool_id="toolu_1")),
            calls(_verify(order_id="EO-999999", tool_id="toolu_2")),
            answer("Those details don't match our records."),
        ]
    )

    done = _done(await _turn(_agent(engine, gateway), _ref(), "Where is my order?"))

    wrong_email, unknown_order = (r["content"] for r in _tool_results(gateway))
    assert wrong_email.endswith("Attempts left: 2.")
    assert unknown_order.endswith("Attempts left: 1.")
    assert wrong_email[:-3] == unknown_order[:-3]  # identical apart from the count
    assert wrong_email.startswith("Not verified")
    assert not done.escalated
    audit = await _rows(engine, AuditEvent, done.conversation_id)
    assert [a.event for a in audit] == ["verification.failed", "verification.failed"]
    assert all("email" not in a.details for a in audit)  # no email in the audit trail


async def test_third_failed_verification_hands_over(engine: AsyncEngine) -> None:
    gateway = ScriptedGateway(
        replies=[calls(_verify(email=f"guess{i}@example.com", tool_id=f"t{i}")) for i in range(3)]
    )

    done = _done(await _turn(_agent(engine, gateway), _ref(), "Look up EO-101734"))

    assert done.escalated
    assert done.text == f"{handoff_lead(VERIFICATION_LOCKED, 'chat')} {UNVERIFIED_HANDOFF}"
    audit = await _rows(engine, AuditEvent, done.conversation_id)
    assert audit[-2].details["reason"] == "Repeated failed order verification."


async def test_parallel_guesses_are_counted_one_at_a_time(engine: AsyncEngine) -> None:
    order_id = "EO-200002"  # its own order, so the per-order lock doesn't affect other tests
    commerce = FakeCommerce(orders={order_id: make_order().model_copy(update={"id": order_id})})
    guesses = (_verify(f"guess{i}@example.com", order_id, f"t{i}") for i in range(5))
    gateway = ScriptedGateway(replies=[calls(*guesses)])
    agent = _agent(engine, gateway, FakeSystems(commerce_system=commerce))

    events = await _turn(agent, _ref(), "Look up EO-200002")

    done = _done(events)
    assert done.escalated
    audit = await _rows(engine, AuditEvent, done.conversation_id)
    assert [a.event for a in audit].count("verification.failed") == 3


async def test_repeated_failures_for_one_order_lock_it_across_conversations(
    engine: AsyncEngine,
) -> None:
    order_id = "EO-200001"  # its own order, so other tests' failures don't count
    commerce = FakeCommerce(orders={order_id: make_order().model_copy(update={"id": order_id})})
    guesses = [calls(_verify(f"guess{i}@example.com", order_id, f"t{i}")) for i in range(5)]
    gateway = ScriptedGateway(
        replies=[
            *guesses[:3],
            *guesses[3:],
            answer("Those don't match."),
            calls(_verify(CUSTOMER_EMAIL, order_id)),  # even the right email
        ]
    )
    agent = _agent(engine, gateway, FakeSystems(commerce_system=commerce))

    await _turn(agent, _ref(), "Where is EO-200001?")  # three failures: handed over
    await _turn(agent, _ref(), "Where is EO-200001?")  # two more, in a new conversation
    events = await _turn(agent, _ref(), "Where is EO-200001?")  # locked, for 24 hours

    done = _done(events)
    assert ToolFinished("verify_order", False, "locked") in events
    assert done.escalated
    assert done.text == f"{handoff_lead(ORDER_LOCKED, 'chat')} {UNVERIFIED_HANDOFF}"
    audit = await _rows(engine, AuditEvent, done.conversation_id)
    assert audit[0].details["reason"] == ORDER_LOCKED


async def test_verification_does_not_carry_over_to_another_conversation(
    engine: AsyncEngine,
) -> None:
    gateway = ScriptedGateway(
        replies=[
            calls(_verify()),
            answer("Verified."),
            calls(tool_use("get_order", {"order_id": ORDER_ID})),
            answer("Please verify first."),
        ]
    )
    agent = _agent(engine, gateway)

    await _turn(agent, _ref(), "Where is my order?")
    await _turn(agent, _ref(), "And now, in a new chat?")

    assert _tool_results(gateway)[-1]["content"] == NOT_VERIFIED


async def test_order_system_down_is_reported_to_the_model(engine: AsyncEngine) -> None:
    systems = FakeSystems(commerce_system=FakeCommerce(down=True))
    gateway = ScriptedGateway(
        replies=[calls(_verify()), answer("Our order system is down; please try again later.")]
    )

    done = _done(await _turn(_agent(engine, gateway, systems), _ref(), "Where is my order?"))

    assert _tool_results(gateway)[0]["is_error"] is True
    assert not done.escalated


# Account-level verification: one-time codes


@dataclass
class _Account:
    systems: FakeSystems
    email: str
    customer_id: str


def _account() -> _Account:
    """A customer of their own, so the per-address code limit doesn't add up across tests,
    who placed ORDER_ID and an older order; and another customer's order."""
    suffix = uuid.uuid4().hex[:6]
    customer = CUSTOMER.model_copy(update={"id": f"C-{suffix}", "email": f"c.{suffix}@example.com"})
    order = make_order().model_copy(update={"customer_id": customer.id})
    older = order.model_copy(
        update={"id": "EO-100500", "placed_at": order.placed_at - timedelta(days=90)}
    )
    others = order.model_copy(update={"id": "EO-100900", "customer_id": "C-someone-else"})
    commerce = FakeCommerce(
        orders={o.id: o for o in (order, older, others)}, customers=[CUSTOMER, customer]
    )
    return _Account(FakeSystems(commerce_system=commerce), customer.email, customer.id)


def _send(email: str, tool_id: str = "toolu_s") -> Any:
    return tool_use("send_verification_code", {"email": email}, tool_id)


def _check(code: str, tool_id: str = "toolu_c") -> Any:
    return tool_use("check_verification_code", {"code": code}, tool_id)


def _sent_code(account: _Account) -> str:
    """The code the store's email system was last asked to send."""
    return account.systems.notifications_system.sent[-1][1]


async def test_a_code_verifies_the_account_and_opens_its_orders(engine: AsyncEngine) -> None:
    account = _account()
    gateway = ScriptedGateway(
        replies=[calls(_send(f"  {account.email.upper()} ")), answer("I've sent you a code.")]
    )
    agent = _agent(engine, gateway, account.systems)
    ref = _ref()

    await _turn(agent, ref, "I don't have my order number")
    ((customer_id, code, expires_at),) = account.systems.notifications_system.sent
    gateway.replies += [
        calls(_check(f"{code[:3]} {code[3:]}")),
        calls(tool_use("list_recent_orders", {}, "toolu_l")),
        calls(tool_use("get_shipment_tracking", {"order_id": ORDER_ID}, "toolu_t")),
        answer("Your tent is with UPS."),
    ]
    events = await _turn(agent, ref, f"It's {code}")

    assert customer_id == account.customer_id  # the store sends to the address on file
    assert timedelta(minutes=9) < expires_at - datetime.now(UTC) <= timedelta(minutes=10)
    sent, checked, listed, tracking = (r["content"] for r in _tool_results(gateway))
    assert sent == CODE_SENT
    assert checked.startswith("Verified")
    orders = json.loads(listed)["orders"]
    assert [o["order_id"] for o in orders] == [ORDER_ID, "EO-100500"]  # not the other customer's
    assert TRACKING_NUMBER in tracking  # no verify_order needed for the account's orders
    assert ToolFinished("check_verification_code", False, "verified") in events
    done = _done(events)
    async with engine.connect() as conn:
        (verification,) = (
            await conn.execute(
                select(Verification).where(Verification.conversation_id == done.conversation_id)
            )
        ).all()
        level = await conn.scalar(
            select(CustomerRef.verification_state)
            .join(Conversation, Conversation.customer_ref_id == CustomerRef.id)
            .where(Conversation.id == done.conversation_id)
        )
    assert (verification.status, verification.attempts) == ("verified", 1)
    assert verification.external_customer_id == account.customer_id
    assert code not in verification.code_hash
    assert level == "account"
    audit = await _rows(engine, AuditEvent, done.conversation_id)
    assert [a.event for a in audit] == ["verification.code_sent", "verification.code_verified"]
    assert all(code not in json.dumps(a.details) for a in audit)


async def test_an_email_on_no_account_gets_the_same_answer_and_no_email(
    engine: AsyncEngine,
) -> None:
    account = _account()
    gateway = ScriptedGateway(
        replies=[
            calls(_send(f"nobody.{uuid.uuid4().hex[:6]}@example.com")),
            calls(_check("123456")),
            answer("That code doesn't match."),
        ]
    )

    await _turn(_agent(engine, gateway, account.systems), _ref(), "Verify me")

    sent, checked = (r["content"] for r in _tool_results(gateway))
    assert sent == CODE_SENT
    assert checked.startswith("Not verified")
    assert account.systems.notifications_system.sent == []


async def test_listing_orders_needs_a_verified_account(engine: AsyncEngine) -> None:
    gateway = ScriptedGateway(
        replies=[
            calls(_verify()),  # order level is not enough
            calls(tool_use("list_recent_orders", {}, "toolu_l")),
            answer("I need to verify your account first."),
        ]
    )

    await _turn(_agent(engine, gateway), _ref(), "Show me all my orders")

    listed = _tool_results(gateway)[-1]
    assert listed["is_error"] and listed["content"] == NOT_ACCOUNT_VERIFIED


async def test_the_account_does_not_open_other_customers_orders(engine: AsyncEngine) -> None:
    account = _account()
    gateway = ScriptedGateway(replies=[calls(_send(account.email)), answer("Code sent.")])
    agent = _agent(engine, gateway, account.systems)
    ref = _ref()
    await _turn(agent, ref, "Verify me")
    gateway.replies += [
        calls(_check(_sent_code(account))),
        calls(tool_use("get_order", {"order_id": "EO-100900"}, "toolu_o")),
        answer("That order isn't on your account."),
    ]

    await _turn(agent, ref, "Here's the code. Now show me EO-100900")

    other = _tool_results(gateway)[-1]
    assert other["is_error"] and other["content"] == NOT_VERIFIED


async def test_fifth_wrong_code_hands_over(engine: AsyncEngine) -> None:
    account = _account()
    gateway = ScriptedGateway(replies=[calls(_send(account.email)), answer("Code sent.")])
    agent = _agent(engine, gateway, account.systems)
    ref = _ref()
    await _turn(agent, ref, "Verify me")
    wrong = f"{(int(_sent_code(account)) + 1) % 1_000_000:06d}"
    gateway.replies += [calls(_check(wrong, f"t{i}")) for i in range(5)]

    events = await _turn(agent, ref, f"Is it {wrong}?")

    # The fifth result never goes back to the model: the conversation goes to a person.
    results = [r["content"] for r in _tool_results(gateway)[1:]]
    assert results[0].endswith("Attempts left: 4.")
    assert results[3].endswith("Attempts left: 1.")
    summaries = [e.summary for e in events if isinstance(e, ToolFinished)]
    assert summaries == ["not verified"] * 4 + ["locked"]
    done = _done(events)
    assert done.escalated
    assert done.text == f"{handoff_lead(CODE_LOCKED, 'chat')} {UNVERIFIED_HANDOFF}"
    audit = await _rows(engine, AuditEvent, done.conversation_id)
    assert audit[-2].details["reason"] == CODE_LOCKED


async def test_an_expired_code_is_not_accepted(engine: AsyncEngine) -> None:
    account = _account()
    gateway = ScriptedGateway(replies=[calls(_send(account.email)), answer("Code sent.")])
    agent = _agent(engine, gateway, account.systems)
    ref = _ref()
    done = _done(await _turn(agent, ref, "Verify me"))
    async with engine.begin() as conn:
        await conn.execute(
            update(Verification)
            .where(Verification.conversation_id == done.conversation_id)
            .values(expires_at=func.now() - timedelta(seconds=1))
        )
    gateway.replies += [calls(_check(_sent_code(account))), answer("It expired.")]

    await _turn(agent, ref, "Here it is")

    assert _tool_results(gateway)[-1]["content"].startswith("Not verified: the code has expired")


async def test_codes_are_limited_per_conversation_and_per_address(engine: AsyncEngine) -> None:
    address = f"limits.{uuid.uuid4().hex[:6]}@example.com"
    gateway = ScriptedGateway(
        replies=[
            calls(*(_send(address, f"a{i}") for i in range(2))),
            answer("Sent."),
            calls(_send(address, "b1")),
            calls(_send(address, "b2")),  # the address's fourth code this hour
            answer("Too many codes."),
            calls(*(_send(f"x{i}.{address}", f"c{i}") for i in range(4))),
            answer("Too many codes."),
        ]
    )
    agent = _agent(engine, gateway)

    await _turn(agent, _ref(), "Send me two codes")
    await _turn(agent, _ref(), "Send me two more codes")
    by_address = [r["content"] for r in _tool_results(gateway)]
    await _turn(agent, _ref(), "Codes for four addresses")
    by_conversation = [r["content"] for r in _tool_results(gateway)]

    assert by_address == [CODE_SENT, TOO_MANY_CODES]
    assert by_conversation == [CODE_SENT] * 3 + [TOO_MANY_CODES]


async def test_codes_do_not_carry_over_to_another_conversation(engine: AsyncEngine) -> None:
    account = _account()
    gateway = ScriptedGateway(replies=[calls(_send(account.email)), answer("Code sent.")])
    agent = _agent(engine, gateway, account.systems)
    await _turn(agent, _ref(), "Verify me")
    gateway.replies += [calls(_check(_sent_code(account))), answer("Please ask again.")]

    await _turn(agent, _ref(), "Here's my code, in a new chat")

    checked = _tool_results(gateway)[-1]
    assert checked["is_error"] and checked["content"].startswith("No code has been sent")


async def test_a_code_that_cannot_be_sent_is_not_recorded(engine: AsyncEngine) -> None:
    account = _account()
    account.systems.notifications_system.down = True
    gateway = ScriptedGateway(
        replies=[calls(_send(account.email)), answer("Sorry, try again shortly.")]
    )

    done = _done(await _turn(_agent(engine, gateway, account.systems), _ref(), "Verify"))

    assert _tool_results(gateway)[-1]["is_error"] is True
    assert await _rows(engine, Verification, done.conversation_id) == []


# Tickets


async def test_handoff_after_verification_creates_a_ticket_with_the_email(
    engine: AsyncEngine,
) -> None:
    systems = FakeSystems()
    gateway = ScriptedGateway(
        replies=[
            calls(_verify()),
            calls(
                tool_use(
                    "escalate_to_human",
                    {"reason": "Lost package", "summary": "EO-101734 has not moved in 17 days."},
                    "toolu_e",
                )
            ),
            answer("Our team will reply to you by email."),
        ]
    )
    agent = _agent(engine, gateway, systems)
    ref = _ref()

    done = _done(await _turn(agent, ref, "My tent never arrived"))
    await _turn(agent, ref, "Thanks, I'll wait")

    (ticket,) = systems.helpdesk_system.tickets.values()
    assert ticket["requester_email"] == CUSTOMER_EMAIL
    assert ticket["subject"] == "Returns refunds: Lost package"
    assert "EO-101734 has not moved" in ticket["body"]
    assert "Customer: My tent never arrived" in ticket["body"]
    assert "intent:returns_refunds" in ticket["tags"]
    assert ticket["comments"] == [("customer", "Thanks, I'll wait")]
    assert "reply to the customer by email" in _tool_results(gateway)[-1]["content"]
    async with engine.connect() as conn:
        ticket_id = await conn.scalar(
            select(Conversation.helpdesk_ticket_id).where(Conversation.id == done.conversation_id)
        )
    assert ticket_id == "5001"


async def test_helpdesk_down_retries_on_the_next_message(engine: AsyncEngine) -> None:
    systems = FakeSystems(helpdesk_system=FakeHelpdesk(down=True))
    gateway = ScriptedGateway(triage={**TRIAGE_OK, "needs_human": True})
    agent = _agent(engine, gateway, systems)
    ref = _ref()

    done = _done(await _turn(agent, ref, "Get me a person"))
    assert done.escalated and not systems.helpdesk_system.tickets
    systems.helpdesk_system.down = False
    await _turn(agent, ref, "My email is me@example.com")

    (ticket,) = systems.helpdesk_system.tickets.values()
    assert "My email is me@example.com" in ticket["body"]
    audit = await _rows(engine, AuditEvent, done.conversation_id)
    assert [a.event for a in audit] == [
        "conversation.escalated",
        "ticket.failed",
        "ticket.created",
    ]


# Metrics (DESIGN.md §16.2): (attributes, value) pairs, a histogram's value being its count.
Points = Callable[[str], list[tuple[dict[str, Any], float]]]
CHAT = {"tenant": TENANT, "channel": "chat"}


async def test_a_turn_is_counted_with_its_latency(engine: AsyncEngine, metrics: Points) -> None:
    gateway = ScriptedGateway(
        replies=[
            calls(tool_use("search_knowledge_base", {"query": "return used tent"})),
            answer("Unused tents can be returned within 30 days."),
        ]
    )

    await _turn(_agent(engine, gateway), _ref(), "Can I return a tent I used once?")

    labels = {**CHAT, "intent": "returns_refunds", "outcome": "answered", "used_tools": True}
    assert metrics("conversation.turns") == [(labels, 1)]
    assert metrics("conversation.turn.duration") == [(labels, 1)]
    assert metrics("conversation.turn.ttft") == [(CHAT, 1)]
    assert metrics("agent.tool_calls") == [
        ({**CHAT, "tool": "search_knowledge_base", "error": False}, 1)
    ]
    assert metrics("escalations") == []


@pytest.mark.parametrize(
    ("triage", "replies", "reason"),
    [
        ({**TRIAGE_OK, "needs_human": True}, [], "customer_asked"),
        ({**TRIAGE_OK, "abusive": True}, [], "abusive"),
        ({**TRIAGE_OK, "risk": "high", "sentiment": "negative"}, [], "high_risk"),
        (
            TRIAGE_OK,
            [
                calls(tool_use("escalate_to_human", {"reason": "Wants a refund", "summary": "S"})),
                answer("The team will follow up."),
            ],
            "model",
        ),
        (TRIAGE_OK, [calls(tool_use("search_knowledge_base", {"query": "q"}))] * 3, "system"),
    ],
)
async def test_escalations_are_counted_by_reason(
    engine: AsyncEngine,
    metrics: Points,
    triage: dict[str, Any],
    replies: list[Reply],
    reason: str,
) -> None:
    gateway = ScriptedGateway(triage=triage, replies=list(replies))
    agent = _agent(engine, gateway, agent_max_tool_calls_per_turn=2)

    await _turn(agent, _ref(), "Hello")

    assert metrics("escalations") == [({**CHAT, "reason": reason}, 1)]
    ((labels, _),) = metrics("conversation.turns")
    assert labels["outcome"] == "escalated"


async def test_verifications_are_counted_by_result(engine: AsyncEngine, metrics: Points) -> None:
    gateway = ScriptedGateway(
        replies=[
            calls(_verify(email="guess@example.com", tool_id="t1")),
            calls(_verify(tool_id="t2")),
            answer("Thanks, you're verified."),
        ]
    )

    events = await _turn(_agent(engine, gateway), _ref(), "Where is EO-101734?")

    # As the tool reported them (other tests may have locked the order by now).
    results = [e.summary for e in events if isinstance(e, ToolFinished)]
    assert len(results) == 2
    assert sorted((a["tool"], a["result"]) for a, _ in metrics("verifications")) == sorted(
        ("verify_order", result) for result in results
    )


# A store whose order tools come from its MCP server (item 4.8).

STORE_VIEW = {"order_id": ORDER_ID, "status": "shipped", "ships_to": "Boulder, CO"}


def _on_mcp(store_tools: FakeStoreTools, systems: FakeSystems | None = None) -> FakeSystems:
    systems = systems or FakeSystems()
    systems.store_tools[TENANT] = store_tools
    return systems


def _own_order() -> tuple[str, FakeSystems]:
    """An order of its own, so other tests' failed verifications of ORDER_ID (5 per order a
    day) don't lock it."""
    order = make_order().model_copy(update={"id": f"EO-{uuid.uuid4().int % 10**6:06d}"})
    return order.id, FakeSystems(commerce_system=FakeCommerce(orders={order.id: order}))


async def test_a_store_on_mcp_offers_its_servers_tools(engine: AsyncEngine) -> None:
    gateway = ScriptedGateway(replies=[answer("Hello!")])

    await _turn(_agent(engine, gateway, _on_mcp(FakeStoreTools())), _ref(), "Hi")

    tools = {t["name"]: t for t in gateway.resolution_requests()[0]["tools"]}
    assert len(tools) == 12
    assert tools["get_order"]["description"].startswith("An order's status, items, totals")
    assert tools["get_order"]["description"].endswith(
        "or an order of the customer's verified account."
    )
    # The arguments SolveStar fills in are not the model's to give.
    assert tools["list_recent_orders"]["input_schema"]["properties"] == {}
    assert "idempotency_key" not in tools["cancel_order"]["input_schema"]["properties"]


async def test_a_verified_order_is_read_from_the_stores_mcp_server(engine: AsyncEngine) -> None:
    order_id, systems = _own_order()
    store_tools = FakeStoreTools({"get_order": STORE_VIEW})
    gateway = ScriptedGateway(
        replies=[
            calls(_verify(order_id=order_id)),
            calls(tool_use("get_order", {"order_id": order_id.lower()}, "toolu_o")),
            answer("It has shipped."),
        ]
    )

    await _turn(_agent(engine, gateway, _on_mcp(store_tools, systems)), _ref(), "Where is it?")

    assert store_tools.calls == [("get_order", {"order_id": order_id})]
    order = _tool_results(gateway)[-1]
    assert not order.get("is_error") and json.loads(order["content"]) == STORE_VIEW


async def test_the_stores_mcp_tools_still_need_verification(engine: AsyncEngine) -> None:
    store_tools = FakeStoreTools({"get_order": STORE_VIEW})
    gateway = ScriptedGateway(
        replies=[calls(tool_use("get_order", {"order_id": ORDER_ID}, "toolu_o")), answer("?")]
    )

    await _turn(_agent(engine, gateway, _on_mcp(store_tools)), _ref(), "Look up EO-101734")

    assert store_tools.calls == []
    assert _tool_results(gateway)[-1]["content"] == NOT_VERIFIED


async def test_listing_on_mcp_fills_in_the_verified_account(engine: AsyncEngine) -> None:
    account = _account()
    listed = {"checked_on": "2026-11-18", "orders": []}
    store_tools = FakeStoreTools({"list_recent_orders": listed})
    gateway = ScriptedGateway(replies=[calls(_send(account.email)), answer("Code sent.")])
    agent = _agent(engine, gateway, _on_mcp(store_tools, account.systems))
    ref = _ref()
    await _turn(agent, ref, "Verify me")
    gateway.replies += [
        calls(_check(_sent_code(account))),
        calls(tool_use("list_recent_orders", {}, "toolu_l")),
        answer("You have no recent orders."),
    ]

    await _turn(agent, ref, "Here's the code; what have I ordered?")

    assert store_tools.calls == [("list_recent_orders", {"customer_id": account.customer_id})]
    assert json.loads(_tool_results(gateway)[-1]["content"]) == listed


async def test_the_stores_mcp_server_down_is_the_order_system_down(engine: AsyncEngine) -> None:
    order_id, systems = _own_order()
    store_tools = FakeStoreTools(failure=UpstreamError("MCP server unavailable"))
    gateway = ScriptedGateway(
        replies=[
            calls(_verify(order_id=order_id)),
            calls(tool_use("get_order", {"order_id": order_id}, "toolu_o")),
            answer("The order system is down; try again shortly."),
        ]
    )

    await _turn(_agent(engine, gateway, _on_mcp(store_tools, systems)), _ref(), "Where is it?")

    order = _tool_results(gateway)[-1]
    assert order["is_error"] and order["content"] == ORDER_SYSTEM_DOWN
