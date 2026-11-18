"""Route and pricing configuration (config/gateway/), validated when the gateway starts."""

from decimal import Decimal
from pathlib import Path
from typing import Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

Effort = Literal["low", "medium", "high", "xhigh", "max"]
PlatformName = Literal["anthropic", "voyage"]  # "bedrock" arrives in item 4.4
RouteKind = Literal["generate", "embed", "rerank"]

# What each platform serves: Claude via the Messages API, or Voyage embeddings and reranking.
PLATFORM_KINDS: dict[PlatformName, frozenset[RouteKind]] = {
    "anthropic": frozenset({"generate"}),
    "voyage": frozenset({"embed", "rerank"}),
}


class _Config(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Target(_Config):
    platform: PlatformName
    model: str
    effort: Effort | None = None


class Route(_Config):
    kind: RouteKind = "generate"
    primary: Target
    fallbacks: list[Target] = []
    timeout_s: float = Field(gt=0)
    ttft_timeout_s: float | None = Field(default=None, gt=0)
    max_tokens: int | None = Field(default=None, gt=0)  # generate routes
    dimensions: int | None = Field(default=None, gt=0)  # embed routes
    max_attempts: int = Field(default=2, ge=1)

    @property
    def targets(self) -> list[Target]:
        return [self.primary, *self.fallbacks]

    @model_validator(mode="after")
    def _fits_kind(self) -> Self:
        wrong = [t.platform for t in self.targets if self.kind not in PLATFORM_KINDS[t.platform]]
        if wrong:
            raise ValueError(f"Platforms {wrong} do not serve {self.kind} routes")
        if self.kind == "generate" and self.max_tokens is None:
            raise ValueError("generate routes need max_tokens")
        if self.kind == "embed":
            if self.dimensions is None:
                raise ValueError("embed routes need dimensions")
            # Vectors from another model would not match the ones already stored.
            if self.fallbacks:
                raise ValueError("embed routes cannot have fallbacks")
        return self


class LongContextPrice(_Config):
    threshold_tokens: int = Field(gt=0)
    input: Decimal
    output: Decimal
    cache_read: Decimal


class ModelPrice(_Config):
    input: Decimal
    output: Decimal = Decimal(0)
    cache_read: Decimal = Decimal(0)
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
