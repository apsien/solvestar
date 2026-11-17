from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine

from solvestar_api.db.models import Base
from solvestar_api.settings import Settings

if context.config.config_file_name is not None:
    fileConfig(context.config.config_file_name)

# Tests pass a URL via config attributes; otherwise use the application settings.
url = context.config.attributes.get("database_url") or Settings().database_url


def run_migrations() -> None:
    engine = create_engine(url)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=Base.metadata)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


run_migrations()
