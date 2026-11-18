"""A fake gateway for agent tests: scripted model replies, streamed as the real gateway
streams them (Messages API events over SSE, then `gateway.done`).

Triage and handoff-summary calls get canned answers; resolution calls take the next
scripted reply. Embedding and reranking go to the knowledge-base fake, so searches work.
"""

import json
from dataclasses import dataclass, field
from typing import Any

import httpx2
from kb_fakes import FakeGateway

from solvestar_api.gateway import GatewayClient

TRIAGE_OK = {
    "intent": "returns_refunds",
    "confidence": 0.9,
    "risk": "low",
    "sentiment": "neutral",
    "language": "en",
    "needs_human": False,
    "abusive": False,
}


def text(value: str) -> dict[str, Any]:
    return {"type": "text", "text": value}


def tool_use(name: str, tool_input: dict[str, Any], tool_id: str = "toolu_1") -> dict[str, Any]:
    return {"type": "tool_use", "id": tool_id, "name": name, "input": tool_input}


def thinking(value: str = "Let me think.") -> dict[str, Any]:
    return {"type": "thinking", "thinking": value, "signature": "sig-" + value[:8]}


@dataclass
class Reply:
    content: list[dict[str, Any]]
    stop_reason: str = "end_turn"


def answer(value: str) -> Reply:
    return Reply([text(value)])


def calls(*blocks: dict[str, Any]) -> Reply:
    return Reply(list(blocks), "tool_use")


def call_summary(route: str, cost: str = "0.001") -> dict[str, Any]:
    return {
        "call_id": "00000000-0000-0000-0000-000000000001",
        "outcome": "ok",
        "route": route,
        "platform": "anthropic",
        "model": f"fake-{route}",
        "attempts": 1,
        "fallback_used": False,
        "usage": {
            "input_tokens": 100,
            "output_tokens": 20,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 50,
        },
        "cost_usd": cost,
        "latency_ms": 5,
        "ttft_ms": 2,
    }


def stream_events(reply: Reply) -> list[tuple[str, dict[str, Any]]]:
    """The (event name, data) pairs the gateway sends for one streamed reply."""
    events: list[tuple[str, dict[str, Any]]] = [
        (
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "model": "fake-resolution",
                    "content": [],
                    "stop_reason": None,
                    "usage": {"input_tokens": 100, "output_tokens": 1},
                },
            },
        )
    ]
    for index, block in enumerate(reply.content):
        if block["type"] == "text":
            start = {"type": "text", "text": ""}
            deltas = [{"type": "text_delta", "text": part} for part in _halves(block["text"])]
        elif block["type"] == "thinking":
            start = {"type": "thinking", "thinking": "", "signature": ""}
            deltas = [
                {"type": "thinking_delta", "thinking": block["thinking"]},
                {"type": "signature_delta", "signature": block["signature"]},
            ]
        else:
            start = {**block, "input": {}}
            deltas = [
                {"type": "input_json_delta", "partial_json": part}
                for part in _halves(json.dumps(block["input"]))
            ]
        events.append(
            (
                "content_block_start",
                {"type": "content_block_start", "index": index, "content_block": start},
            )
        )
        events += [
            ("content_block_delta", {"type": "content_block_delta", "index": index, "delta": delta})
            for delta in deltas
        ]
        events.append(("content_block_stop", {"type": "content_block_stop", "index": index}))
    events.append(
        (
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": reply.stop_reason, "stop_sequence": None},
                "usage": {"output_tokens": 20},
            },
        )
    )
    events.append(("message_stop", {"type": "message_stop"}))
    events.append(("gateway.done", call_summary("resolution")))
    return events


def _halves(value: str) -> list[str]:
    middle = len(value) // 2
    return [part for part in (value[:middle], value[middle:]) if part]


@dataclass
class ScriptedGateway:
    replies: list[Reply] = field(default_factory=list)
    triage: dict[str, Any] = field(default_factory=lambda: dict(TRIAGE_OK))
    failing: set[str] = field(default_factory=set)  # routes that answer 503
    requests: list[tuple[str, dict[str, Any]]] = field(default_factory=list)  # (route, body)
    kb: FakeGateway = field(default_factory=FakeGateway)

    def resolution_requests(self) -> list[dict[str, Any]]:
        return [body["request"] for route, body in self.requests if route == "resolution"]

    def routes(self) -> list[str]:
        return [route for route, _ in self.requests]

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        if path in ("/v1/embed", "/v1/rerank"):
            return self.kb.handle(request)
        body = json.loads(request.content)
        route = body["route"]
        self.requests.append((route, body))
        if route in self.failing:
            error = {"type": "unavailable", "message": "All targets failed"}
            return httpx2.Response(503, json={"error": error})
        if path == "/v1/generate/stream":
            reply = self.replies.pop(0)
            sse = "".join(
                f"event: {name}\ndata: {json.dumps(data)}\n\n"
                for name, data in stream_events(reply)
            )
            return httpx2.Response(
                200, content=sse.encode(), headers={"content-type": "text/event-stream"}
            )
        if route == "triage":
            message = {"content": [text(json.dumps(self.triage))]}
        else:
            message = {"content": [text("Customer wants: help.\nSuggested next step: reply.")]}
        return httpx2.Response(200, json={"message": message, **call_summary(route)})

    def client(self) -> GatewayClient:
        transport = httpx2.MockTransport(self.handle)
        return GatewayClient(httpx2.AsyncClient(transport=transport, base_url="http://gw.test"))
