"""Upsert tenant rows from the tenant config files.

uv run python -m solvestar_api.tenants.sync
"""

from sqlalchemy import Engine, create_engine
from sqlalchemy.dialects.postgresql import insert

from solvestar_api.db.models import Tenant
from solvestar_api.settings import Settings
from solvestar_api.tenants.config import TenantConfig, load_tenant_configs


def sync_tenants(engine: Engine, configs: list[TenantConfig]) -> None:
    with engine.begin() as conn:
        for config in configs:
            values = {"id": config.id, "name": config.name, "config_version": config.config_version}
            statement = insert(Tenant).values(values)
            conn.execute(
                statement.on_conflict_do_update(
                    index_elements=[Tenant.id],
                    set_={
                        "name": statement.excluded.name,
                        "config_version": statement.excluded.config_version,
                    },
                )
            )


def main() -> None:
    settings = Settings()
    configs = load_tenant_configs(settings.tenants_dir)
    engine = create_engine(settings.database_url)
    sync_tenants(engine, configs)
    engine.dispose()
    print(f"Synced tenants: {', '.join(c.id for c in configs)}")


if __name__ == "__main__":
    main()
