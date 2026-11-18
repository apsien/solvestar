"""Client for the LLM gateway (apps/gateway): every model, embedding, and rerank call from
the api goes through it (DESIGN.md §6)."""

import uuid
from dataclasses import dataclass
from typing import Any, Literal

import httpx2

InputType = Literal["query", "document"]


class GatewayCallError(Exception):
    """The gateway rejected the call or could not complete it.

    `kind` is the gateway's error type (unknown_route, invalid_request, unavailable), or
    `unavailable` when the gateway itself could not be reached.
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
        try:
            data: dict[str, Any] = response.json()
        except ValueError as exc:
            raise GatewayCallError(
                f"Gateway returned invalid JSON ({response.status_code})",
                "unavailable",
                response.status_code,
            ) from exc
        if response.status_code != 200:
            error = data.get("error") or {}
            raise GatewayCallError(
                error.get("message") or str(data.get("detail") or data),
                error.get("type") or "invalid_request",
                response.status_code,
            )
        return data
