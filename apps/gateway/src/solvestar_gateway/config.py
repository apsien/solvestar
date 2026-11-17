"""Route and pricing configuration (config/gateway/), validated when the gateway starts."""

from decimal import Decimal
from pathlib import Path
from typing import Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

Effort = Literal["low", "medium", "high", "xhigh", "max"]


class _Config(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Target(_Config):
    platform: Literal["anthropic"]  # "bedrock" arrives in item 4.4
    model: str
    effort: Effort | None = None


class Route(_Config):
    primary: Target
    fallbacks: list[Target] = []
    timeout_s: float = Field(gt=0)
    ttft_timeout_s: float | None = Field(default=None, gt=0)
    max_tokens: int = Field(gt=0)
    max_attempts: int = Field(default=2, ge=1)

    @property
    def targets(self) -> list[Target]:
        return [self.primary, *self.fallbacks]


class LongContextPrice(_Config):
    threshold_tokens: int = Field(gt=0)
    input: Decimal
    output: Decimal
    cache_read: Decimal


class ModelPrice(_Config):
    input: Decimal
    output: Decimal
    cache_read: Decimal
    long_context: LongContextPrice | None = None


class Pricing(_Config):
    cache_write_multipliers: dict[Literal["5m", "1h"], Decimal]
    models: dict[str, ModelPrice]


class GatewayConfig(_Config):
    routes: dict[str, Route]
    pricing: Pricing

    @model_validator(mode="after")
    def _every_model_is_priced(self) -> Self:
        unpriced = {
            target.model
            for route in self.routes.values()
            for target in route.targets
            if target.model not in self.pricing.models
        }
        if unpriced:
            raise ValueError(f"Models without prices: {sorted(unpriced)}")
        return self


def load_config(routes_file: Path, pricing_file: Path) -> GatewayConfig:
    routes = yaml.safe_load(routes_file.read_text())["routes"]
    pricing = yaml.safe_load(pricing_file.read_text())
    return GatewayConfig.model_validate({"routes": routes, "pricing": pricing})
