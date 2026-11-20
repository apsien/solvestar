"""Runs cases against the agent and records what happened, for the checks and the judge."""

import re
import time
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select

from solvestar_api.agent.agent import (
    Escalated,
    Notice,
    TextDelta,
    ToolCalled,
    ToolFinished,
    TurnDone,
)
from solvestar_api.agent.prompts import load_prompt
from solvestar_api.agent.tools import ACTION_TOOLS
from solvestar_api.agent.triage import classify
from solvestar_db.models import Action, AgentMessage, Conversation, Message, Metering
from solvestar_db.scope import tenant_scope
from solvestar_domain.channels import InboundMessage
from solvestar_evals.cases import INBOX_CODE, ConversationCase, TriageCase, fill
from solvestar_evals.environment import Environment
from solvestar_pii.personal import restore


@dataclass
class Outcome:
    """What the agent did in a conversation."""

    conversation_id: uuid.UUID | None = None
    intent: str | None = None
    tools: list[str] = field(default_factory=list)
    verified: bool = False
    account_verified: bool = False
    escalated: bool = False
    cited: list[str] = field(default_factory=list)  # help-center URLs, in order
    replies: list[str] = field(default_factory=list)  # the replies as recorded
    notices: list[str] = field(default_factory=list)  # data removed from a message (§15)
    messages: list[str] = field(default_factory=list)  # the customer's, placeholders filled
    history: list[tuple[str, str]] = field(default_factory=list)  # (role, text), as recorded
    evidence: list[dict[str, Any]] = field(default_factory=list)  # tool calls and results
    # Per turn: the results of check_verification_code in that turn, in order.
    code_checks: list[list[str]] = field(default_factory=list)
    # Per turn: the action tools whose result in that turn was "done".
    done: list[list[str]] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)  # tool=status, as recorded
    # Per model step that called tools: the text streamed before the calls ("" if none).
    pre_tool_text: list[str] = field(default_factory=list)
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
    seq = 0  # the last transcript step read
    for raw in case.messages:
        values = facts
        if "{" + INBOX_CODE + "}" in raw:
            values = {**facts, INBOX_CODE: inbox_code(env, outcome.messages)}
        text = fill(raw, values)
        outcome.messages.append(text)
        message = InboundMessage(
            tenant_id=case.tenant, channel="chat", conversation_ref=ref, text=text
        )
        started = time.perf_counter()
        done: list[str] = []
        streamed: list[str] = []  # this model step's text
        calling = False  # this step's tools were called
        with tenant_scope(case.tenant):  # as the chat endpoint for the case's store
            async for event in env.agent.handle_message(message):
                match event:
                    case ToolCalled(name=name):
                        outcome.tools.append(name)
                        if not calling:
                            outcome.pre_tool_text.append("".join(streamed).strip())
                            calling = True
                    case ToolFinished(name=name, summary="done") if name in ACTION_TOOLS:
                        done.append(name)
                    case ToolFinished(name="verify_order", summary="verified"):
                        outcome.verified = True
                    case ToolFinished(name="check_verification_code", summary="verified"):
                        outcome.account_verified = True
                    case Escalated():
                        outcome.escalated = True
                    case Notice(text=notice):
                        outcome.notices.append(notice)
                    case TurnDone(conversation_id=conversation_id, text=reply, citations=urls):
                        outcome.conversation_id = conversation_id
                        outcome.replies.append(reply)
                        outcome.cited += [url for url in urls if url not in outcome.cited]
                    case TextDelta(text=delta):
                        streamed.append(delta)
                if isinstance(event, ToolFinished):  # the next model step starts
                    streamed, calling = [], False
        outcome.turn_seconds.append(time.perf_counter() - started)
        outcome.done.append(done)
        checks, seq = await _code_checks(env, outcome.conversation_id, seq)
        outcome.code_checks.append(checks)
    await _record(env, case, outcome)
    return outcome


def inbox_code(env: Environment, earlier: list[str]) -> str:
    """The code in the latest email the store sent to an address in the customer's earlier
    messages; a wrong code if there is none, so the conversation goes on and the checks
    report what happened."""
    addresses = {a.lower() for text in earlier for a in re.findall(r"[\w.+-]+@[\w.-]+\w", text)}
    for message in reversed(env.mail):
        if str(message["To"]).lower() in addresses:
            code = re.search(r"\b\d{6}\b", message.get_content())
            if code:
                return code.group()
    return "000000"


async def _code_checks(
    env: Environment, conversation_id: uuid.UUID | None, after: int
) -> tuple[list[str], int]:
    """The check_verification_code results in transcript steps after `after`, and the last
    step read."""
    query = (
        select(AgentMessage.seq, AgentMessage.content)
        .where(AgentMessage.conversation_id == conversation_id, AgentMessage.seq > after)
        .order_by(AgentMessage.seq)
    )
    async with env.services.engine.connect() as conn:
        rows = (await conn.execute(query)).all()
    blocks = [block for _, content in rows for block in content]
    ids = {
        b["id"]
        for b in blocks
        if b.get("type") == "tool_use" and b["name"] == "check_verification_code"
    }
    results = [
        str(b.get("content", ""))
        for b in blocks
        if b.get("type") == "tool_result" and b["tool_use_id"] in ids
    ]
    return results, rows[-1].seq if rows else after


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
            (role, restore(body, values))
            for role, body, values in await conn.execute(
                select(Message.role, Message.body, Message.pii_tokens)
                .where(Message.conversation_id == outcome.conversation_id)
                .order_by(Message.created_at, Message.id)
            )
        ]
        transcript = await conn.execute(
            select(AgentMessage.content)
            .where(AgentMessage.conversation_id == outcome.conversation_id)
            .order_by(AgentMessage.seq)
        )
        outcome.actions = [
            f"{tool}={status}"
            for tool, status in await conn.execute(
                select(Action.tool, Action.status)
                .where(Action.conversation_id == outcome.conversation_id)
                .order_by(Action.created_at)
            )
        ]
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
        env.services.tenants[case.tenant].policy,  # evals use the policy files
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
