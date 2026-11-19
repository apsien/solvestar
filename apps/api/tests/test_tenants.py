from collections.abc import Callable
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, select

from solvestar_api.tenants.config import load_tenant_configs
from solvestar_api.tenants.sync import sync_tenants
from solvestar_db.models import Tenant

REPO_ROOT = Path(__file__).parents[3]


def test_repo_tenant_configs_load() -> None:
    configs = load_tenant_configs(REPO_ROOT / "config" / "tenants")

    assert [(c.id, c.commerce.store) for c in configs] == [
        ("eastwind-home", "home"),
        ("eastwind-outdoor", "outdoor"),
    ]


def test_tenant_id_must_match_directory(tmp_path: Path) -> None:
    (tmp_path / "acme").mkdir()
    (tmp_path / "acme" / "tenant.yaml").write_text(
        "id: other\nname: Acme\nconfig_version: 1\ncommerce: {adapter: eastwind, store: x}\n"
    )

    with pytest.raises(ValueError, match="does not match"):
        load_tenant_configs(tmp_path)


def test_each_tenant_has_its_policy_and_a_mode() -> None:
    for config in load_tenant_configs(REPO_ROOT / "config" / "tenants"):
        assert config.policy.version >= 1
        assert config.policy.rules
        assert config.actions.mode == "live"


def test_a_tenant_without_a_valid_policy_file_does_not_load(tmp_path: Path) -> None:
    (tmp_path / "acme").mkdir()
    tenant = "id: acme\nname: Acme\nconfig_version: 1\ncommerce: {adapter: eastwind, store: x}\n"
    (tmp_path / "acme" / "tenant.yaml").write_text(tenant)
    with pytest.raises(FileNotFoundError):
        load_tenant_configs(tmp_path)

    (tmp_path / "acme" / "policy.yaml").write_text("version: 1\nrules: []\ndefaults: {}\n")
    with pytest.raises(ValueError, match="no default"):
        load_tenant_configs(tmp_path)

    (tmp_path / "acme" / "tenant.yaml").write_text(tenant + "policy: {version: 1}\n")
    with pytest.raises(ValueError, match="the policy goes in"):
        load_tenant_configs(tmp_path)


def test_sync_is_idempotent_and_updates(make_database: Callable[[str], str]) -> None:
    url = make_database("solvestar_tenants_test")
    config = Config(Path(__file__).parents[1] / "alembic.ini")
    config.attributes["database_url"] = url
    command.upgrade(config, "head")
    engine = create_engine(url)
    configs = load_tenant_configs(REPO_ROOT / "config" / "tenants")

    sync_tenants(engine, configs)
    sync_tenants(engine, [configs[0].model_copy(update={"config_version": 2})])

    with engine.connect() as conn:
        rows = conn.execute(select(Tenant.id, Tenant.config_version).order_by(Tenant.id)).all()
    engine.dispose()
    assert [tuple(row) for row in rows] == [("eastwind-home", 2), ("eastwind-outdoor", 1)]
