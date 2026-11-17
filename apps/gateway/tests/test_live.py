"""Smoke test against the real Anthropic API, using the repository's routes and prices.

Costs well under a cent per run, so it only runs on request: `make smoke-llm`
(sets RUN_LIVE_TESTS=1; needs ANTHROPIC_API_KEY in .env). Metering goes to memory, not
the database.
"""

import os
from pathlib import Path

import anthropic
import pytest

from solvestar_gateway.config import load_config
from solvestar_gateway.executor import CallContext, CallRecord, Executor, StreamDone, StreamEvent
from solvestar_gateway.platforms.anthropic import AnthropicPlatform
from solvestar_gateway.settings import Settings

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(
        os.environ.get("RUN_LIVE_TESTS") != "1", reason="live API test; run `make smoke-llm`"
    ),
]

CONFIG_DIR = Path(__file__).parents[3] / "config" / "gateway"
CONTEXT = CallContext(tenant_id="eastwind-outdoor")


@pytest.fixture
async def executor() -> Executor:
    settings = Settings()
    assert settings.anthropic_api_key, "ANTHROPIC_API_KEY is not set in .env"
    client = anthropic.AsyncAnthropic(
        api_key=settings.anthropic_api_key.get_secret_value(), max_retries=0
    )
    metered: list[CallRecord] = []

    async def meter(record: CallRecord) -> None:
        metered.append(record)

    config = load_config(CONFIG_DIR / "routes.yaml", CONFIG_DIR / "pricing.yaml")
    return Executor(config, {"anthropic": AnthropicPlatform(client)}, meter)


async def test_triage_route(executor: Executor) -> None:
    request = {
        "max_tokens": 64,
        "messages": [{"role": "user", "content": "Reply with the single word: ready"}],
    }

    result = await executor.generate("triage", request, CONTEXT)

    print(f"\ntriage: {result.record.model}, {result.record.usage}, ${result.record.cost_usd}")
    assert result.record.outcome == "ok"
    assert result.record.usage.input_tokens > 0
    assert result.record.cost_usd > 0


async def test_resolution_route_streams(executor: Executor) -> None:
    request = {
        "max_tokens": 128,
        "messages": [{"role": "user", "content": "Say hello in five words or fewer."}],
    }

    items = [item async for item in executor.stream("resolution", request, CONTEXT)]

    text = "".join(
        item.data["delta"].get("text", "")
        for item in items
        if isinstance(item, StreamEvent) and item.data["type"] == "content_block_delta"
    )
    done = items[-1]
    assert isinstance(done, StreamDone)
    print(f"\nresolution: {text!r}, {done.record.model}, ttft {done.record.ttft_ms} ms")
    assert done.record.outcome == "ok"
    assert text
    assert done.record.ttft_ms is not None
