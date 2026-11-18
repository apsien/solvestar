"""Client for the LLM gateway (apps/gateway): every model, embedding, and rerank call from
the api goes through it (DESIGN.md §6)."""

import json
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, Literal

import httpx2

InputType = Literal["query", "document"]


class GatewayCallError(Exception):
    """The gateway rejected the call or could not complete it.

    `kind` is the gateway's error type (unknown_route, invalid_request, unavailable, or
    interrupted when a stream fails after output began), or `unavailable` when the gateway
    itself could not be reached.
    """

    def __init__(self, message: str, kind: str, status: int | None = None):
        super().__init__(message)
        self.kind = kind
        self.status = status


@dataclass(frozen=True)
class Embedded:
    vectors: list[list[float]]
    model: str
    cache_hits: int


class GatewayClient:
    def __init__(self, client: httpx2.AsyncClient):
        """`client` carries the gateway's base URL and timeouts; one per process."""
        self._client = client

    async def generate(
        self,
        route: str,
        tenant_id: str,
        request: dict[str, Any],
        conversation_id: uuid.UUID | None = None,
    ) -> dict[str, Any]:
        """The gateway's response: `message` plus outcome, model, usage, and cost."""
        return await self._post(
            "/v1/generate",
            {
                "route": route,
                "tenant_id": tenant_id,
                "conversation_id": str(conversation_id) if conversation_id else None,
                "request": request,
            },
        )

    async def stream(
        self,
        route: str,
        tenant_id: str,
        request: dict[str, Any],
        conversation_id: uuid.UUID | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """The model's stream events (Messages API shapes) as the gateway relays them, then
        `{"type": "gateway.done", "call": <summary>}`. Raises GatewayCallError when the call
        fails, before or during the stream."""
        body = {
            "route": route,
            "tenant_id": tenant_id,
            "conversation_id": str(conversation_id) if conversation_id else None,
            "request": request,
        }
        started = False
        try:
            async with self._client.stream("POST", "/v1/generate/stream", json=body) as response:
                if response.status_code != 200:
                    await response.aread()
                    raise _call_error(response)
                started = True
                name = ""
                async for line in response.aiter_lines():
                    if line.startswith("event: "):
                        name = line.removeprefix("event: ")
                    elif line.startswith("data: "):
                        data = json.loads(line.removeprefix("data: "))
                        if name == "gateway.error":
                            raise GatewayCallError(data["message"], data["type"])
                        if name == "gateway.done":
                            yield {"type": "gateway.done", "call": data}
                            return
                        yield data
        except httpx2.HTTPError as exc:
            kind = "interrupted" if started else "unavailable"
            raise GatewayCallError(f"Gateway stream failed: {exc!r}", kind) from exc
        raise GatewayCallError("Gateway stream ended without a result", "interrupted")

    async def embed(
        self, route: str, tenant_id: str, texts: list[str], input_type: InputType
    ) -> Embedded:
        data = await self._post(
            "/v1/embed",
            {"route": route, "tenant_id": tenant_id, "texts": texts, "input_type": input_type},
        )
        return Embedded(
            vectors=data["embeddings"], model=data["model"], cache_hits=data["cache_hits"]
        )

    async def rerank(
        self, route: str, tenant_id: str, query: str, documents: list[str], top_k: int | None
    ) -> list[tuple[int, float]]:
        """(document index, relevance score), best first."""
        data = await self._post(
            "/v1/rerank",
            {
                "route": route,
                "tenant_id": tenant_id,
                "query": query,
                "documents": documents,
                "top_k": top_k,
            },
        )
        return [(item["index"], item["relevance_score"]) for item in data["results"]]

    async def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        try:
            response = await self._client.post(path, json=body)
        except httpx2.HTTPError as exc:
            raise GatewayCallError(f"Gateway request failed: {exc!r}", "unavailable") from exc
        if response.status_code != 200:
            raise _call_error(response)
        try:
            data: dict[str, Any] = response.json()
        except ValueError as exc:
            raise GatewayCallError(
                "Gateway returned invalid JSON", "unavailable", response.status_code
            ) from exc
        return data


def _call_error(response: httpx2.Response) -> GatewayCallError:
    try:
        data = response.json()
    except ValueError:
        return GatewayCallError(
            f"Gateway returned {response.status_code}", "unavailable", response.status_code
        )
    error = data.get("error") or {}
    return GatewayCallError(
        error.get("message") or str(data.get("detail") or data),
        error.get("type") or "invalid_request",
        response.status_code,
    )
