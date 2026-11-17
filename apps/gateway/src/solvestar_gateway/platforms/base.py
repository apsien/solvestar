"""The interface every model platform implements (Anthropic API now, Bedrock in item 4.4).

Requests and responses use the Messages API shape on every platform, since all of them
serve Claude. Platforms do not retry; the executor owns retries, fallbacks, and circuit
breaking so it sees every attempt.
"""

from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal, Protocol

ErrorKind = Literal[
    "rate_limited",
    "overloaded",
    "server_error",
    "timeout",
    "connection",
    "invalid_request",
    "authentication",
    "permission",
    "not_found",
]

RETRYABLE: frozenset[ErrorKind] = frozenset(
    {"rate_limited", "overloaded", "server_error", "timeout", "connection"}
)


class PlatformError(Exception):
    def __init__(
        self,
        message: str,
        *,
        kind: ErrorKind,
        status: int | None = None,
        retry_after_s: float | None = None,
        request_id: str | None = None,
    ):
        super().__init__(message)
        self.kind = kind
        self.status = status
        self.retry_after_s = retry_after_s
        self.request_id = request_id

    @property
    def retryable(self) -> bool:
        return self.kind in RETRYABLE


@dataclass(frozen=True)
class Completion:
    message: dict[str, Any]
    request_id: str | None


@dataclass(frozen=True)
class OpenStream:
    """A started streaming response. `events` raises PlatformError on failure."""

    events: AsyncIterator[dict[str, Any]]
    close: Callable[[], Awaitable[None]]
    request_id: str | None


class Platform(Protocol):
    name: str

    async def create(self, model: str, params: dict[str, Any]) -> Completion: ...

    async def stream(self, model: str, params: dict[str, Any]) -> OpenStream: ...
