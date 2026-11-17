from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://solvestar:solvestar@localhost:5432/solvestar"
    tenants_dir: Path = Path("config/tenants")
