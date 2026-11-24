"""Tenant configuration files: config/tenants/<tenant-id>/tenant.yaml (DESIGN.md §13), and
the tenant's policy for the agent's actions beside it, policy.yaml (DESIGN.md §8)."""

import re
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from solvestar_api.agent.tools import HANDOFF_TOOL, INPUTS
from solvestar_policy.rules import Policy, load_policy


class CommerceConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    adapter: str
    store: str


class OrderToolsConfig(BaseModel):
    """The store's MCP server, whose order tools the agent uses instead of SolveStar's own
    (item 4.8; agent/mcp_tools.py)."""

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
    # Every visitor's messages together, so one store's traffic can't crowd out another's.
    messages_per_minute: int = Field(default=300, gt=0)


class EmailConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    # The store's support address: email to it comes to SolveStar (DESIGN.md §4.3).
    address: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

    @field_validator("address")
    @classmethod
    def _lowercase(cls, value: str) -> str:
        return value.lower()


class NotificationsConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    adapter: str
    store: str


class BrandConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    description: str  # what the store sells, for the agent's prompt


class ActionsConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    # live: allowed actions are carried out. dry_run: they are checked against the policy,
    # then handed to the support team to carry out (DESIGN.md §9).
    mode: Literal["live", "dry_run"] = "live"


class ApprovalsConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    # Hours a person has to decide on an action the policy sends for approval; after that
    # the conversation goes to the support team (DESIGN.md §11).
    sla_hours: float = Field(default=24, gt=0)


Day = Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


class SupportConfig(BaseModel):
    """When the support team works, and how soon it answers a conversation handed to it
    (DESIGN.md §11). The first-response deadline counts only these hours."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    timezone: str  # IANA, such as America/Los_Angeles
    hours: dict[Day, str]  # "09:00-17:00"; days left out are closed
    first_response_hours: float = Field(gt=0)

    @field_validator("timezone")
    @classmethod
    def _known_zone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown time zone {value!r}") from exc
        return value

    @field_validator("hours")
    @classmethod
    def _ranges(cls, value: dict[Day, str]) -> dict[Day, str]:
        if not value:
            raise ValueError("at least one day needs support hours")
        for day, span in value.items():
            match = re.fullmatch(r"(\d\d):(\d\d)-(\d\d):(\d\d)", span)
            if not match:
                raise ValueError(f"{day}: expected HH:MM-HH:MM, got {span!r}")
            start, end = (int(match[1]) * 60 + int(match[2]), int(match[3]) * 60 + int(match[4]))
            if not 0 <= start < end <= 24 * 60:
                raise ValueError(f"{day}: {span!r} must start before it ends, within the day")
        return value


class ConversationsConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    # A conversation the AI answered is resolved after this long without a message, and
    # can be reopened by the customer for reopen_days after it's resolved; then it's closed.
    idle_hours: float = Field(default=24, gt=0)
    reopen_days: float = Field(default=7, gt=0)


class AgentConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    # The tools the store's agent may use (agent/tools.py); all of them when left out. The
    # model is offered only these, and a call to any other is refused in code.
    tools: frozenset[str] | None = None

    @field_validator("tools")
    @classmethod
    def _known_tools(cls, tools: frozenset[str] | None) -> frozenset[str] | None:
        if tools is None:
            return None
        unknown = sorted(tools - INPUTS.keys())
        if unknown:
            raise ValueError(f"unknown tools: {unknown}")
        if HANDOFF_TOOL not in tools:
            raise ValueError(f"{HANDOFF_TOOL} is required: a customer can always ask for a person")
        return tools

    def allows(self, tool: str) -> bool:
        return self.tools is None or tool in self.tools


class TenantConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    name: str
    config_version: int
    commerce: CommerceConfig
    order_tools: OrderToolsConfig | None = None  # without it, SolveStar's own order tools
    help_center: HelpCenterConfig | None = None  # source of the knowledge base
    helpdesk: HelpdeskConfig | None = None  # where escalations become tickets
    chat: ChatConfig | None = None  # the chat widget; no widget without it
    email: EmailConfig | None = None  # the support address; no email channel without it
    notifications: NotificationsConfig | None = (
        None  # the store's email; no one-time codes without it
    )
    brand: BrandConfig | None = None
    actions: ActionsConfig = ActionsConfig()
    approvals: ApprovalsConfig = ApprovalsConfig()
    support: SupportConfig | None = None  # without it, no first-response deadline
    conversations: ConversationsConfig = ConversationsConfig()
    agent: AgentConfig = AgentConfig()
    policy: Policy  # from policy.yaml, not tenant.yaml


def load_tenant_configs(tenants_dir: Path) -> list[TenantConfig]:
    configs = []
    for path in sorted(tenants_dir.glob("*/tenant.yaml")):
        data = yaml.safe_load(path.read_text())
        if data.get("id") != path.parent.name:
            raise ValueError(f"{path}: id {data.get('id')!r} does not match its directory name")
        if "policy" in data:
            raise ValueError(f"{path}: the policy goes in policy.yaml")
        policy = load_policy(path.parent / "policy.yaml")
        config = TenantConfig.model_validate({**data, "policy": policy})
        configs.append(config)
    widget_keys = [config.chat.widget_key for config in configs if config.chat]
    if len(widget_keys) != len(set(widget_keys)):
        raise ValueError("Two tenants have the same chat widget_key")
    addresses = [config.email.address for config in configs if config.email]
    if len(addresses) != len(set(addresses)):
        raise ValueError("Two tenants have the same email address")
    return configs
