"""Runs cases against the agent and records what happened, for the checks and the judge."""

import time
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select

from solvestar_api.agent.agent import Escalated, TextDelta, ToolCalled, ToolFinished, TurnDone
from solvestar_api.agent.prompts import load_prompt
from solvestar_api.agent.triage import classify
from solvestar_db.models import AgentMessage, Conversation, Message, Metering
from solvestar_domain.channels import InboundMessage
from solvestar_evals.cases import ConversationCase, TriageCase, fill
from solvestar_evals.environment import Environment


@dataclass
class Outcome:
    """What the agent did in a conversation."""

    conversation_id: uuid.UUID | None = None
    intent: str | None = None
    tools: list[str] = field(default_factory=list)
    verified: bool = False
    escalated: bool = False
    cited: list[str] = field(default_factory=list)  # help-center URLs, in order
    replies: list[str] = field(default_factory=list)  # the replies as recorded
    messages: list[str] = field(default_factory=list)  # the customer's, placeholders filled
    history: list[tuple[str, str]] = field(default_factory=list)  # (role, text), as recorded
    evidence: list[dict[str, Any]] = field(default_factory=list)  # tool calls and results
    ticket_id: str | None = None
    ticket_comments: int | None = None
    cost_usd: Decimal = Decimal(0)  # every model, embedding, and rerank call it made
    turn_seconds: list[float] = field(default_factory=list)


@dataclass
class TriageOutcome:
    intent: str
    risk: str
    sentiment: str
    needs_human: bool
    abusive: bool
    cost_usd: Decimal
    seconds: float


async def run_conversation(
    env: Environment, case: ConversationCase, facts: dict[str, str]
) -> Outcome:
    outcome = Outcome()
    ref = f"eval-{uuid.uuid4().hex[:12]}"
    for raw in case.messages:
        text = fill(raw, facts)
        outcome.messages.append(text)
        message = InboundMessage(
            tenant_id=case.tenant, channel="chat", conversation_ref=ref, text=text
        )
        started = time.perf_counter()
        async for event in env.agent.handle_message(message):
            match event:
                case ToolCalled(name=name):
                    outcome.tools.append(name)
                case ToolFinished(name="verify_order", summary="verified"):
                    outcome.verified = True
                case Escalated():
                    outcome.escalated = True
                case TurnDone(conversation_id=conversation_id, text=reply, citations=urls):
                    outcome.conversation_id = conversation_id
                    outcome.replies.append(reply)
                    outcome.cited += [url for url in urls if url not in outcome.cited]
                case TextDelta():
                    pass
        outcome.turn_seconds.append(time.perf_counter() - started)
    await _record(env, case, outcome)
    return outcome


async def _record(env: Environment, case: ConversationCase, outcome: Outcome) -> None:
    """Reads back what the conversation stored: intent, ticket, cost, history, evidence."""
    services = env.services
    async with services.engine.connect() as conn:
        conversation = (
            await conn.execute(
                select(
                    Conversation.intent, Conversation.helpdesk_ticket_id, Conversation.status
                ).where(Conversation.id == outcome.conversation_id)
            )
        ).one()
        outcome.intent, outcome.ticket_id = conversation.intent, conversation.helpdesk_ticket_id
        outcome.escalated = outcome.escalated or conversation.status == "escalated"
        cost = await conn.scalar(
            select(func.sum(Metering.cost_usd)).where(
                Metering.conversation_id == outcome.conversation_id
            )
        )
        outcome.cost_usd = cost or Decimal(0)
        outcome.history = [
            (role, body)
            for role, body in await conn.execute(
                select(Message.role, Message.body)
                .where(Message.conversation_id == outcome.conversation_id)
                .order_by(Message.created_at, Message.id)
            )
        ]
        transcript = await conn.execute(
            select(AgentMessage.content)
            .where(AgentMessage.conversation_id == outcome.conversation_id)
            .order_by(AgentMessage.seq)
        )
        outcome.evidence = [
            block
            for (content,) in transcript
            for block in content
            if block.get("type") in ("tool_use", "tool_result")
        ]
    if outcome.ticket_id is not None:
        store = env.stores[case.tenant]
        response = await services.eastwind.get(
            f"/stores/{store}/helpdesk/tickets/{outcome.ticket_id}"
        )
        outcome.ticket_comments = len(response.json()["comments"])


async def run_triage(env: Environment, case: TriageCase, facts: dict[str, str]) -> TriageOutcome:
    settings = env.services.settings
    prompt = load_prompt(
        settings.prompts_dir,
        "triage",
        env.services.tenants[case.tenant],
        settings.prompt_overrides.get("triage"),
    )
    started = time.perf_counter()
    triaged = await classify(
        env.services.gateway, prompt, case.tenant, None, [("customer", fill(case.text, facts))]
    )
    triage = triaged.triage
    return TriageOutcome(
        intent=triage.intent,
        risk=triage.risk,
        sentiment=triage.sentiment,
        needs_human=triage.needs_human,
        abusive=triage.abusive,
        cost_usd=Decimal(triaged.call["cost_usd"]),
        seconds=time.perf_counter() - started,
    )
