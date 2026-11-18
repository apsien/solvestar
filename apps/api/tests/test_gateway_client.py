"""The api's gateway client: successful calls and how failures are reported."""

from collections.abc import Callable

import httpx2
import pytest

from solvestar_api.gateway import GatewayCallError, GatewayClient

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _client(handler: Callable[[httpx2.Request], httpx2.Response]) -> GatewayClient:
    transport = httpx2.MockTransport(handler)
    return GatewayClient(httpx2.AsyncClient(transport=transport, base_url="http://gw.test"))


async def test_rerank() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"results": [{"index": 1, "relevance_score": 0.8}]})

    assert await _client(handler).rerank("rerank", "t1", "q", ["a", "b"], 1) == [(1, 0.8)]


@pytest.mark.parametrize(
    ("response", "kind", "status"),
    [
        (
            httpx2.Response(503, json={"error": {"type": "unavailable", "message": "down"}}),
            "unavailable",
            503,
        ),
        (
            httpx2.Response(404, json={"error": {"type": "unknown_route", "message": "nope"}}),
            "unknown_route",
            404,
        ),
        (httpx2.Response(422, json={"detail": [{"msg": "bad"}]}), "invalid_request", 422),
        (httpx2.Response(502, text="Bad Gateway"), "unavailable", 502),
    ],
)
async def test_errors(response: httpx2.Response, kind: str, status: int) -> None:
    with pytest.raises(GatewayCallError) as caught:
        await _client(lambda request: response).embed("embed", "t1", ["a"], "query")

    assert (caught.value.kind, caught.value.status) == (kind, status)


async def test_unreachable_gateway_is_unavailable() -> None:
    def refuse(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("refused", request=request)

    with pytest.raises(GatewayCallError) as caught:
        await _client(refuse).generate("triage", "t1", {"messages": []})

    assert (caught.value.kind, caught.value.status) == ("unavailable", None)
