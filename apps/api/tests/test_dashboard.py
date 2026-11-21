"""The console's business dashboard (Project Plan §6.3), against a database with known
conversations: volume, the automated resolution rate, escalations by reason, resolutions,
and cost. Who may see it is in test_console's endpoint matrix."""

import uuid
from collections.abc import AsyncIterator, Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from solvestar_api.agent.lifecycle import TEAM_SOLVED
from solvestar_api.agent.store import AgentStore
from solvestar_api.agent.triage import PERSON_REQUESTED
from solvestar_api.console.dashboard import dashboard
from solvestar_db.models import Conversation
from solvestar_db.scope import sessions, tenant_scope

pytestmark = pytest.mark.anyio

ALEMBIC_INI = Path(__file__).parents[1] / "alembic.ini"
OUTDOOR, HOME = "eastwind-outdoor", "eastwind-home"
TODAY = datetime.now(UTC).date()


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def database_url(make_database: Callable[[str], str]) -> str:
    url = make_database("solvestar_dashboard_test")
    config = Config(ALEMBIC_INI)
    config.attributes["database_url"] = url
    command.upgrade(config, "head")
    engine = create_engine(url)
    with engine.begin() as conn:
        for tenant_id in (OUTDOOR, HOME):
            conn.execute(
                text("INSERT INTO tenants (id, name, config_version) VALUES (:id, :id, 1)"),
                {"id": tenant_id},
            )
    engine.dispose()
    return url


@pytest.fixture
async def engine(database_url: str) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(database_url)
    yield engine
    await engine.dispose()


async def _conversation(
    store: AgentStore, tenant_id: str, channel: str = "chat", intent: str | None = None
) -> Conversation:
    with tenant_scope(tenant_id):
        conversation = await store.conversation(tenant_id, channel, f"c-{uuid.uuid4().hex}")
        if intent:
            await store.set_intent(conversation, intent)
    return conversation


async def _resolve(store: AgentStore, conversation: Conversation, was: str, reason: str) -> None:
    with tenant_scope(conversation.tenant_id):
        assert await store.resolve(conversation.id, was, "system", reason) is not None


async def _escalate(store: AgentStore, conversation: Conversation, actor: str, reason: str) -> None:
    with tenant_scope(conversation.tenant_id):
        await store.escalate(conversation, actor, reason, "Summary.")


async def _cost(engine: AsyncEngine, tenant_id: str, usd: str, day: date) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO metering (id, tenant_id, route, platform, model, outcome, attempts,"
                " input_tokens, output_tokens, cache_creation_input_tokens,"
                " cache_read_input_tokens, cost_usd, latency_ms, created_at)"
                " VALUES (:id, :tenant, 'resolution', 'anthropic', 'm', 'ok', 1, 1, 1, 0, 0,"
                " :usd, 100, :at)"
            ),
            {
                "id": uuid.uuid4(),
                "tenant": tenant_id,
                "usd": Decimal(usd),
                "at": datetime(day.year, day.month, day.day, 12, tzinfo=UTC),
            },
        )


async def test_the_dashboard_counts_a_stores_period(engine: AsyncEngine) -> None:
    store = AgentStore(sessions(engine))
    idle = "no message for 24 hours after the AI's answer."
    # Resolved by the AI, never handed over: automated.
    automated = await _conversation(store, OUTDOOR, intent="order_status")
    await _resolve(store, automated, "active", idle)
    # Handed to the team on the customer's request, then the team's ticket solved.
    by_team = await _conversation(store, OUTDOOR, "email", intent="returns_refunds")
    await _escalate(store, by_team, "system", PERSON_REQUESTED)
    await _resolve(store, by_team, "escalated", TEAM_SOLVED)
    # The model handed over (its own words as the reason).
    model = await _conversation(store, OUTDOOR)
    await _escalate(store, model, "ai", "Wants to talk about a warranty claim")
    # Resolved by the AI, then reopened: not automated.
    reopened = await _conversation(store, OUTDOOR, intent="order_status")
    await _resolve(store, reopened, "active", idle)
    with tenant_scope(OUTDOOR):
        found = await store.get(reopened.id)
        assert await store.reopen(found)
    # Still with the AI: no outcome yet.
    await _conversation(store, OUTDOOR, intent="shipping")
    # Another store's, and one from before the period: not counted.
    await _conversation(store, HOME, intent="order_status")
    old = await _conversation(store, OUTDOOR, intent="order_status")
    async with engine.begin() as conn:
        await conn.execute(
            update(Conversation)
            .where(Conversation.id == old.id)
            .values(started_at=datetime.now(UTC) - timedelta(days=40))
        )
    await _cost(engine, OUTDOOR, "0.30", TODAY)
    await _cost(engine, OUTDOOR, "0.06", TODAY - timedelta(days=2))
    await _cost(engine, OUTDOOR, "5.00", TODAY - timedelta(days=40))  # before the period
    await _cost(engine, HOME, "1.00", TODAY)

    result = await dashboard(sessions(engine), OUTDOOR, 30, TODAY)

    totals = result["totals"]
    assert (result["from"], result["to"]) == (TODAY - timedelta(days=29), TODAY)
    assert totals["conversations"] == 5
    assert totals["by_channel"] == {"chat": 4, "email": 1}
    assert totals["by_intent"] == {
        "order_status": 2,
        "returns_refunds": 1,
        "unknown": 1,
        "shipping": 1,
    }
    assert (totals["outcomes"], totals["automated"]) == (4, 1)
    assert totals["automated_resolution_rate"] == 0.25
    assert totals["escalations"] == 2
    assert totals["escalations_by_reason"] == {
        "customer_asked": 1,
        "abusive": 0,
        "high_risk": 0,
        "model": 1,
        "system": 0,
    }
    assert (totals["resolved_by_ai"], totals["resolved_by_team"]) == (2, 1)
    assert totals["model_cost_usd"] == "0.3600"
    assert totals["cost_per_resolution_usd"] == "0.1200"  # $0.36 over 3 resolutions

    daily = result["daily"]
    assert len(daily) == 30 and daily[-1]["date"] == TODAY
    assert daily[-1]["conversations"] == 5
    assert daily[-1]["model_cost_usd"] == "0.3000"
    assert daily[-3]["model_cost_usd"] == "0.0600"
    assert sum(day["escalations"] for day in daily) == 2


async def test_with_nothing_yet_there_is_no_rate(engine: AsyncEngine) -> None:
    result = await dashboard(sessions(engine), OUTDOOR, 7, TODAY)

    assert result["totals"]["conversations"] == 0
    assert result["totals"]["automated_resolution_rate"] is None
    assert result["totals"]["cost_per_resolution_usd"] is None
    assert len(result["daily"]) == 7
