from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://solvestar:solvestar@localhost:5432/solvestar"
    redis_url: str = "redis://localhost:6379/0"
    routes_file: Path = Path("config/gateway/routes.yaml")
    pricing_file: Path = Path("config/gateway/pricing.yaml")
    # Read from .env here because uvicorn does not export .env into the environment.
    anthropic_api_key: SecretStr | None = None
    voyage_api_key: SecretStr | None = None
