import json
import uuid
from collections.abc import Callable
from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from solvestar_db.models import Action, AgentMessage, Base, Conversation

ALEMBIC_INI = Path(__file__).parents[1] / "alembic.ini"


def _config(url: str) -> Config:
    config = Config(ALEMBIC_INI)
    config.attributes["database_url"] = url
    return config


@pytest.fixture
def database_url(make_database: Callable[[str], str]) -> str:
    return make_database("solvestar_migrations_test")


def test_upgrade_downgrade_upgrade(database_url: str) -> None:
    config = _config(database_url)
    engine = create_engine(database_url)

    command.upgrade(config, "head")
    assert {
        "tenants",
        "conversations",
        "messages",
        "audit_events",
        "metering",
        "kb_chunks",
        "content_gaps",
        "agent_messages",
    } <= set(inspect(engine).get_table_names())

    command.downgrade(config, "base")
    assert set(inspect(engine).get_table_names()) == {"alembic_version"}

    command.upgrade(config, "head")
    engine.dispose()


def test_migrations_match_models(database_url: str) -> None:
    command.upgrade(_config(database_url), "head")
    engine = create_engine(database_url)

    with engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)

    engine.dispose()
    assert diff == []


def test_audit_events_are_append_only(database_url: str) -> None:
    command.upgrade(_config(database_url), "head")
    engine = create_engine(database_url)
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO tenants (id, name, config_version) VALUES ('t1', 'T', 1)"))
        conn.execute(
            text("INSERT INTO audit_events (tenant_id, actor, event) VALUES ('t1', 'system', 'x')")
        )

    for statement in ("UPDATE audit_events SET actor = 'someone'", "DELETE FROM audit_events"):
        with pytest.raises(DBAPIError, match="append-only"), engine.begin() as conn:
            conn.execute(text(statement))
    engine.dispose()


def test_rows_from_before_encryption_are_read_and_a_downgrade_keeps_them(
    database_url: str,
) -> None:
    config = _config(database_url)
    command.upgrade(config, "0010")
    engine = create_engine(database_url)
    content = [{"type": "text", "text": "Ship it to 99 New St"}]
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO tenants (id, name, config_version) VALUES ('t1', 'T', 1)"))
        conn.execute(
            text(
                "INSERT INTO conversations (id, tenant_id, channel, external_ref, status, stage) "
                "VALUES ('00000000-0000-0000-0000-000000000001', 't1', 'chat', 'c1', 'active', "
                "'production')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO agent_messages (id, conversation_id, tenant_id, seq, role, content) "
                "VALUES (gen_random_uuid(), '00000000-0000-0000-0000-000000000001', 't1', 1, "
                "'user', CAST(:content AS jsonb))"
            ),
            {"content": json.dumps(content)},
        )

    command.upgrade(config, "head")
    with Session(engine) as session:
        assert session.scalars(select(AgentMessage.content)).all() == [content]  # as it was
        conversation = session.get(Conversation, uuid.UUID(int=1))
        assert conversation is not None
        session.add(
            Action(
                tenant_id="t1",
                conversation_id=conversation.id,
                tool="update_shipping_address",
                order_id="EO-1",
                args={"line1": "742 Evergreen Terrace"},
                idempotency_key="k1",
                status="succeeded",
                mode="live",
            )
        )
        session.commit()

    command.downgrade(config, "0010")
    with engine.connect() as conn:
        assert conn.scalar(text("SELECT content FROM agent_messages")) == content
        encrypted = conn.scalar(text("SELECT args FROM actions"))
    assert isinstance(encrypted, str) and "Evergreen" not in encrypted  # still unreadable
    engine.dispose()
