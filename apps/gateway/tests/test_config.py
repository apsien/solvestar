from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from solvestar_gateway.config import load_config

CONFIG_DIR = Path(__file__).parents[3] / "config" / "gateway"


def test_repository_config_loads() -> None:
    config = load_config(CONFIG_DIR / "routes.yaml", CONFIG_DIR / "pricing.yaml")

    assert {"triage", "resolution", "handoff_summary", "judge", "contextualize"} <= set(
        config.routes
    )
    assert config.routes["resolution"].primary.model == "claude-sonnet-5-5"


def _write_routes(tmp_path: Path, route: dict[str, object]) -> Path:
    path = tmp_path / "routes.yaml"
    path.write_text(yaml.safe_dump({"routes": {"r": route}}))
    return path


ROUTE = {
    "primary": {"platform": "anthropic", "model": "claude-haiku-5-5"},
    "timeout_s": 5,
    "max_tokens": 100,
}


def test_unpriced_model_is_rejected(tmp_path: Path) -> None:
    routes = _write_routes(tmp_path, {**ROUTE, "primary": {"platform": "anthropic", "model": "x"}})

    with pytest.raises(ValidationError, match="Models without prices"):
        load_config(routes, CONFIG_DIR / "pricing.yaml")


@pytest.mark.parametrize(
    "change",
    [
        {"primary": {"platform": "openai", "model": "claude-haiku-5-5"}},
        {"timeout_s": 0},
        {"unexpected": True},
        {"primary": {"platform": "anthropic", "model": "claude-haiku-5-5", "effort": "huge"}},
    ],
)
def test_invalid_route_is_rejected(tmp_path: Path, change: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        load_config(_write_routes(tmp_path, {**ROUTE, **change}), CONFIG_DIR / "pricing.yaml")
