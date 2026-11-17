"""The HTTP API: request validation, status codes, and the SSE stream format."""

import json
from typing import Any

from fastapi.testclient import TestClient
from gateway_fakes import Harness, make_harness, message, overloaded, stream_events

from solvestar_gateway.main import create_app

BODY = {
    "route": "test",
    "tenant_id": "eastwind-outdoor",
    "request": {"messages": [{"role": "user", "content": "Hi"}]},
}


def _client(harness: Harness) -> TestClient:
    return TestClient(create_app(executor=harness.executor))


def _sse_events(text: str) -> list[tuple[str, dict[str, Any]]]:
    events = []
    for block in text.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines())
        events.append((lines["event"], json.loads(lines["data"])))
    return events


def test_generate() -> None:
    harness = make_harness({"model-a": [message()]})
    with _client(harness) as client:
        response = client.post("/v1/generate", json=BODY)

    assert response.status_code == 200
    body = response.json()
    assert body["message"]["content"][0]["text"] == "Hello"
    assert body["outcome"] == "ok"
    assert body["model"] == "model-a"
    assert body["usage"]["input_tokens"] == 100
    assert body["cost_usd"] == "0.000140"
    assert body["call_id"] == str(harness.metered[0].call_id)


def test_caller_cannot_choose_the_model() -> None:
    harness = make_harness({})
    body = {**BODY, "request": {**BODY["request"], "model": "claude-opus-5-5"}}
    with _client(harness) as client:
        response = client.post("/v1/generate", json=body)

    assert response.status_code == 422
    assert harness.platform.calls == []


def test_messages_are_required() -> None:
    with _client(make_harness({})) as client:
        response = client.post("/v1/generate", json={**BODY, "request": {}})

    assert response.status_code == 422


def test_unknown_route_is_404() -> None:
    with _client(make_harness({})) as client:
        response = client.post("/v1/generate", json={**BODY, "route": "nope"})

    assert response.status_code == 404
    assert response.json()["error"]["type"] == "unknown_route"


def test_unavailable_is_503() -> None:
    harness = make_harness({"model-a": [overloaded()] * 2, "model-b": [overloaded()] * 2})
    with _client(harness) as client:
        response = client.post("/v1/generate", json=BODY)

    assert response.status_code == 503
    assert response.json()["error"]["type"] == "unavailable"


def test_stream_sends_model_events_then_gateway_done() -> None:
    harness = make_harness({"model-a": [stream_events()]})
    with _client(harness) as client:
        response = client.post("/v1/generate/stream", json=BODY)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    events = _sse_events(response.text)
    assert [name for name, _ in events] == [
        "message_start",
        "content_block_start",
        "content_block_delta",
        "content_block_stop",
        "message_delta",
        "message_stop",
        "gateway.done",
    ]
    done = events[-1][1]
    assert (done["outcome"], done["model"], done["cost_usd"]) == ("ok", "model-a", "0.000140")


def test_stream_unavailable_before_output_is_503() -> None:
    harness = make_harness({"model-a": [overloaded()] * 2, "model-b": [overloaded()] * 2})
    with _client(harness) as client:
        response = client.post("/v1/generate/stream", json=BODY)

    assert response.status_code == 503
    assert response.json()["error"]["type"] == "unavailable"


def test_stream_interrupted_after_output_ends_with_gateway_error() -> None:
    broken = [*stream_events()[:3], overloaded()]
    harness = make_harness({"model-a": [broken]})
    with _client(harness) as client:
        response = client.post("/v1/generate/stream", json=BODY)

    assert response.status_code == 200
    name, data = _sse_events(response.text)[-1]
    assert name == "gateway.error"
    assert data["type"] == "interrupted"
    assert data["outcome"] == "error"
