"""Triage: classify each customer message on the fast model (DESIGN.md §5.1).

The result routes the conversation (some messages go straight to a person) and is
recorded for analytics. Low confidence does not escalate in Phase 1: the resolution model
asks a clarifying question instead. Per-intent rollout stages (item 5.1) will make the
confidence threshold meaningful.
"""

import json
import uuid
from dataclasses import dataclass
from typing import Any, Literal, get_args

from pydantic import BaseModel, ConfigDict, ValidationError

from solvestar_api.agent.prompts import Prompt
from solvestar_api.gateway import GatewayCallError, GatewayClient

ROUTE = "triage"
HISTORY_MESSAGES = 10  # earlier messages given as context
MAX_MESSAGE_CHARS = 2000
PERSON_REQUESTED = "The customer asked for a person."
ABUSIVE = "The customer's messages are abusive."
HIGH_RISK = "High-risk request from an unhappy customer."

Intent = Literal[
    "order_status",
    "shipping_delivery",
    "returns_refunds",
    "damaged_defective",
    "warranty",
    "order_change_cancel",
    "product_question",
    "account",
    "other",
]


class Triage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    intent: Intent
    confidence: float
    risk: Literal["low", "medium", "high"]
    sentiment: Literal["negative", "neutral", "positive"]
    language: str
    needs_human: bool
    abusive: bool


SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "intent": {"type": "string", "enum": list(get_args(Intent))},
        "confidence": {"type": "number"},
        "risk": {"type": "string", "enum": ["low", "medium", "high"]},
        "sentiment": {"type": "string", "enum": ["negative", "neutral", "positive"]},
        "language": {"type": "string"},
        "needs_human": {"type": "boolean"},
        "abusive": {"type": "boolean"},
    },
    "required": [
        "intent",
        "confidence",
        "risk",
        "sentiment",
        "language",
        "needs_human",
        "abusive",
    ],
    "additionalProperties": False,
}


class TriageError(Exception):
    pass


@dataclass(frozen=True)
class Triaged:
    triage: Triage
    call: dict[str, Any]  # the gateway's call summary


def escalation_reason(triage: Triage) -> str | None:
    """Why this message goes straight to a person, if it does (DESIGN.md §5.5)."""
    if triage.needs_human:
        return PERSON_REQUESTED
    if triage.abusive:
        return ABUSIVE
    if triage.risk == "high" and triage.sentiment == "negative":
        return HIGH_RISK
    return None


def render_conversation(history: list[tuple[str, str]]) -> str:
    """(role, text) pairs as a labelled transcript, for the triage and handoff prompts."""
    labels = {"customer": "Customer", "assistant": "Assistant", "system": "Notice"}
    lines = [f"{labels.get(role, role)}: {text[:MAX_MESSAGE_CHARS]}" for role, text in history]
    return "<conversation>\n" + "\n\n".join(lines) + "\n</conversation>"


async def classify(
    gateway: GatewayClient,
    prompt: Prompt,
    tenant_id: str,
    conversation_id: uuid.UUID | None,
    history: list[tuple[str, str]],
) -> Triaged:
    """Classify the last message of `history` (the latest customer message)."""
    request = {
        "system": [{"type": "text", "text": prompt.text, "cache_control": {"type": "ephemeral"}}],
        "messages": [
            {
                "role": "user",
                "content": render_conversation(history[-HISTORY_MESSAGES:])
                + "\n\nClassify the customer's latest message.",
            }
        ],
        "output_config": {"format": {"type": "json_schema", "schema": SCHEMA}},
    }
    try:
        response = await gateway.generate(ROUTE, tenant_id, request, conversation_id)
    except GatewayCallError as exc:
        raise TriageError(f"Triage call failed: {exc}") from exc
    if response["outcome"] != "ok":
        raise TriageError(f"Triage call ended with outcome {response['outcome']}")
    text = "".join(
        block["text"] for block in response["message"]["content"] if block["type"] == "text"
    )
    try:
        triage = Triage.model_validate(json.loads(text))
    except (ValueError, ValidationError) as exc:
        raise TriageError(f"Triage returned an invalid result: {text[:200]!r}") from exc
    call = {key: value for key, value in response.items() if key != "message"}
    return Triaged(triage=triage, call=call)
