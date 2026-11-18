"""Runs a call on a route: each target in turn, with timeouts, retries, and circuit breaking.

Generate requests are passed to the platform unchanged apart from the route's model, effort,
and default max_tokens. In particular, message history is never edited: models check that
earlier turns are unchanged when thinking blocks are replayed.
"""

import asyncio
import time
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal

from solvestar_gateway.config import GatewayConfig, Route, RouteKind, Target
from solvestar_gateway.platforms.base import (
    Completion,
    Embeddings,
    InputType,
    OpenStream,
    Platform,
    PlatformError,
    Ranking,
    RetrievalPlatform,
)
from solvestar_gateway.pricing import Usage, cost_usd
from solvestar_gateway.resilience import CircuitBreakers, RetryPolicy

Outcome = Literal["ok", "refused", "max_tokens", "unavailable", "error"]
GatewayErrorKind = Literal["unknown_route", "invalid_request", "unavailable", "interrupted"]


@dataclass(frozen=True)
class CallContext:
    tenant_id: str
    conversation_id: uuid.UUID | None = None
    trace_id: str | None = None


@dataclass(frozen=True)
class CallRecord:
    """One gateway call, as written to the metering table."""

    call_id: uuid.UUID
    context: CallContext
    route: str
    platform: str
    model: str
    outcome: Outcome
    attempts: int
    fallback_used: bool
    fallback_path: list[dict[str, Any]]  # failed attempts, in order
    usage: Usage
    cost_usd: Decimal
    latency_ms: int
    ttft_ms: int | None
    provider_request_id: str | None


Meter = Callable[[CallRecord], Awaitable[None]]


class GatewayError(Exception):
    """unknown_route and invalid_request are the caller's to fix; unavailable means every
    target failed; interrupted means a stream failed after output had been sent."""

    def __init__(self, message: str, kind: GatewayErrorKind):
        super().__init__(message)
        self.kind = kind


@dataclass(frozen=True)
class Generated:
    message: dict[str, Any]
    record: CallRecord


@dataclass(frozen=True)
class Embedded:
    vectors: list[list[float]]
    record: CallRecord


@dataclass(frozen=True)
class Reranked:
    results: list[tuple[int, float]]  # (document index, relevance score), best first
    record: CallRecord


@dataclass(frozen=True)
class StreamEvent:
    data: dict[str, Any]


@dataclass(frozen=True)
class StreamDone:
    record: CallRecord


@dataclass(frozen=True)
class StreamFailed:
    error: GatewayError
    record: CallRecord | None


StreamItem = StreamEvent | StreamDone | StreamFailed


@dataclass
class _Call:
    """Progress of one call across attempts."""

    route_name: str
    route: Route
    context: CallContext
    started: float
    call_id: uuid.UUID = field(default_factory=uuid.uuid4)
    attempts: int = 0
    fallback_path: list[dict[str, Any]] = field(default_factory=list)
    target: Target | None = None
    fallback_used: bool = False

    def failed(self, target: Target, error: str, status: int | None = None) -> None:
        self.target = target
        entry: dict[str, Any] = {"platform": target.platform, "model": target.model, "error": error}
        if status is not None:
            entry["status"] = status
        self.fallback_path.append(entry)


@dataclass
class _StartedStream:
    stream: OpenStream
    prefix: list[dict[str, Any]]  # events read before the first content delta
    ttft_ms: int | None


