"""The api's gateway client: successful calls and how failures are reported."""

import json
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


def _sse(*events: tuple[str, dict[str, object]]) -> httpx2.Response:
    body = "".join(f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in events)
    return httpx2.Response(200, content=body.encode())


async def _collect(client: GatewayClient) -> list[dict[str, object]]:
    return [event async for event in client.stream("resolution", "t1", {"messages": []})]


async def test_stream_relays_events_then_the_call_summary() -> None:
    response = _sse(
        ("message_start", {"type": "message_start", "message": {}}),
        ("message_stop", {"type": "message_stop"}),
        ("gateway.done", {"outcome": "ok"}),
    )

    events = await _collect(_client(lambda request: response))

    assert [e["type"] for e in events] == ["message_start", "message_stop", "gateway.done"]
    assert events[-1]["call"] == {"outcome": "ok"}


async def test_stream_failure_before_output_is_reported() -> None:
    response = httpx2.Response(503, json={"error": {"type": "unavailable", "message": "down"}})

    with pytest.raises(GatewayCallError) as caught:
        await _collect(_client(lambda request: response))

    assert (caught.value.kind, caught.value.status) == ("unavailable", 503)


@pytest.mark.parametrize(
    "events",
    [
        [("gateway.error", {"type": "interrupted", "message": "cut off"})],
        [],  # ended without a result
    ],
)
async def test_stream_failure_after_output_is_interrupted(
    events: list[tuple[str, dict[str, object]]],
) -> None:
    response = _sse(("message_start", {"type": "message_start", "message": {}}), *events)

    with pytest.raises(GatewayCallError) as caught:
        await _collect(_client(lambda request: response))

    assert caught.value.kind == "interrupted"
