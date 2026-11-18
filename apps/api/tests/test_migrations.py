from collections.abc import Callable
from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import DBAPIError

from solvestar_db.models import Base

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
