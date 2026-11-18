from decimal import Decimal
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://solvestar:solvestar@localhost:5432/solvestar"
    tenants_dir: Path = Path("config/tenants")
    prompts_dir: Path = Path("config/prompts")
    gateway_url: str = "http://localhost:8001"
    eastwind_api_url: str = "http://localhost:8002"
    # Reranker relevance below which a knowledge-base result is not used. With rerank-3,
    # the retrieval evaluation's unanswerable questions scored at most 0.37 and answerable
    # ones at least 0.61; re-check with `make eval-retrieval` as the test set grows.
    kb_min_relevance: float = 0.45
    # Agent limits (DESIGN.md §5.2): going over either hands the conversation to a person.
    agent_max_tool_calls_per_turn: int = 8
    agent_conversation_budget_usd: Decimal = Decimal("0.50")
