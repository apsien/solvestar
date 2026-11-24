from pydantic import BaseModel
from pydantic_settings import BaseSettings, SettingsConfigDict


class Webhook(BaseModel):
    url: str
    secret: str


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="EASTWIND_", env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://solvestar:solvestar@localhost:5432/eastwind_commerce"
    # The store's outgoing email (Mailpit locally). Empty host: keep sent email in memory.
    smtp_host: str = "localhost"
    smtp_port: int = 1025
    # The helpdesk's webhooks: store -> where to send a ticket's changes and the secret to
    # sign them with, as JSON in EASTWIND_WEBHOOKS. A store not listed sends none.
    webhooks: dict[str, Webhook] = {}
    # The MCP server's bearer tokens: store -> token, as JSON in EASTWIND_MCP_TOKENS. None
    # set: no MCP server.
    mcp_tokens: dict[str, str] = {}

    # Fault injection, for testing how SolveStar handles an unreliable customer system.
    fault_latency_ms: int = 0
    fault_error_rate: float = 0.0
