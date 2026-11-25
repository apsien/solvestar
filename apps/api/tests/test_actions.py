"""The action executor through the agent's action tools: verification, the tenant's policy,
the mode, idempotency, retries, approvals, and what is recorded (DESIGN.md §9). Model
replies are scripted; the store is the in-memory fake. The approval steps run here as the
worker's activities call them; the workflow around them is tested in apps/worker."""

import json
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from agent_fakes import (
    CUSTOMER,
    NOW,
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
from sqlalchemy import create_engine, select, update
from sqlalchemy import text as sql
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from solvestar_api.agent import actions
from solvestar_api.agent.actions import (
    UNKNOWN_OUTCOME,
    WAITING_FOR_APPROVAL,
    WITH_THE_TEAM,
    _sent_for_approval,
    action_key,
)
from solvestar_api.agent.agent import OUTCOME_NOTICE, Agent, AgentEvent, TurnDone
from solvestar_api.agent.approvals import ApprovalSteps
from solvestar_api.agent.orders import NOT_VERIFIED
from solvestar_api.agent.store import AgentStore
from solvestar_api.agent.tools import RefundInput
from solvestar_api.policies import Policies
from solvestar_api.retrieval.search import Retriever
from solvestar_api.settings import Settings
from solvestar_api.tenants.config import ActionsConfig, TenantConfig, load_tenant_configs
from solvestar_db.models import Action, AgentMessage, Approval, AuditEvent, Conversation, Message
from solvestar_db.scope import sessions, tenant_scope
from solvestar_domain.channels import InboundMessage
from solvestar_domain.errors import ActionRejected
from solvestar_domain.models import Money, Order, OrderStatus, Refund, ShipmentStatus
from solvestar_policy.rules import PolicyDecision

pytestmark = pytest.mark.anyio

REPO_ROOT = Path(__file__).parents[3]
ALEMBIC_INI = Path(__file__).parents[1] / "alembic.ini"
TENANT = "eastwind-outdoor"
TENT = "EO-TNT-0101"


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
    url = make_database("solvestar_actions_test")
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


@pytest.fixture(autouse=True)
def no_approvals_waiting(database_url: str) -> None:
    # The tests share order ids: an approval another test left pending would hold up the same
    # action on the same order here.
    engine = create_engine(database_url)
    with engine.begin() as conn:
        conn.execute(update(Approval).where(Approval.status == "pending").values(status="expired"))
    engine.dispose()


@pytest.fixture(autouse=True)
def no_retry_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(actions, "RETRY_DELAYS", (0, 0))


# A customer of their own in each test, so the per-address code limit doesn't add up.


@dataclass
class Shop:
    systems: FakeSystems
    email: str
    customer_id: str

    @property
    def store(self) -> FakeCommerce:
        return self.systems.commerce_system


def _shop(*orders: Order) -> Shop:
    suffix = uuid.uuid4().hex[:6]
    customer = CUSTOMER.model_copy(update={"id": f"C-{suffix}", "email": f"c.{suffix}@example.com"})
    commerce = FakeCommerce(
        orders={o.id: o.model_copy(update={"customer_id": customer.id}) for o in orders},
        customers=[customer],
    )
    return Shop(FakeSystems(commerce_system=commerce), customer.email, customer.id)


def processing(order_id: str = "EO-200001") -> Order:
    return make_order().model_copy(
        update={"id": order_id, "status": OrderStatus.PROCESSING, "shipments": []}
    )


def delivered(order_id: str = "EO-200002", days_ago: int = 5) -> Order:
    order = make_order()
    shipment = order.shipments[0].model_copy(
        update={"status": ShipmentStatus.DELIVERED, "delivered_at": NOW - timedelta(days=days_ago)}
    )
    return order.model_copy(
        update={"id": order_id, "status": OrderStatus.DELIVERED, "shipments": [shipment]}
    )


@dataclass
class FakeApprovals:
    """Starts no workflow: records what would start, or fails as if Temporal were down."""

    down: bool = False
    started: list[tuple[Approval, timedelta]] = field(default_factory=list)

    async def start(self, approval: Approval, sla: timedelta) -> None:
        if self.down:
            raise ConnectionError("Temporal is down")
        self.started.append((approval, sla))

    async def conversation_event(self, conversation_id: uuid.UUID, event: str) -> None:
        pass


def _agent(
    engine: AsyncEngine,
    gateway: ScriptedGateway,
    shop: Shop,
    mode: str = "live",
    approvals: FakeApprovals | None = None,
) -> Agent:
    client = gateway.client()
    tenants: dict[str, TenantConfig] = {
        c.id: c.model_copy(update={"actions": ActionsConfig(mode=mode)})  # type: ignore[arg-type]
        for c in load_tenant_configs(REPO_ROOT / "config" / "tenants")
    }
    return Agent(
        engine,
        client,
        Retriever(engine, client, min_relevance=0.3),
        shop.systems,
        tenants,
        Settings(prompts_dir=REPO_ROOT / "config" / "prompts"),
        approvals,
    )


def _ref() -> str:
    return f"test-{uuid.uuid4().hex[:8]}"


async def _turn(agent: Agent, ref: str, message: str) -> TurnDone:
    inbound = InboundMessage(tenant_id=TENANT, channel="chat", conversation_ref=ref, text=message)
    events: list[AgentEvent] = [event async for event in agent.handle_message(inbound)]
    done = events[-1]
    assert isinstance(done, TurnDone)
    return done


async def _sign_in(agent: Agent, gateway: ScriptedGateway, shop: Shop, ref: str) -> None:
    """Sends a code to the shop's customer; the next turn's first reply should check it."""
    gateway.replies += [
        calls(tool_use("send_verification_code", {"email": shop.email}, "toolu_s")),
        answer("I've sent you a code."),
    ]
    await _turn(agent, ref, "Hi")


def _check(shop: Shop) -> Any:
    code = shop.systems.notifications_system.sent[-1][1]
    return calls(tool_use("check_verification_code", {"code": code}, "toolu_c"))


def _cancel(order_id: str = "EO-200001", tool_id: str = "toolu_a") -> Any:
    return tool_use("cancel_order", {"order_id": order_id, "reason": "changed my mind"}, tool_id)


def _refund(amount: str, order_id: str = "EO-200002", tool_id: str = "toolu_a") -> Any:
    return tool_use(
        "issue_refund",
        {"order_id": order_id, "amount": amount, "reason": "damaged", "skus": [TENT]},
        tool_id,
    )


def _results(gateway: ScriptedGateway) -> list[dict[str, Any]]:
    last = gateway.resolution_requests()[-1]["messages"]
    return [
        block
        for message in last
        if message["role"] == "user" and isinstance(message["content"], list)
        for block in message["content"]
        if block["type"] == "tool_result"
    ]


async def _actions(engine: AsyncEngine, conversation_id: uuid.UUID) -> list[Action]:
    async with engine.connect() as conn:
        rows = await conn.execute(select(Action).where(Action.conversation_id == conversation_id))
        return list(rows.all())  # type: ignore[arg-type]


async def _events(engine: AsyncEngine, conversation_id: uuid.UUID) -> list[AuditEvent]:
    async with engine.connect() as conn:
        rows = await conn.execute(
            select(AuditEvent)
            .where(AuditEvent.subject == str(conversation_id), AuditEvent.event.like("action.%"))
            .order_by(AuditEvent.id)
        )
        return list(rows.all())  # type: ignore[arg-type]


async def test_a_verified_account_cancels_its_processing_order(engine: AsyncEngine) -> None:
    shop = _shop(processing())
    gateway = ScriptedGateway()
    agent = _agent(engine, gateway, shop)
    ref = _ref()
    await _sign_in(agent, gateway, shop, ref)
    gateway.replies += [_check(shop), calls(_cancel()), answer("Your order is cancelled.")]

    done = await _turn(agent, ref, "123456, and please cancel EO-200001")

    result = json.loads(_results(gateway)[-1]["content"])
    assert result["result"] == "done"
    assert result["order"]["status"] == "cancelled"
    assert result["order"]["refunds"][0]["amount"] == "249.95 USD"
    assert shop.store.orders["EO-200001"].status is OrderStatus.CANCELLED
    ((method, key),) = shop.store.changes
    (action,) = await _actions(engine, done.conversation_id)
    assert (method, key) == ("cancel_order", action.idempotency_key)
    assert (action.status, action.mode, action.policy_outcome) == ("succeeded", "live", "allow")
    assert (action.tool, action.order_id, action.attempts) == ("cancel_order", "EO-200001", 1)
    assert action.policy_version == 5
    assert action.result["status"] == "cancelled"
    (event,) = await _events(engine, done.conversation_id)
    assert (event.event, event.actor) == ("action.succeeded", "ai")
    assert event.details["idempotency_key"] == key


async def test_an_order_verified_by_number_alone_cant_be_changed(engine: AsyncEngine) -> None:
    shop = _shop(processing())
    gateway = ScriptedGateway(
        replies=[
            calls(tool_use("verify_order", {"order_id": "EO-200001", "email": shop.email}, "v")),
            calls(_cancel()),
            answer("I need to verify your account first."),
        ]
    )

    done = await _turn(_agent(engine, gateway, shop), _ref(), "Cancel EO-200001")

    content = _results(gateway)[-1]["content"]
    assert content.startswith("Not done: the store's policy doesn't allow this.")
    assert "account must be verified" in content
    assert shop.store.changes == []
    (action,) = await _actions(engine, done.conversation_id)
    assert (action.status, action.policy_outcome) == ("denied", "deny")
    assert action.rule_ids == ["cancel-needs-account"]
    assert [e.event for e in await _events(engine, done.conversation_id)] == ["action.denied"]


async def test_unverified_orders_and_other_customers_orders_are_refused(
    engine: AsyncEngine,
) -> None:
    shop = _shop(processing())
    stranger = processing("EO-200009").model_copy(update={"customer_id": "C-someone-else"})
    shop.store.orders[stranger.id] = stranger
    gateway = ScriptedGateway(replies=[calls(_cancel()), answer("Please verify first.")])
    agent = _agent(engine, gateway, shop)

    done = await _turn(agent, _ref(), "Cancel EO-200001")
    assert _results(gateway)[-1]["content"] == NOT_VERIFIED
    assert await _actions(engine, done.conversation_id) == []

    ref = _ref()
    await _sign_in(agent, gateway, shop, ref)
    gateway.replies += [_check(shop), calls(_cancel("EO-200009")), answer("I can't.")]
    await _turn(agent, ref, "123456. Cancel EO-200009")
    assert _results(gateway)[-1]["content"] == NOT_VERIFIED
    assert shop.store.changes == []


async def test_policy_denials_explain_and_change_nothing(
    engine: AsyncEngine, metrics: Callable[[str], list[tuple[dict[str, Any], float]]]
) -> None:
    shop = _shop(delivered(days_ago=45))
    gateway = ScriptedGateway()
    agent = _agent(engine, gateway, shop)
    ref = _ref()
    await _sign_in(agent, gateway, shop, ref)
    ret = {"order_id": "EO-200002", "skus": [TENT], "reason": "changed_mind"}
    gateway.replies += [
        _check(shop),
        calls(tool_use("create_return", ret, "toolu_r")),
        answer("That's outside the window."),
    ]

    done = await _turn(agent, ref, "123456. I want to return my tent")

    assert "within 30 days of delivery" in _results(gateway)[-1]["content"]
    assert shop.store.changes == []
    (action,) = await _actions(engine, done.conversation_id)
    assert action.rule_ids == ["return-window"]
    assert metrics("policy.decisions") == [
        (
            {
                "tenant": "eastwind-outdoor",
                "tool": "create_return",
                "outcome": "deny",
                "mode": "live",
            },
            1,
        )
    ]


async def test_a_return_gives_its_fee_and_a_label_the_reply_may_link(engine: AsyncEngine) -> None:
    shop = _shop(delivered())
    gateway = ScriptedGateway()
    agent = _agent(engine, gateway, shop)
    ref = _ref()
    await _sign_in(agent, gateway, shop, ref)
    label = "https://returns.example/labels/EO-200002-RT1"
    ret = {"order_id": "eo-200002", "skus": [TENT, TENT], "reason": "changed_mind"}
    gateway.replies += [
        _check(shop),
        calls(tool_use("create_return", ret, "toolu_r")),
        answer(f"Done. Print [your label]({label}); see https://evil.example/x too."),
    ]

    done = await _turn(agent, ref, "123456. Return my tent please")

    result = json.loads(_results(gateway)[-1]["content"])
    assert (result["return_shipping"], result["label_url"]) == ("6.95 USD", label)
    assert f"[your label]({label})" in done.text
    assert "evil.example" not in done.text
    assert done.citations == []  # a label isn't a help-center citation
    (action,) = await _actions(engine, done.conversation_id)
    assert action.args == {"order_id": "EO-200002", "skus": [TENT], "reason": "changed_mind"}


async def test_the_store_refusing_is_reported(engine: AsyncEngine) -> None:
    shop = _shop(delivered())
    gateway = ScriptedGateway()
    agent = _agent(engine, gateway, shop)
    ref = _ref()
    await _sign_in(agent, gateway, shop, ref)
    first = {"order_id": "EO-200002", "skus": [TENT], "reason": "changed_mind"}
    again = {**first, "reason": "defective"}  # another request, so another key
    gateway.replies += [
        _check(shop),
        calls(tool_use("create_return", first, "toolu_1")),
        calls(tool_use("create_return", again, "toolu_2")),
        answer("It's already being returned."),
    ]

    done = await _turn(agent, ref, "123456. Return my tent")

    assert (
        _results(gateway)[-1]["content"] == "Not done: the store refused. Already being returned."
    )
    statuses = [(a.status, a.error_code) for a in await _actions(engine, done.conversation_id)]
    assert sorted(statuses, key=str) == [
        ("rejected", "items_already_returned"),
        ("succeeded", None),
    ]


async def test_a_repeated_action_returns_the_first_result(engine: AsyncEngine) -> None:
    shop = _shop(delivered())
    gateway = ScriptedGateway()
    agent = _agent(engine, gateway, shop)
    ref = _ref()
    await _sign_in(agent, gateway, shop, ref)
    gateway.replies += [_check(shop), calls(_refund("20")), answer("Refunded $20.")]
    await _turn(agent, ref, "123456. My tent arrived torn; refund $20")
    gateway.replies += [calls(_refund("20.00", "eo-200002", "toolu_b")), answer("Already done.")]

    done = await _turn(agent, ref, "Did the refund go through?")

    first, second = (r["content"] for r in _results(gateway)[-2:])
    assert first == second
    assert json.loads(second)["refunded"] == "20.00 USD"
    assert len(shop.store.changes) == 1
    assert len(shop.store.orders["EO-200002"].refunds) == 1
    (action,) = await _actions(engine, done.conversation_id)
    assert action.attempts == 1


async def test_a_policy_saved_in_the_console_is_enforced_and_described(
    engine: AsyncEngine,
) -> None:
    # Outdoor's admin raises the approval threshold for refunds from $100 (and $50 for
    # damage) to $500: a $120 refund for a damaged tent no longer needs approval.
    source = (REPO_ROOT / "config" / "tenants" / TENANT / "policy.yaml").read_text()
    for old, new in [
        ("gt: 100", "gt: 500"),
        ("Refunds over $100 are", "Refunds over $500 are"),
        ("toward the $100", "toward the $500"),
        ("order_refund_total: { gt: 50 }", "order_refund_total: { gt: 500 }"),
        ("Refunds over $50 for", "Refunds over $500 for"),
        ("toward the $50.", "toward the $500."),
    ]:
        assert old in source
        source = source.replace(old, new)
    shop = _shop(delivered())
    gateway = ScriptedGateway()
    agent = _agent(engine, gateway, shop)
    tenants = {c.id: c for c in load_tenant_configs(REPO_ROOT / "config" / "tenants")}
    policies = Policies(sessions(engine), tenants, REPO_ROOT / "config" / "tenants")
    saved = await policies.save(TENANT, source, tenants[TENANT].policy.version, "ada")
    try:
        ref = _ref()
        await _sign_in(agent, gateway, shop, ref)
        gateway.replies += [_check(shop), calls(_refund("120")), answer("Refunded $120.")]

        done = await _turn(agent, ref, "123456. My tent arrived torn; refund $120")
    finally:
        async with engine.begin() as conn:  # the module's other tests use the policy file
            await conn.execute(sql("DELETE FROM policies"))

    assert json.loads(_results(gateway)[-1]["content"])["refunded"] == "120.00 USD"
    (action,) = await _actions(engine, done.conversation_id)
    assert (action.status, action.policy_version) == ("succeeded", saved.version)
    system = gateway.resolution_requests()[-1]["system"][0]["text"]
    assert "Refunds over $500 are reviewed" in system
    assert "Refunds over $100" not in system


async def test_retries_with_the_same_key_until_the_store_answers(engine: AsyncEngine) -> None:
    shop = _shop(delivered())
    shop.store.unanswered = 2
    gateway = ScriptedGateway()
    agent = _agent(engine, gateway, shop)
    ref = _ref()
    await _sign_in(agent, gateway, shop, ref)
    gateway.replies += [_check(shop), calls(_refund("20")), answer("Refunded $20.")]

    done = await _turn(agent, ref, "123456. Refund $20 for the torn tent")

    assert json.loads(_results(gateway)[-1]["content"])["result"] == "done"
    assert len({key for _, key in shop.store.changes}) == 1
    assert len(shop.store.changes) == 3
    assert len(shop.store.orders["EO-200002"].refunds) == 1
    (action,) = await _actions(engine, done.conversation_id)
    assert (action.status, action.attempts) == ("succeeded", 3)


async def test_no_answer_leaves_the_outcome_unknown(engine: AsyncEngine) -> None:
    shop = _shop(delivered())
    shop.store.unanswered = 3
    gateway = ScriptedGateway()
    agent = _agent(engine, gateway, shop)
    ref = _ref()
    await _sign_in(agent, gateway, shop, ref)
    gateway.replies += [_check(shop), calls(_refund("20")), answer("I couldn't confirm it.")]

    done = await _turn(agent, ref, "123456. Refund $20 for the torn tent")

    result = _results(gateway)[-1]
    assert (result["content"], result["is_error"]) == (UNKNOWN_OUTCOME, True)
    (action,) = await _actions(engine, done.conversation_id)
    assert (action.status, action.error_code, action.attempts) == ("failed", "no_answer", 3)

    # Asked again, it retries with the same key: the store made the refund once.
    gateway.replies += [calls(_refund("20", tool_id="toolu_b")), answer("Refunded.")]
    await _turn(agent, ref, "Can you try again?")
    assert json.loads(_results(gateway)[-1]["content"])["refunded"] == "20.00 USD"
    assert len(shop.store.orders["EO-200002"].refunds) == 1
    (action,) = await _actions(engine, done.conversation_id)
    assert (action.status, action.attempts) == ("succeeded", 4)


async def test_an_action_needing_approval_goes_to_the_team(engine: AsyncEngine) -> None:
    shop = _shop(delivered(), processing())
    gateway = ScriptedGateway()
    agent = _agent(engine, gateway, shop)
    ref = _ref()
    await _sign_in(agent, gateway, shop, ref)
    gateway.replies += [
        _check(shop),
        calls(_refund("120"), _cancel(tool_id="toolu_b")),
        answer("The team will review it."),
    ]

    done = await _turn(agent, ref, "123456. Refund $120 and cancel my other order")

    approval, cancel = _results(gateway)[-2:]
    assert approval["content"].startswith(
        "Not done yet: Refunds over $100 are reviewed by the support team first."
    )
    assert "reply to the customer by email" in approval["content"]
    assert cancel["content"] == WITH_THE_TEAM
    assert done.escalated
    assert shop.store.changes == []
    (ticket,) = shop.systems.helpdesk_system.tickets.values()
    assert "Approval needed: refund 120.00 on order EO-200002" in ticket["subject"]
    assert "refund-approval-amount" in ticket["body"]
    (action,) = await _actions(engine, done.conversation_id)
    assert (action.status, action.policy_outcome) == ("pending_approval", "require_approval")
    async with engine.connect() as conn:
        status = await conn.scalar(
            select(Conversation.status).where(Conversation.id == done.conversation_id)
        )
    assert status == "escalated"


async def test_dry_run_hands_allowed_actions_to_the_team(engine: AsyncEngine) -> None:
    shop = _shop(processing())
    gateway = ScriptedGateway()
    agent = _agent(engine, gateway, shop, mode="dry_run")
    ref = _ref()
    await _sign_in(agent, gateway, shop, ref)
    gateway.replies += [_check(shop), calls(_cancel()), answer("The team will cancel it.")]

    done = await _turn(agent, ref, "123456. Cancel EO-200001")

    assert _results(gateway)[-1]["content"].startswith(
        "Not done yet: The store's team makes this change."
    )
    assert done.escalated
    assert shop.store.changes == []
    (ticket,) = shop.systems.helpdesk_system.tickets.values()
    assert "Allowed in dry run: cancel order EO-200001" in ticket["subject"]
    (action,) = await _actions(engine, done.conversation_id)
    assert (action.status, action.mode, action.policy_outcome) == (
        "handed_over",
        "dry_run",
        "allow",
    )


async def test_an_address_change_and_items_not_in_the_order(engine: AsyncEngine) -> None:
    shop = _shop(processing(), delivered())
    gateway = ScriptedGateway()
    agent = _agent(engine, gateway, shop)
    ref = _ref()
    await _sign_in(agent, gateway, shop, ref)
    address = {
        "order_id": "EO-200001",
        "line1": "99 New St",
        "line2": "",
        "city": "Denver",
        "region": "co",
        "postal_code": "80202",
    }
    ret = {"order_id": "EO-200002", "skus": ["EO-NOPE"], "reason": "other"}
    gateway.replies += [
        _check(shop),
        calls(tool_use("update_shipping_address", address, "toolu_a")),
        calls(tool_use("create_return", ret, "toolu_r")),
        answer("Updated; which item did you mean?"),
    ]

    await _turn(agent, ref, "123456. Ship EO-200001 to 99 New St, Denver CO 80202")

    moved, missing = _results(gateway)[-2:]
    assert json.loads(moved["content"])["order"]["ships_to"] == "Denver, CO"
    new = shop.store.orders["EO-200001"].shipping_address
    assert (new.line1, new.line2, new.region, new.country) == ("99 New St", None, "CO", "US")
    assert missing["is_error"] is True
    assert "EO-NOPE" in missing["content"]


async def test_the_arguments_and_the_transcript_are_stored_encrypted(engine: AsyncEngine) -> None:
    shop = _shop(processing())
    gateway = ScriptedGateway()
    agent = _agent(engine, gateway, shop)
    ref = _ref()
    await _sign_in(agent, gateway, shop, ref)
    address = {
        "order_id": "EO-200001",
        "line1": "742 Evergreen Terrace",
        "line2": "",
        "city": "Denver",
        "region": "CO",
        "postal_code": "80202",
    }
    gateway.replies += [
        _check(shop),
        calls(tool_use("update_shipping_address", address, "toolu_a")),
        answer("Updated."),
    ]

    done = await _turn(agent, ref, "123456. Ship EO-200001 to 742 Evergreen Terrace")

    async with engine.connect() as conn:
        args = await conn.scalar(
            sql("SELECT args FROM actions WHERE conversation_id = :c"), {"c": done.conversation_id}
        )
        transcript = (
            await conn.scalars(
                sql("SELECT content FROM agent_messages WHERE conversation_id = :c"),
                {"c": done.conversation_id},
            )
        ).all()
    for raw in [args, *transcript]:
        assert isinstance(raw, bytes)
        assert b"Evergreen" not in raw and shop.email.encode() not in raw
    (action,) = await _actions(engine, done.conversation_id)
    assert action.args["line1"] == "742 Evergreen Terrace"  # read back as it was
    assert "742 Evergreen Terrace" in json.dumps(gateway.resolution_requests()[-1])


def test_the_key_ignores_the_order_of_items_and_trailing_zeros() -> None:
    conversation = uuid.uuid4()
    one = action_key(conversation, "create_return", {"skus": ["A", "B"], "order_id": "EO-1"})
    two = action_key(conversation, "create_return", {"order_id": "EO-1", "skus": ["A", "B"]})
    assert one == two
    assert one != action_key(uuid.uuid4(), "create_return", {"order_id": "EO-1", "skus": ["A"]})

    twenty, twenty_00 = (
        actions._request(
            "issue_refund",
            RefundInput(order_id="eo-1", amount=Decimal(amount), reason="lost", skus=["B", "A"]),
        )
        for amount in ("20", "20.00")
    )
    assert twenty.args == twenty_00.args
    assert twenty.args == {
        "order_id": "EO-1",
        "amount": "20.00",
        "reason": "lost",
        "skus": ["A", "B"],
    }


# Approvals: the executor sends the action for a decision; the worker's steps act on it.


async def _waiting_for_approval(
    engine: AsyncEngine, shop: Shop, approvals: FakeApprovals
) -> tuple[Agent, ScriptedGateway, str, TurnDone]:
    """A $120 refund sent for approval, with a cancel asked for in the same step."""
    gateway = ScriptedGateway()
    agent = _agent(engine, gateway, shop, approvals=approvals)
    ref = _ref()
    await _sign_in(agent, gateway, shop, ref)
    gateway.replies += [
        _check(shop),
        calls(_refund("120"), _cancel(tool_id="toolu_b")),
        answer("The store's team will review it."),
    ]
    done = await _turn(agent, ref, "123456. Refund $120 and cancel my other order")
    return agent, gateway, ref, done


def _steps(engine: AsyncEngine, agent: Agent, shop: Shop) -> ApprovalSteps:
    store = AgentStore(sessions(engine))
    return ApprovalSteps(store, shop.systems, agent.execute_approved, agent.hand_over)


async def _rows(engine: AsyncEngine, model: Any, conversation_id: uuid.UUID) -> list[Any]:
    async with engine.connect() as conn:
        rows = await conn.execute(select(model).where(model.conversation_id == conversation_id))
        return list(rows.all())


async def _status(engine: AsyncEngine, conversation_id: uuid.UUID) -> str:
    async with engine.connect() as conn:
        status = await conn.scalar(
            select(Conversation.status).where(Conversation.id == conversation_id)
        )
    return str(status)


async def test_smaller_refunds_on_one_order_count_toward_the_review_threshold(
    engine: AsyncEngine,
) -> None:
    # $45 for damage needs no review; $40 more on the same order makes $85, over the $50
    # that damage refunds are reviewed from.
    shop = _shop(delivered())
    approvals = FakeApprovals()
    gateway = ScriptedGateway()
    agent = _agent(engine, gateway, shop, approvals=approvals)
    ref = _ref()
    await _sign_in(agent, gateway, shop, ref)
    gateway.replies += [_check(shop), calls(_refund("45")), answer("Refunded $45.")]
    await _turn(agent, ref, "123456. My tent arrived torn; refund $45")
    gateway.replies += [calls(_refund("40", tool_id="toolu_b")), answer("Sent for review.")]

    done = await _turn(agent, ref, "And $40 more please")

    first, second = sorted(await _actions(engine, done.conversation_id), key=lambda a: a.created_at)
    assert (first.status, second.status) == ("succeeded", "pending_approval")
    assert second.rule_ids == ["refund-approval-damage-claim"]
    assert len(shop.store.orders["EO-200002"].refunds) == 1


async def test_an_action_needing_approval_waits_for_a_decision(engine: AsyncEngine) -> None:
    shop = _shop(delivered(), processing())
    approvals = FakeApprovals()

    _, gateway, _, done = await _waiting_for_approval(engine, shop, approvals)

    refund, cancel = _results(gateway)[-2:]
    assert refund["content"].startswith(
        "Not done yet: this needs approval from the store's team (Refunds over $100"
    )
    assert "will hear back in this chat and by email, within 24 hours" in refund["content"]
    assert cancel["content"] == WAITING_FOR_APPROVAL
    assert not done.escalated and shop.systems.helpdesk_system.tickets == {}
    assert shop.store.changes == []
    assert await _status(engine, done.conversation_id) == "pending_approval"
    (approval,) = await _rows(engine, Approval, done.conversation_id)
    (action,) = await _actions(engine, done.conversation_id)
    assert (approval.status, approval.action_id) == ("pending", action.id)
    assert approval.workflow_id == f"approval-{approval.id}"
    ((started, sla),) = approvals.started
    assert (started.id, sla) == (approval.id, timedelta(hours=24))


async def test_a_request_already_waiting_for_approval_isnt_sent_again(engine: AsyncEngine) -> None:
    # The same refund asked for in a second conversation while the first still waits.
    shop = _shop(delivered(), processing())
    approvals = FakeApprovals()
    agent, gateway, _, _ = await _waiting_for_approval(engine, shop, approvals)
    ref = _ref()
    await _sign_in(agent, gateway, shop, ref)
    gateway.replies += [_check(shop), calls(_refund("120")), answer("It's already being reviewed.")]

    done = await _turn(agent, ref, "123456. Refund $120 please")

    assert _results(gateway)[-1]["content"].startswith(
        "Not done: a request to refund 120.00 on order EO-200002 is already waiting for approval"
    )
    assert await _rows(engine, Approval, done.conversation_id) == []
    assert len(approvals.started) == 1
    assert await _status(engine, done.conversation_id) == "active"
    # A different action on the same order isn't held up by it.
    gateway.replies += [calls(_cancel("EO-200002", tool_id="toolu_b")), answer("Can't cancel.")]
    await _turn(agent, ref, "Then cancel it")
    assert "already waiting" not in _results(gateway)[-1]["content"]


async def test_without_temporal_an_approval_goes_to_the_team(engine: AsyncEngine) -> None:
    shop = _shop(delivered(), processing())

    _, gateway, _, done = await _waiting_for_approval(engine, shop, FakeApprovals(down=True))

    assert "Approval needed" in next(iter(shop.systems.helpdesk_system.tickets.values()))["subject"]
    assert done.escalated and await _status(engine, done.conversation_id) == "escalated"
    assert _results(gateway)[-1]["content"] == WITH_THE_TEAM
    (approval,) = await _rows(engine, Approval, done.conversation_id)
    assert approval.status == "not_started"


async def test_an_approved_change_is_made_once_and_the_customer_told(engine: AsyncEngine) -> None:
    shop = _shop(delivered(), processing())
    agent, gateway, ref, done = await _waiting_for_approval(engine, shop, FakeApprovals())
    steps = _steps(engine, agent, shop)
    (approval,) = await _rows(engine, Approval, done.conversation_id)
    approval_id = str(approval.id)

    assert await steps.decide(approval_id, "approved", "sam", None)
    assert not await steps.decide(approval_id, "rejected", "alex", "no")  # already decided
    await steps.execute(approval_id)
    await steps.execute(approval_id)  # a retried activity: no second refund
    await steps.finish(approval_id, "done")
    await steps.finish(approval_id, "done")  # retried: told once

    (change,) = shop.store.changes
    assert change[0] == "issue_refund"
    assert [r.amount.amount for r in shop.store.orders["EO-200002"].refunds] == [Decimal("120.00")]
    (action,) = await _actions(engine, done.conversation_id)
    assert (action.status, action.approved_by) == ("succeeded", "sam")
    events = [(e.event, e.actor) for e in await _events(engine, done.conversation_id)]
    assert events == [("action.pending_approval", "ai"), ("action.succeeded", "sam")]
    told = "Good news: the store's team approved your request, and $120.00 is refunded"
    messages = [m.body for m in await _rows(engine, Message, done.conversation_id)]
    assert sum(told in body for body in messages) == 1
    ((customer, subject, body),) = shop.systems.notifications_system.messages
    assert (customer, subject) == (shop.customer_id, "Your request about order EO-200002")
    assert body.startswith(told)
    assert await _status(engine, done.conversation_id) == "active"

    # The model hears the outcome with the customer's next message, once.
    gateway.replies += [answer("Glad it's sorted."), answer("You're welcome.")]
    await _turn(agent, ref, "Great, thanks")
    await _turn(agent, ref, "Bye")
    users = [
        row.content
        for row in sorted(await _rows(engine, AgentMessage, done.conversation_id), key=_seq)
        if row.role == "user" and row.content[-1].get("type") == "text"
    ]
    assert users[-2][0]["text"].startswith(OUTCOME_NOTICE) and told in users[-2][0]["text"]
    assert users[-2][1]["text"] == "Great, thanks"
    assert users[-1] == [{"type": "text", "text": "Bye"}]


def _seq(row: Any) -> int:
    return int(row.seq)


async def test_a_rejected_request_is_explained_and_not_retried(engine: AsyncEngine) -> None:
    shop = _shop(delivered(), processing())
    agent, gateway, ref, done = await _waiting_for_approval(engine, shop, FakeApprovals())
    steps = _steps(engine, agent, shop)
    (approval,) = await _rows(engine, Approval, done.conversation_id)

    await steps.decide(str(approval.id), "rejected", "sam", "The damage photo is unclear.")
    await steps.finish(str(approval.id), "rejected")

    messages = [m.body for m in await _rows(engine, Message, done.conversation_id)]
    assert any(
        "couldn't approve it. Their note: The damage photo is unclear." in m for m in messages
    )
    assert shop.store.changes == []
    gateway.replies += [calls(_refund("120")), answer("It wasn't approved.")]
    await _turn(agent, ref, "Please refund the $120 anyway")
    assert _results(gateway)[-1]["content"] == (
        "Not done: the store's team reviewed this request and didn't approve it. Their note: "
        "The damage photo is unclear."
    )


async def test_a_refusal_after_approval_goes_to_the_team(engine: AsyncEngine) -> None:
    shop = _shop(delivered(), processing())
    agent, _, _, done = await _waiting_for_approval(engine, shop, FakeApprovals())
    steps = _steps(engine, agent, shop)
    (approval,) = await _rows(engine, Approval, done.conversation_id)
    order = shop.store.orders["EO-200002"]
    earlier = Refund(id="R0", amount=Money(amount=Decimal(200)), reason="earlier", created_at=NOW)
    shop.store.orders["EO-200002"] = order.model_copy(update={"refunds": [earlier]})

    await steps.decide(str(approval.id), "approved", "sam", None)
    with pytest.raises(ActionRejected) as refused:
        await steps.execute(str(approval.id))
    await steps.finish(str(approval.id), "refused", refused.value.message)

    (action,) = await _actions(engine, done.conversation_id)
    assert (action.status, action.error_code) == ("rejected", "amount_exceeds_refundable")
    assert await _status(engine, done.conversation_id) == "escalated"
    (ticket,) = shop.systems.helpdesk_system.tickets.values()
    assert "An approved change couldn't be made" in ticket["subject"]
    messages = [m.body for m in await _rows(engine, Message, done.conversation_id)]
    assert any("was approved, but the store's system couldn't complete it" in m for m in messages)


def test_by_email_the_customer_hears_back_by_email() -> None:
    decision = PolicyDecision(
        outcome="require_approval", rule_ids=["r"], reason="Refunds over $100", policy_version=1
    )
    outcome = _sent_for_approval(decision, 24, "email")
    assert "The customer will hear back by email, within 24 hours." in outcome.content
