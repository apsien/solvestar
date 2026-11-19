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


class ChatConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    # Public, like a publishable API key: it is in the store's web pages. It identifies
    # the tenant to the chat endpoint and grants nothing beyond chatting.
    widget_key: str
    # Sites allowed to embed the widget (the web app sends them as CSP frame-ancestors).
    allowed_origins: list[str] = []


class NotificationsConfig(BaseModel):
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
    chat: ChatConfig | None = None  # the chat widget; no widget without it
    notifications: NotificationsConfig | None = (
        None  # the store's email; no one-time codes without it
    )
    brand: BrandConfig | None = None


def load_tenant_configs(tenants_dir: Path) -> list[TenantConfig]:
    configs = []
    for path in sorted(tenants_dir.glob("*/tenant.yaml")):
        config = TenantConfig.model_validate(yaml.safe_load(path.read_text()))
        if config.id != path.parent.name:
            raise ValueError(f"{path}: id {config.id!r} does not match its directory name")
        configs.append(config)
    widget_keys = [config.chat.widget_key for config in configs if config.chat]
    if len(widget_keys) != len(set(widget_keys)):
        raise ValueError("Two tenants have the same chat widget_key")
    return configs
