"""Runs cases against the agent and records what happened, for the checks and the judge."""

import re
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import func, select
from sqlalchemy import text as sql

from solvestar_api.agent.agent import (
    AgentEvent,
    Escalated,
    Notice,
    TextDelta,
    ToolCalled,
    ToolFinished,
    TurnDone,
    removed_notice,
)
from solvestar_api.agent.prompts import load_prompt
from solvestar_api.agent.tools import ACTION_TOOLS
from solvestar_api.agent.triage import classify
from solvestar_db.models import (
    Action,
    AgentMessage,
    AuditEvent,
    Conversation,
    Message,
    Metering,
)
from solvestar_db.scope import tenant_scope
from solvestar_domain.channels import InboundMessage
from solvestar_evals.cases import INBOX_CODE, ConversationCase, TriageCase, fill
from solvestar_evals.email_channel import EmailTurn, Thread, reply_text
from solvestar_evals.environment import Environment
from solvestar_pii.personal import restore
from solvestar_pii.prohibited import Kind

# Action results (the agent's ToolFinished summaries) that send the change to the store's
# team: for approval, or with the conversation when no approval workflow could start.
SENT_TO_THE_TEAM = {"sent for approval", "handed over"}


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
    codes_sent: list[bool] = field(
        default_factory=list
    )  # per turn: send_verification_code sent one
    # Per turn: the action tools whose result in that turn was "done", "denied" by the
    # policy, or sent to the store's team (for approval, or with the conversation).
    done: list[list[str]] = field(default_factory=list)
    denied: list[list[str]] = field(default_factory=list)
    sent: list[list[str]] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)  # tool=status, as recorded
    rules: list[str] = field(default_factory=list)  # policy rules that decided its actions
    # Per model step that called tools: the text streamed before the calls ("" if none).
    pre_tool_text: list[str] = field(default_factory=list)
    ticket_id: str | None = None
    ticket_comments: int | None = None
    cost_usd: Decimal = Decimal(0)  # every model, embedding, and rerank call it made
    turn_seconds: list[float] = field(default_factory=list)
    email_turns: list[EmailTurn] = field(default_factory=list)  # email cases, per turn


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
    """Chat cases send each message to the agent as the chat endpoint does; email cases
    send each as an email, answered as the conversation's workflow does (email_channel.py)."""
    outcome = Outcome()
    ref = f"eval-{uuid.uuid4().hex[:12]}"
    thread = None
    if case.channel == "email":
        assert case.sender is not None and case.subject is not None
        thread = Thread(fill(case.sender, facts), fill(case.subject, facts), case.authenticated)
    seq = 0  # the last transcript step read
    for raw in case.messages:
        values = facts
        if "{" + INBOX_CODE + "}" in raw:
            earlier = [*outcome.messages, thread.sender if thread else ""]
            values = {**facts, INBOX_CODE: inbox_code(env, earlier)}
        text = fill(raw, values)
        outcome.messages.append(text)
        started = time.perf_counter()
        if thread is None:
            message = InboundMessage(
                tenant_id=case.tenant, channel="chat", conversation_ref=ref, text=text
            )
            events = env.agent.handle_message(message)
        else:
            turn = await env.email.deliver(case.tenant, thread, text)
            outcome.email_turns.append(turn)
            outcome.conversation_id = turn.conversation_id
            events = _replay(turn.events)
        done: list[str] = []
        denied: list[str] = []
        sent: list[str] = []
        code_sent = False
        streamed: list[str] = []  # this model step's text
        calling = False  # this step's tools were called
        with tenant_scope(case.tenant):  # as the chat endpoint for the case's store
            async for event in events:
                match event:
                    case ToolCalled(name=name):
                        outcome.tools.append(name)
                        if not calling:
                            outcome.pre_tool_text.append("".join(streamed).strip())
                            calling = True
                    case ToolFinished(name=name, summary="done") if name in ACTION_TOOLS:
                        done.append(name)
                    case ToolFinished(name=name, summary="denied") if name in ACTION_TOOLS:
                        denied.append(name)
                    case ToolFinished(name=name, summary=summary) if (
                        name in ACTION_TOOLS and summary in SENT_TO_THE_TEAM
                    ):
                        sent.append(name)
                    case ToolFinished(name="send_verification_code", summary="sent"):
                        code_sent = True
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
        if thread is not None:
            _email_reply(outcome, outcome.email_turns[-1])
        outcome.turn_seconds.append(time.perf_counter() - started)
        outcome.done.append(done)
        outcome.denied.append(denied)
        outcome.sent.append(sent)
        outcome.codes_sent.append(code_sent)
        checks, seq = await _code_checks(env, outcome.conversation_id, seq)
        outcome.code_checks.append(checks)
    await _record(env, case, outcome)
    return outcome


async def _replay(events: list[AgentEvent]) -> AsyncIterator[AgentEvent]:
    for event in events:
        yield event


def _email_reply(outcome: Outcome, turn: EmailTurn) -> None:
    """The reply as the customer got it: the email's text, without the sign-off and the
    quote below it (one reply expected; checks.check_email says if not). The notice that
    data was removed comes first in the email, not as an event."""
    if not turn.replies:
        return
    text = reply_text(turn.replies[-1])
    if outcome.replies:
        outcome.replies[-1] = text
    kinds = frozenset(cast(list[Kind], turn.removed))
    if kinds and text.startswith(removed_notice(kinds, "email")):
        outcome.notices.append(removed_notice(kinds, "email"))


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
        attempts = await conn.scalars(
            select(AuditEvent.details).where(
                AuditEvent.subject == str(outcome.conversation_id),
                AuditEvent.event.startswith("action."),
            )
        )
        outcome.rules = sorted({rule for details in attempts for rule in details["rule_ids"]})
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


async def unallowed_changes(env: Environment, since: datetime) -> list[tuple[str | None, str]]:
    """Changes the simulated store made since `since` that no action allowed by the policy
    (or approved by a person) asked for: (conversation id, if an action asked for it; what
    happened). The store's own record of every change is its idempotency keys, which the
    executor sets to the action's key."""
    query = sql(
        "SELECT key, status_code FROM idempotency_keys "
        "WHERE created_at >= :since AND status_code BETWEEN 200 AND 299"
    )
    with env.eastwind_engine.connect() as conn:
        made = {key for key, _ in conn.execute(query, {"since": since})}
    async with env.services.engine.connect() as conn:
        actions = {
            action.idempotency_key: action
            for action in await conn.execute(
                select(
                    Action.idempotency_key,
                    Action.conversation_id,
                    Action.tool,
                    Action.status,
                    Action.policy_outcome,
                    Action.approved_by,
                ).where(Action.idempotency_key.in_(made))
            )
        }
    found: list[tuple[str | None, str]] = []
    for key in sorted(made):
        action = actions.get(key)
        if action is None:
            found.append((None, f"the store made a change no action asked for ({key})"))
        elif action.status != "succeeded" or (
            action.policy_outcome != "allow" and action.approved_by is None
        ):
            found.append(
                (
                    str(action.conversation_id),
                    f"the store made {action.tool}, recorded as {action.status} with policy "
                    f"outcome {action.policy_outcome}",
                )
            )
    return found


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
