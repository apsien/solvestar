from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="EASTWIND_", env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://solvestar:solvestar@localhost:5432/eastwind_commerce"
    # The store's outgoing email (Mailpit locally). Empty host: keep sent email in memory.
    smtp_host: str = "localhost"
    smtp_port: int = 1025

    # Fault injection, for testing how SolveStar handles an unreliable customer system.
    fault_latency_ms: int = 0
    fault_error_rate: float = 0.0
