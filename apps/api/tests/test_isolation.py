"""Cross-tenant isolation in the data layer (DESIGN.md §13): with two tenants' records in
one database, a tenant's scope sees and changes only its own, and a statement without a
scope fails. The chat endpoints are checked in test_chat.py, search in test_search.py, and
the worker's activities in apps/worker."""

import uuid
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, delete, event, func, inspect, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from solvestar_api.agent.store import AgentStore
from solvestar_db.models import AuditEvent, Base, Conversation, Message
from solvestar_db.scope import (
    TENANT_OWNED,
    NoTenantScope,
    WrongTenant,
    sessions,
    system_scope,
    tenant_scope,
)

pytestmark = pytest.mark.anyio

ALEMBIC_INI = Path(__file__).parents[1] / "alembic.ini"
OUTDOOR, HOME = "eastwind-outdoor", "eastwind-home"


@pytest.fixture(scope="module")
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="module")
def database_url(make_database: Callable[[str], str]) -> str:
    url = make_database("solvestar_isolation_test")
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


async def _conversation(store: AgentStore, tenant_id: str) -> Conversation:
    """A conversation with a message and an audit event, written in its tenant's scope."""
    with tenant_scope(tenant_id):
        conversation = await store.conversation(tenant_id, "chat", f"iso-{uuid.uuid4().hex}")
        await store.add_message(conversation, "customer", f"Hello from {tenant_id}")
        await store.audit(conversation, "system", "test.event", {})
    return conversation


async def test_a_scope_sees_only_its_tenants_records(engine: AsyncEngine) -> None:
    store = AgentStore(sessions(engine))
    outdoor = await _conversation(store, OUTDOOR)
    home = await _conversation(store, HOME)

    with tenant_scope(OUTDOOR):
        assert (await store.get(outdoor.id)).tenant_id == OUTDOOR
        with pytest.raises(LookupError):
            await store.get(home.id)  # looked up by its id: still not there
        assert await store.find(HOME, "chat", home.external_ref) is None
        assert await store.history(home.id) == []
        assert await store.history(outdoor.id) == [("customer", "Hello from eastwind-outdoor")]
        assert await store.event_at(home.id, "test.event") is None
        async with sessions(engine)() as session:
            tenants = set(await session.scalars(select(Message.tenant_id)))
            audited = set(await session.scalars(select(AuditEvent.tenant_id)))
    assert tenants == audited == {OUTDOOR}


async def test_a_scope_changes_only_its_tenants_records(engine: AsyncEngine) -> None:
    store = AgentStore(sessions(engine))
    home = await _conversation(store, HOME)

    with tenant_scope(OUTDOOR):
        with pytest.raises(LookupError):
            await store.resolve(home.id, "active", "system", "not this store's")
        async with sessions(engine).begin() as session:
            changed = await session.execute(
                update(Conversation).where(Conversation.id == home.id).values(status="closed")
            )
            removed = await session.execute(
                delete(Message).where(Message.conversation_id == home.id)
            )
        with pytest.raises(WrongTenant):
            await store.add_message(home, "assistant", "written into another store")

    assert changed.rowcount == 0 and removed.rowcount == 0  # type: ignore[attr-defined]
    with tenant_scope(HOME):
        assert (await store.get(home.id)).status == "active"
        assert await store.history(home.id) == [("customer", "Hello from eastwind-home")]


async def test_no_scope_fails_and_the_system_scope_sees_every_tenant(engine: AsyncEngine) -> None:
    store = AgentStore(sessions(engine))
    outdoor = await _conversation(store, OUTDOOR)
    home = await _conversation(store, HOME)

    with pytest.raises(NoTenantScope):
        await store.get(outdoor.id)
    with system_scope():
        async with sessions(engine)() as session:
            ids = set(await session.scalars(select(Conversation.id)))
    assert {outdoor.id, home.id} <= ids
    assert await store.tenant_of(Conversation, home.id) == HOME  # sets its own scope


def test_every_tenant_owned_table_is_scoped() -> None:
    owned = {
        mapper.class_
        for mapper in Base.registry.mappers
        if "tenant_id" in mapper.columns and mapper.class_.__tablename__ != "tenants"
    }
    assert owned == set(TENANT_OWNED) and len(owned) == 15


@pytest.mark.parametrize("model", TENANT_OWNED, ids=lambda model: model.__name__)
async def test_each_statement_on_a_tenant_owned_table_is_filtered(
    engine: AsyncEngine, model: Any
) -> None:
    statements: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, parameters: Any, *args: Any) -> None:
        statements.append(statement % parameters if isinstance(parameters, dict) else statement)

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    key = inspect(model).primary_key[0]
    try:
        with tenant_scope(OUTDOOR):
            async with sessions(engine)() as session:
                await session.execute(select(func.count()).select_from(model))
                await session.execute(update(model).where(key.is_(None)).values(tenant_id=OUTDOOR))
                await session.execute(delete(model).where(key.is_(None)))
                await session.rollback()
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)

    table = model.__tablename__
    assert len(statements) == 3
    assert all(f"{table}.tenant_id = eastwind-outdoor::VARCHAR" in s for s in statements), (
        statements
    )
