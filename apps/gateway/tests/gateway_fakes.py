"""Test helpers for the gateway: a scriptable fake platform and a small route config.

The fake platform plays back scripted results per model, so retries, timeouts, fallbacks,
and stream failures can be tested without calling a real model.
"""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from solvestar_gateway.config import GatewayConfig, ModelPrice, Pricing, Route, Target
from solvestar_gateway.executor import CallRecord, Executor
from solvestar_gateway.platforms.base import Completion, OpenStream, PlatformError

HANG = "hang"  # script item: never respond (exercises timeouts)


def message(
    text: str = "Hello",
    stop_reason: str = "end_turn",
    input_tokens: int = 100,
    output_tokens: int = 20,
) -> dict[str, Any]:
    return {
        "type": "message",
        "role": "assistant",
        "content": [{"type": "text", "text": text}],
        "stop_reason": stop_reason,
        "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
    }


def stream_events(
    text: str = "Hello",
    stop_reason: str = "end_turn",
    input_tokens: int = 100,
    output_tokens: int = 20,
) -> list[Any]:
    return [
        {"type": "message_start", "message": {"usage": {"input_tokens": input_tokens}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
        {"type": "content_block_stop", "index": 0},
        {
            "type": "message_delta",
            "delta": {"stop_reason": stop_reason},
            "usage": {"output_tokens": output_tokens},
        },
        {"type": "message_stop"},
    ]


def overloaded() -> PlatformError:
    return PlatformError("Overloaded", kind="overloaded", status=529)


@dataclass
class FakePlatform:
    """Pops the next scripted item for the model on each call.

    create: a message dict is returned, a PlatformError raised, HANG never answers.
    stream: a list of events is streamed (a PlatformError or HANG inside the list fails or
    stalls at that point); a PlatformError or HANG instead of a list fails or stalls on open.
    """

    script: dict[str, list[Any]] = field(default_factory=dict)
    name: str = "anthropic"
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    closed_streams: int = 0

    def _next(self, model: str, params: dict[str, Any]) -> Any:
        self.calls.append((model, params))
        return self.script[model].pop(0)

    async def create(self, model: str, params: dict[str, Any]) -> Completion:
        item = self._next(model, params)
        if isinstance(item, PlatformError):
            raise item
        if item == HANG:
            await asyncio.sleep(3600)
        return Completion(message=item, request_id=f"req_{model}")

    async def stream(self, model: str, params: dict[str, Any]) -> OpenStream:
        item = self._next(model, params)
        if isinstance(item, PlatformError):
            raise item
        if item == HANG:
            await asyncio.sleep(3600)

        async def events() -> AsyncIterator[dict[str, Any]]:
            for event in item:
                if isinstance(event, PlatformError):
                    raise event
                if event == HANG:
                    await asyncio.sleep(3600)
                yield event

        async def close() -> None:
            self.closed_streams += 1

        return OpenStream(events=events(), close=close, request_id=f"req_{model}")


def make_config(**route_overrides: Any) -> GatewayConfig:
    route = {
        "primary": Target(platform="anthropic", model="model-a", effort="low"),
        "fallbacks": [Target(platform="anthropic", model="model-b")],
        "timeout_s": 1.0,
        "ttft_timeout_s": 0.2,
        "max_tokens": 256,
        "max_attempts": 2,
    } | route_overrides
    price = ModelPrice(input=Decimal(1), output=Decimal(2), cache_read=Decimal("0.1"))
    return GatewayConfig(
        routes={"test": Route(**route)},
        pricing=Pricing(
            cache_write_multipliers={"5m": Decimal("1.25"), "1h": Decimal(2)},
            models={"model-a": price, "model-b": price},
        ),
    )


@dataclass
class Harness:
    platform: FakePlatform
    executor: Executor
    metered: list[CallRecord]
    sleeps: list[float]


def make_harness(script: dict[str, list[Any]], **route_overrides: Any) -> Harness:
    platform = FakePlatform(script=script)
    metered: list[CallRecord] = []
    sleeps: list[float] = []

    async def meter(record: CallRecord) -> None:
        metered.append(record)

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    executor = Executor(make_config(**route_overrides), {"anthropic": platform}, meter, sleep=sleep)
    return Harness(platform, executor, metered, sleeps)
