"""LLM gateway service: every model call from SolveStar goes through here (DESIGN.md §6).

POST /v1/generate         one response
POST /v1/generate/stream  Server-Sent Events: the model's events, then gateway.done or
                          gateway.error
"""

import json
import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import anthropic
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, field_validator
from sqlalchemy.ext.asyncio import create_async_engine

from solvestar_gateway.config import load_config
from solvestar_gateway.executor import (
    CallContext,
    CallRecord,
    Executor,
    GatewayError,
    StreamDone,
    StreamEvent,
    StreamFailed,
    StreamItem,
)
from solvestar_gateway.metering import MeteringWriter
from solvestar_gateway.platforms.anthropic import AnthropicPlatform
from solvestar_gateway.settings import Settings

ERROR_STATUS = {
    "unknown_route": 404,
    "invalid_request": 400,
    "unavailable": 503,
    "interrupted": 502,
}


class GenerateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    route: str
    tenant_id: str
    conversation_id: uuid.UUID | None = None
    trace_id: str | None = None
    request: dict[str, Any]  # Messages API parameters, without model or stream

    @field_validator("request")
    @classmethod
    def _route_sets_model(cls, value: dict[str, Any]) -> dict[str, Any]:
        reserved = sorted({"model", "stream"} & value.keys())
        if reserved:
            raise ValueError(f"{reserved} are set by the gateway, not the caller")
        if not value.get("messages"):
            raise ValueError("messages is required")
        return value

    def context(self) -> CallContext:
        return CallContext(
            tenant_id=self.tenant_id, conversation_id=self.conversation_id, trace_id=self.trace_id
        )


def create_app(settings: Settings | None = None, executor: Executor | None = None) -> FastAPI:
    """Pass `executor` to use a ready-made one (tests); otherwise it is built at startup."""
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if executor is not None:
            app.state.executor = executor
            yield
            return
        config = load_config(settings.routes_file, settings.pricing_file)
        engine = create_async_engine(settings.database_url, pool_pre_ping=True)
        api_key = settings.anthropic_api_key
        client = anthropic.AsyncAnthropic(
            api_key=api_key.get_secret_value() if api_key else None, max_retries=0
        )
        platforms = {"anthropic": AnthropicPlatform(client)}
        app.state.executor = Executor(config, platforms, MeteringWriter(engine))
        try:
            yield
        finally:
            await client.close()
            await engine.dispose()

    app = FastAPI(title="SolveStar LLM Gateway", lifespan=lifespan)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/v1/generate", response_model=None)
    async def generate(body: GenerateRequest, request: Request) -> dict[str, Any] | JSONResponse:
        try:
            result = await request.app.state.executor.generate(
                body.route, body.request, body.context()
            )
        except GatewayError as exc:
            return _error_response(exc)
        return {"message": result.message, **_summary(result.record)}

    @app.post("/v1/generate/stream", response_model=None)
    async def generate_stream(
        body: GenerateRequest, request: Request
    ) -> StreamingResponse | JSONResponse:
        items: AsyncGenerator[StreamItem] = request.app.state.executor.stream(
            body.route, body.request, body.context()
        )
        # Read until the first event so failures before any output get a proper status code.
        first = await anext(items)
        if isinstance(first, StreamFailed) and first.error.kind != "interrupted":
            await items.aclose()
            return _error_response(first.error)
        return StreamingResponse(_sse(first, items), media_type="text/event-stream")

    return app


async def _sse(first: StreamItem, rest: AsyncIterator[StreamItem]) -> AsyncIterator[str]:
    yield _sse_item(first)
    async for item in rest:
        yield _sse_item(item)


def _sse_item(item: StreamItem) -> str:
    if isinstance(item, StreamEvent):
        return _sse_event(str(item.data.get("type", "message")), item.data)
    if isinstance(item, StreamDone):
        return _sse_event("gateway.done", _summary(item.record))
    error: dict[str, Any] = {"type": item.error.kind, "message": str(item.error)}
    if item.record:
        error.update(_summary(item.record))
    return _sse_event("gateway.error", error)


def _sse_event(name: str, data: dict[str, Any]) -> str:
    return f"event: {name}\ndata: {json.dumps(data)}\n\n"


def _summary(record: CallRecord) -> dict[str, Any]:
    usage = record.usage
    return {
        "call_id": str(record.call_id),
        "outcome": record.outcome,
        "route": record.route,
        "platform": record.platform,
        "model": record.model,
        "attempts": record.attempts,
        "fallback_used": record.fallback_used,
        "usage": {
            "input_tokens": usage.input_tokens,
            "output_tokens": usage.output_tokens,
            "cache_creation_input_tokens": usage.cache_creation_input_tokens,
            "cache_read_input_tokens": usage.cache_read_tokens,
        },
        "cost_usd": str(record.cost_usd),
        "latency_ms": record.latency_ms,
        "ttft_ms": record.ttft_ms,
    }


def _error_response(error: GatewayError) -> JSONResponse:
    return JSONResponse(
        {"error": {"type": error.kind, "message": str(error)}},
        status_code=ERROR_STATUS[error.kind],
    )


app = create_app()
