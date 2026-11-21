"""The email queue's metrics (DESIGN.md §16.2), read from a database: per tenant, inbound
emails not answered yet and replies not sent yet, how many and how old the oldest is."""

import uuid
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, update
from sqlalchemy import text as sql
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from solvestar_api.agent.store import AgentStore
from solvestar_api.email.queue import EmailQueue
from solvestar_db.models import Conversation, Email
from solvestar_db.scope import sessions, tenant_scope

pytestmark = pytest.mark.anyio

ALEMBIC_INI = Path(__file__).parents[1] / "alembic.ini"
Points = Callable[[str], list[tuple[dict[str, Any], float]]]
SUPPORT = {"address": "support@eastwind-outdoor.example", "name": "Eastwind Outdoor"}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="module")
def database_url(make_database: Callable[[str], str]) -> str:
    url = make_database("solvestar_email_queue_test")
    config = Config(ALEMBIC_INI)
    config.attributes["database_url"] = url
    command.upgrade(config, "head")
    engine = create_engine(url)
    with engine.begin() as conn:
        for tenant_id in ("eastwind-outdoor", "eastwind-home"):
            conn.execute(
                sql("INSERT INTO tenants (id, name, config_version) VALUES (:id, :id, 1)"),
                {"id": tenant_id},
            )
    engine.dispose()
    return url


@pytest.fixture
async def engine(database_url: str) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(database_url)
    yield engine
    await engine.dispose()


async def _inbound(store: AgentStore, tenant_id: str) -> tuple[Conversation, Email]:
    message_id = f"<{uuid.uuid4().hex}@example.com>"
    conversation = await store.conversation(tenant_id, "email", message_id)
    fields = {
        "message_id": message_id,
        "thread_id": message_id,
        "subject": "Returns",
        "sender": {"address": "jo.park@example.com", "name": "Jo Park"},
        "body": "How long do I have?",
    }
    await store.add_email(conversation, fields, "How long do I have?", [])
    email = await store.email_by_message_id(message_id)
    assert email is not None
    return conversation, email


async def test_the_queue_is_read_per_tenant(engine: AsyncEngine, metrics: Points) -> None:
    store = AgentStore(sessions(engine))
    with tenant_scope("eastwind-outdoor"):
        await _inbound(store, "eastwind-outdoor")  # waiting for an answer
        _, late = await _inbound(store, "eastwind-outdoor")
        conversation, answered = await _inbound(store, "eastwind-outdoor")
        await store.add_reply_email(conversation, answered, "30 days.", SUPPORT, answered=True)
    with tenant_scope("eastwind-home"):
        await _inbound(store, "eastwind-home")
    async with engine.begin() as conn:  # one arrived 10 minutes ago
        await conn.execute(
            update(Email)
            .where(Email.id == late.id)
            .values(received_at=Email.received_at - sql("interval '10 minutes'"))
        )

    queue = EmailQueue(sessions(engine))
    try:
        await queue.read()
        depth = metrics("email.queue.depth")
        age = {(a["tenant"], a["queue"]): v for a, v in metrics("email.queue.oldest_age")}
    finally:
        queue.stop()

    assert sorted((a["tenant"], a["queue"], v) for a, v in depth) == [
        ("eastwind-home", "to_answer", 1),
        ("eastwind-outdoor", "to_answer", 2),
        ("eastwind-outdoor", "to_send", 1),
    ]
    assert 600 <= age[("eastwind-outdoor", "to_answer")] < 660
    assert age[("eastwind-outdoor", "to_send")] < 60
    assert metrics("email.queue.depth") == []  # once stopped, not reported
