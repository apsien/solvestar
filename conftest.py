"""Shared pytest fixtures. Database tests create throwaway databases in the local Postgres.

Without Postgres running, database tests are skipped locally (`make up` starts it)
and fail in CI.
"""

import os
from collections.abc import Callable, Iterator

import pytest
from sqlalchemy import create_engine, make_url, text
from sqlalchemy.exc import OperationalError

from solvestar_pii import crypto

ADMIN_URL = os.environ.get(
    "TEST_POSTGRES_URL", "postgresql+psycopg://solvestar:solvestar@localhost:5432/postgres"
)


@pytest.fixture(scope="session", autouse=True)
def pii_key() -> None:
    """Personal data in test databases is encrypted with a key made for the run."""
    crypto.use_key(crypto.generate_key())


@pytest.fixture(scope="session")
def make_database() -> Iterator[Callable[[str], str]]:
    """Return a factory that (re)creates an empty database and returns its URL."""
    admin = create_engine(ADMIN_URL, isolation_level="AUTOCOMMIT")
    try:
        admin.connect().close()
    except OperationalError:
        admin.dispose()
        if os.environ.get("CI"):
            raise
        pytest.skip("Postgres is not running; start it with `make up`")

    created: list[str] = []

    def make(name: str) -> str:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
            conn.execute(text(f'CREATE DATABASE "{name}"'))
        created.append(name)
        return make_url(ADMIN_URL).set(database=name).render_as_string(hide_password=False)

    yield make

    with admin.connect() as conn:
        for name in created:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    admin.dispose()
