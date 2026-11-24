from decimal import Decimal
from pathlib import Path

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://solvestar:solvestar@localhost:5432/solvestar"
    tenants_dir: Path = Path("config/tenants")
    prompts_dir: Path = Path("config/prompts")
    # Prompt name -> file used instead of its current version, for one run (evals).
    prompt_overrides: dict[str, Path] = {}
    gateway_url: str = "http://localhost:8001"
    gateway_api_key: SecretStr | None = None  # GATEWAY_API_KEY, the gateway's service key
    eastwind_api_url: str = "http://localhost:8002"
    # Each Eastwind store's bearer token for its MCP server (item 4.8), as JSON in
    # EASTWIND_MCP_TOKENS: {"home": "..."}. Needed for the stores with order_tools.
    eastwind_mcp_tokens: dict[str, SecretStr] = {}
    # The reviewed copies of the MCP servers' tools (make mcp-pin).
    mcp_pins_dir: Path = Path("config/mcp")
    redis_url: str = "redis://localhost:6379/0"
    # Reranker relevance below which a knowledge-base result is not used. With rerank-3,
    # the retrieval evaluation's unanswerable questions scored at most 0.37 and answerable
    # ones at least 0.61; re-check with `make eval-retrieval` as the test set grows.
    kb_min_relevance: float = 0.45
    # Agent limits (DESIGN.md §5.2): going over either hands the conversation to a person.
    agent_max_tool_calls_per_turn: int = 8
    agent_conversation_budget_usd: Decimal = Decimal("0.50")
    # Chat endpoint (DESIGN.md §3). The widget's pages are served from these origins.
    chat_allowed_origins: list[str] = ["http://localhost:3000"]
    chat_sessions_per_ip_per_hour: int = 20
    chat_messages_per_ip_per_minute: int = 10
    chat_messages_per_conversation_per_hour: int = 60
    # Turns one api task runs at once; past it, a new message is refused at once (503, try
    # again shortly) rather than waiting on a busy task (4.7). Tasks are added on CPU.
    chat_max_turns_per_task: int = 20
    # Temporal (DESIGN.md §11), where the worker runs approvals. Without it, actions that
    # need approval are handed to the support team instead.
    temporal_address: str = "localhost:7233"
    temporal_namespace: str = "default"
    temporal_task_queue: str = "solvestar"
    # Console sign-in (DESIGN.md §14.1): the identity provider that issues the support team's
    # tokens (Keycloak's solvestar realm, infra/keycloak) and the audience they're issued for.
    console_issuer: str = "http://localhost:8081/realms/solvestar"
    console_audience: str = "solvestar-api"
    # Helpdesk webhooks (DESIGN.md §11): tenant id -> the secret its helpdesk signs them
    # with, as JSON in HELPDESK_WEBHOOK_SECRETS. A tenant not listed gets none (its tickets
    # are still read every 15 minutes).
    helpdesk_webhook_secrets: dict[str, SecretStr] = {}
    # The key personal data is encrypted with in the database (DESIGN.md §15): messages'
    # emails and phone numbers, the model's transcript, and action arguments.
    pii_encryption_key: SecretStr | None = None
    # Inbound email (DESIGN.md §4.3): the secret its calls are signed with
    # (EMAIL_WEBHOOK_SECRET). Without it, no email is accepted.
    email_webhook_secret: SecretStr | None = None
    # Where the stores' replies by email are sent (item 3.2): Mailpit locally; SES in AWS.
    smtp_host: str = "localhost"
    smtp_port: int = 1025

    @field_validator("gateway_api_key", "pii_encryption_key", "email_webhook_secret", mode="before")
    @classmethod
    def _empty_is_missing(cls, value: object) -> object:
        return None if value == "" else value
