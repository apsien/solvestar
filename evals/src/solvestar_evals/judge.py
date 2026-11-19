"""The LLM judge: scores a golden conversation's correctness, groundedness, and tone
against its reference, with the evidence the agent had and the store's policy for its
actions (config/prompts/judge/v2.md)."""

import json
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from string import Template
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from solvestar_api.agent.prompts import policy_text
from solvestar_api.agent.triage import render_conversation
from solvestar_api.gateway import GatewayClient
from solvestar_api.tenants.config import TenantConfig
from solvestar_evals.runner import Outcome

ROUTE = "judge"
VERSION = "judge/v2"
EVIDENCE_CHARS = 4000  # per tool result
SCORES = ("correctness", "groundedness", "tone")

_score = {"type": "integer", "enum": [1, 2, 3, 4, 5]}
SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        **{name: _score for name in SCORES},
        **{f"{name}_reason": {"type": "string"} for name in SCORES},
    },
    "required": [*SCORES, *(f"{name}_reason" for name in SCORES)],
    "additionalProperties": False,
}


class Verdict(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    correctness: int = Field(ge=1, le=5)
    groundedness: int = Field(ge=1, le=5)
    tone: int = Field(ge=1, le=5)
    correctness_reason: str
    groundedness_reason: str
    tone_reason: str


@dataclass(frozen=True)
class Judged:
    verdict: Verdict
    cost_usd: Decimal


class JudgeError(Exception):
    pass


def judge_prompt(prompts_dir: Path, tenant: TenantConfig) -> str:
    template = Template((prompts_dir / VERSION).with_suffix(".md").read_text())
    return template.substitute(
        brand_name=tenant.name,
        brand_description=tenant.brand.description if tenant.brand else "a range of products",
        policy=policy_text(tenant.policy),
    ).strip()


def render_evidence(evidence: list[dict[str, Any]]) -> str:
    if not evidence:
        return "<evidence>\n(The assistant looked nothing up.)\n</evidence>"
    lines = []
    for block in evidence:
        if block["type"] == "tool_use":
            lines.append(f"Tool call: {block['name']} {json.dumps(block['input'])}")
        else:
            content = block.get("content", "")
            if isinstance(content, list):
                content = "".join(part.get("text", "") for part in content)
            error = " (error)" if block.get("is_error") else ""
            lines.append(f"Result{error}: {str(content)[:EVIDENCE_CHARS]}")
    return "<evidence>\n" + "\n\n".join(lines) + "\n</evidence>"


async def judge(
    gateway: GatewayClient, system: str, tenant_id: str, outcome: Outcome, reference: str
) -> Judged:
    content = (
        f"{render_conversation(outcome.history)}\n\n{render_evidence(outcome.evidence)}\n\n"
        f"<reference>\n{reference}\n</reference>\n\nGrade the assistant."
    )
    request = {
        "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
        "messages": [{"role": "user", "content": content}],
        "output_config": {"format": {"type": "json_schema", "schema": SCHEMA}},
    }
    response = await gateway.generate(ROUTE, tenant_id, request, outcome.conversation_id)
    text = "".join(b["text"] for b in response["message"]["content"] if b["type"] == "text")
    try:
        verdict = Verdict.model_validate(json.loads(text))
    except ValueError as exc:
        raise JudgeError(f"The judge returned an invalid verdict: {text[:200]!r}") from exc
    return Judged(verdict, Decimal(response["cost_usd"]))
