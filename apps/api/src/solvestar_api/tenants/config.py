"""Tenant configuration files: config/tenants/<tenant-id>/tenant.yaml (DESIGN.md §13)."""

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict


class CommerceConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    adapter: str
    store: str


class HelpCenterConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    adapter: str
    store: str


class HelpdeskConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    adapter: str
    store: str


class BrandConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    description: str  # what the store sells, for the agent's prompt


class TenantConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    name: str
    config_version: int
    commerce: CommerceConfig
    help_center: HelpCenterConfig | None = None  # source of the knowledge base
    helpdesk: HelpdeskConfig | None = None  # where escalations become tickets
    brand: BrandConfig | None = None


def load_tenant_configs(tenants_dir: Path) -> list[TenantConfig]:
    configs = []
    for path in sorted(tenants_dir.glob("*/tenant.yaml")):
        config = TenantConfig.model_validate(yaml.safe_load(path.read_text()))
        if config.id != path.parent.name:
            raise ValueError(f"{path}: id {config.id!r} does not match its directory name")
        configs.append(config)
    return configs
