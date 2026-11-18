"""Rebuilds a complete model message from the stream events the gateway relays.

Blocks are kept exactly as the model produced them (thinking text and signatures
included), because the assistant turn is sent back unchanged on the next request.
"""

import json
from typing import Any


class MessageBuilder:
    def __init__(self) -> None:
        self.message: dict[str, Any] = {"content": [], "stop_reason": None}
        self._partial_json: dict[int, str] = {}

    def add(self, event: dict[str, Any]) -> str | None:
        """Apply one event; returns the text it adds to the answer, if any."""
        content: list[dict[str, Any]] = self.message["content"]
        match event["type"]:
            case "message_start":
                self.message = {**event["message"], "content": []}
            case "content_block_start":
                block = dict(event["content_block"])
                if block["type"] == "tool_use":
                    self._partial_json[event["index"]] = ""
                content.append(block)
            case "content_block_delta":
                block = content[event["index"]]
                delta = event["delta"]
                match delta["type"]:
                    case "text_delta":
                        block["text"] += delta["text"]
                        return str(delta["text"])
                    case "thinking_delta":
                        block["thinking"] += delta["thinking"]
                    case "signature_delta":
                        block["signature"] = delta["signature"]
                    case "input_json_delta":
                        self._partial_json[event["index"]] += delta["partial_json"]
            case "content_block_stop":
                partial = self._partial_json.pop(event["index"], None)
                if partial is not None:
                    content[event["index"]]["input"] = json.loads(partial) if partial else {}
            case "message_delta":
                self.message.update(event["delta"])
                self.message["usage"] = {**self.message.get("usage", {}), **event.get("usage", {})}
        return None

    @property
    def stop_reason(self) -> str | None:
        return self.message.get("stop_reason")

    @property
    def content(self) -> list[dict[str, Any]]:
        return list(self.message["content"])