class Executor:
    def __init__(
        self,
        config: GatewayConfig,
        platforms: Mapping[str, Platform],
        meter: Meter,
        *,
        retrieval_platforms: Mapping[str, RetrievalPlatform] | None = None,
        breakers: CircuitBreakers | None = None,
        retry: RetryPolicy | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._config = config
        self._platforms = platforms
        self._retrieval_platforms = retrieval_platforms or {}
        self._meter = meter
        self._breakers = breakers or CircuitBreakers()
        self._retry = retry or RetryPolicy()
        self._sleep = sleep
        self._clock = clock

    def route(self, route_name: str, kind: RouteKind) -> Route:
        """The named route, which must serve `kind` calls; raises GatewayError otherwise."""
        route = self._config.routes.get(route_name)
        if route is None or route.kind != kind:
            raise GatewayError(f"Unknown {kind} route {route_name!r}", "unknown_route")
        return route

    async def generate(
        self, route_name: str, request: dict[str, Any], context: CallContext
    ) -> Generated:
        call = self._start(route_name, "generate", context)

        async def attempt(target: Target) -> Completion:
            platform = self._platforms[target.platform]
            return await platform.create(target.model, self._params(call.route, target, request))

        completion = await self._run_metered(call, attempt)

        message = completion.message
        record = self._record(
            call,
            outcome=_outcome(message.get("stop_reason")),
            usage=Usage.from_api(message.get("usage") or {}),
            ttft_ms=None,
            request_id=completion.request_id,
        )
        await self._meter(record)
        return Generated(message=message, record=record)

    async def stream(
        self, route_name: str, request: dict[str, Any], context: CallContext
    ) -> AsyncGenerator[StreamItem]:
        """Model events as they arrive, then StreamDone, or StreamFailed on failure.

        Attempts are retried or fall back only until the first content delta; after that,
        output has reached the caller and a failure ends the stream (StreamFailed with
        `interrupted`) rather than splicing in a second answer.
        """
        try:
            call = self._start(route_name, "generate", context)
        except GatewayError as exc:
            yield StreamFailed(error=exc, record=None)
            return

        async def attempt(target: Target) -> _StartedStream:
            platform = self._platforms[target.platform]
            opened = await platform.stream(target.model, self._params(call.route, target, request))
            prefix: list[dict[str, Any]] = []
            try:
                while True:
                    try:
                        event = await anext(opened.events)
                    except StopAsyncIteration:
                        return _StartedStream(opened, prefix, ttft_ms=None)
                    prefix.append(event)
                    if event.get("type") == "content_block_delta":
                        return _StartedStream(opened, prefix, ttft_ms=self._elapsed_ms(call))
            except BaseException:
                await opened.close()
                raise

        route = call.route
        try:
            started = await self._run(call, attempt, route.ttft_timeout_s or route.timeout_s)
        except GatewayError as exc:
            record = self._failure_record(call, exc)
            await self._meter(record)
            yield StreamFailed(error=exc, record=record)
            return

        usage = _StreamUsage()
        failure: GatewayError | None = None
        deadline = self._clock() + route.timeout_s
        try:
            for event in started.prefix:
                usage.add(event)
                yield StreamEvent(event)
            while True:
                try:
                    async with asyncio.timeout(max(deadline - self._clock(), 0)):
                        event = await anext(started.stream.events)
                except StopAsyncIteration:
                    break
                usage.add(event)
                yield StreamEvent(event)
        except PlatformError as exc:
            failure = GatewayError(f"Stream failed after output began: {exc}", "interrupted")
        except TimeoutError:
            failure = GatewayError("Stream exceeded the route timeout", "interrupted")
        finally:
            await started.stream.close()
            # Also reached when the caller disconnects: tokens used so far are still billed.
            finished = failure is None and usage.stop_reason is not None
            record = self._record(
                call,
                outcome=_outcome(usage.stop_reason) if finished else "error",
                usage=usage.usage(),
                ttft_ms=started.ttft_ms,
                request_id=started.stream.request_id,
            )
            await self._meter(record)

        if failure:
            yield StreamFailed(error=failure, record=record)
        else:
            yield StreamDone(record=record)

    async def embed(
        self, route_name: str, texts: list[str], input_type: InputType, context: CallContext
    ) -> Embedded:
        call = self._start(route_name, "embed", context)
        dimensions = call.route.dimensions
        assert dimensions is not None  # validated in config

        async def attempt(target: Target) -> Embeddings:
            platform = self._retrieval_platforms[target.platform]
            return await platform.embed(
                target.model, texts, input_type=input_type, dimensions=dimensions
            )

        result = await self._run_metered(call, attempt)
        record = self._record(
            call,
            outcome="ok",
            usage=Usage(input_tokens=result.total_tokens),
            ttft_ms=None,
            request_id=result.request_id,
        )
        await self._meter(record)
        return Embedded(vectors=result.vectors, record=record)

    async def rerank(
        self,
        route_name: str,
        query: str,
        documents: list[str],
        top_k: int | None,
        context: CallContext,
    ) -> Reranked:
        call = self._start(route_name, "rerank", context)

        async def attempt(target: Target) -> Ranking:
            platform = self._retrieval_platforms[target.platform]
            return await platform.rerank(target.model, query, documents, top_k=top_k)

        result = await self._run_metered(call, attempt)
        record = self._record(
            call,
            outcome="ok",
            usage=Usage(input_tokens=result.total_tokens),
            ttft_ms=None,
            request_id=result.request_id,
        )
        await self._meter(record)
        return Reranked(results=result.results, record=record)

    def _start(self, route_name: str, kind: RouteKind, context: CallContext) -> _Call:
        route = self.route(route_name, kind)
        return _Call(route_name=route_name, route=route, context=context, started=self._clock())

    async def _run_metered[T](self, call: _Call, attempt: Callable[[Target], Awaitable[T]]) -> T:
        """`_run`, metering the call if every target fails."""
        try:
            return await self._run(call, attempt, call.route.timeout_s)
        except GatewayError as exc:
            await self._meter(self._failure_record(call, exc))
            raise

    async def _run[T](
        self, call: _Call, attempt: Callable[[Target], Awaitable[T]], timeout_s: float
    ) -> T:
        """Try each target in order; return the first success or raise GatewayError."""
        last_error: PlatformError | None = None
        for index, target in enumerate(call.route.targets):
            breaker = self._breakers.get(target.platform, target.model)
            for try_number in range(1, call.route.max_attempts + 1):
                if not breaker.allow():
                    call.failed(target, "circuit_open")
                    break
                call.attempts += 1
                try:
                    async with asyncio.timeout(timeout_s):
                        result = await attempt(target)
                except TimeoutError:
                    error = PlatformError(f"No response within {timeout_s}s", kind="timeout")
                except PlatformError as exc:
                    error = exc
                else:
                    breaker.record_success()
                    call.target = target
                    call.fallback_used = index > 0
                    return result

                call.failed(target, error.kind, error.status)
                last_error = error
                if not error.retryable:
                    # The platform answered, so it is up; this request or target cannot work.
                    breaker.record_success()
                    if error.kind == "invalid_request":
                        raise GatewayError(str(error), "invalid_request")
                    break  # e.g. bad key or unknown model: try the next target
                breaker.record_failure()
                if try_number == call.route.max_attempts:
                    break
                delay = self._retry.delay(try_number, error.retry_after_s)
                if delay is None:
                    break
                await self._sleep(delay)

        detail = f": {last_error}" if last_error else " (all circuits open)"
        raise GatewayError(
            f"All targets failed for route {call.route_name!r}{detail}", "unavailable"
        )

    def _params(self, route: Route, target: Target, request: dict[str, Any]) -> dict[str, Any]:
        params = {"max_tokens": route.max_tokens, **request}
        if target.effort:
            params["output_config"] = {**params.get("output_config", {}), "effort": target.effort}
        return params

    def _record(
        self,
        call: _Call,
        *,
        outcome: Outcome,
        usage: Usage,
        ttft_ms: int | None,
        request_id: str | None,
    ) -> CallRecord:
        target = call.target or call.route.primary
        return CallRecord(
            call_id=call.call_id,
            context=call.context,
            route=call.route_name,
            platform=target.platform,
            model=target.model,
            outcome=outcome,
            attempts=call.attempts,
            fallback_used=call.fallback_used,
            fallback_path=call.fallback_path,
            usage=usage,
            cost_usd=cost_usd(self._config.pricing, target.model, usage),
            latency_ms=self._elapsed_ms(call),
            ttft_ms=ttft_ms,
            provider_request_id=request_id,
        )

    def _failure_record(self, call: _Call, error: GatewayError) -> CallRecord:
        outcome: Outcome = "unavailable" if error.kind == "unavailable" else "error"
        return self._record(call, outcome=outcome, usage=Usage(), ttft_ms=None, request_id=None)

    def _elapsed_ms(self, call: _Call) -> int:
        return round((self._clock() - call.started) * 1000)


class _StreamUsage:
    """Collects usage and the stop reason from stream events."""

    def __init__(self) -> None:
        self._usage: dict[str, Any] = {}
        self.stop_reason: str | None = None

    def add(self, event: dict[str, Any]) -> None:
        if event.get("type") == "message_start":
            self._usage.update(event.get("message", {}).get("usage") or {})
        elif event.get("type") == "message_delta":
            # Counts in message_delta are cumulative; non-null values replace earlier ones.
            delta_usage = event.get("usage") or {}
            self._usage.update({k: v for k, v in delta_usage.items() if v is not None})
            self.stop_reason = (event.get("delta") or {}).get("stop_reason") or self.stop_reason

    def usage(self) -> Usage:
        return Usage.from_api(self._usage)


def _outcome(stop_reason: str | None) -> Outcome:
    if stop_reason == "refusal":
        return "refused"
    if stop_reason == "max_tokens":
        return "max_tokens"
    return "ok"
