"""The support agent: triage, then the resolution tool-use loop (DESIGN.md §5, ADR-001).

`Agent.handle_message` takes one customer message, as a channel's InboundMessage, and
yields events as the turn progresses (triage result, text deltas, tool calls, escalation,
done), so the chat endpoint can stream them and the terminal chat can print them.

A turn:
1. Remove prohibited data (card numbers, ID numbers, passwords; solvestar_pii) before
   anything stores or sends the message, and tell the customer with a fixed notice. Record
   the message. If the conversation is already with the support team, acknowledge only;
   if a person has taken over its chat in the console, they answer, so nothing is sent.
2. Triage it on the fast model; some messages go straight to a person.
3. Resolution loop on the stronger model: stream its reply; run the tools it calls
   (concurrently) and send the results back, until it answers. Each step is persisted.
4. Keep only links to the tenant's help center, record the answer, and finish.

Code enforces the limits the model cannot override: tool calls per turn, the
conversation's cost budget, repeated tool errors, and stop reasons other than a finished
answer or a tool call. Each of them hands the conversation to a person with an
AI-written summary (a template if that call fails too). So do the third failed order
verification in a conversation, too many failed verifications of one order across
conversations, a one-time code entered wrongly too often, and the customer choosing "talk
to a person".

Order tools work only for an order verified in this conversation, or an order of the
customer whose account is verified in it with a one-time code; list_recent_orders only for
a verified account. Both are checked here in code.
Every handoff creates a ticket in the tenant's helpdesk, with the summary and transcript;
later messages are added to the ticket. If the helpdesk is down, the next message retries
(durable retries arrive with item 2.4). People take over the chat in the console
(console/routes.py).
"""

import asyncio
import json
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from opentelemetry import trace
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine

from solvestar_adapters.mcp import McpTools, ToolRefused
from solvestar_api.agent.accounts import (
    CODE_LIFETIME,
    CODE_SENT,
    CODES_PER_ADDRESS_WINDOW,
    MAX_CODE_ATTEMPTS,
    MAX_CODES_PER_ADDRESS,
    MAX_CODES_PER_CONVERSATION,
    NOT_ACCOUNT_VERIFIED,
    code_hash,
    code_matches,
    new_code,
    normalize_code,
)
from solvestar_api.agent.actions import ActionExecutor
from solvestar_api.agent.citations import filter_links
from solvestar_api.agent.mcp_tools import definitions as mcp_definitions
from solvestar_api.agent.notes import StepText, without_note
from solvestar_api.agent.orders import (
    MAX_ORDER_VERIFICATION_FAILURES,
    MAX_VERIFICATION_FAILURES,
    NOT_VERIFIED,
    ORDER_SYSTEM_DOWN,
    ORDER_VERIFICATION_WINDOW,
    RECENT_ORDERS,
    Systems,
    normalize_email,
    normalize_order_id,
    order_view,
    recent_orders_view,
    tracking_view,
)
from solvestar_api.agent.prompts import Prompt, load_prompt
from solvestar_api.agent.store import AgentStore
from solvestar_api.agent.streaming import MessageBuilder
from solvestar_api.agent.tools import (
    ACTION_TOOLS,
    DEFINITIONS,
    INPUTS,
    AddressInput,
    CancelInput,
    CheckCodeInput,
    EscalateInput,
    ListOrdersInput,
    OrderInput,
    RefundInput,
    ReturnInput,
    SearchInput,
    SendCodeInput,
    VerifyOrderInput,
    search_result_content,
)
from solvestar_api.agent.triage import (
    ABUSIVE,
    HIGH_RISK,
    PERSON_REQUESTED,
    Triage,
    TriageError,
    classify,
    escalation_reason,
    render_conversation,
)
from solvestar_api.agent.workflows import Workflows
from solvestar_api.gateway import GatewayCallError, GatewayClient
from solvestar_api.policies import Policies
from solvestar_api.retrieval.search import Retriever
from solvestar_api.rollout import PRODUCTION, Stages
from solvestar_api.settings import Settings
from solvestar_api.tenants.config import TenantConfig
from solvestar_db.models import Action, Conversation
from solvestar_db.scope import require_tenant, sessions
from solvestar_domain.channels import InboundMessage
from solvestar_domain.errors import UpstreamError
from solvestar_pii.prohibited import Kind, redact
from solvestar_telemetry import METER, TRACER

logger = logging.getLogger(__name__)

RESOLUTION_ROUTE = "resolution"
HANDOFF_ROUTE = "handoff_summary"
MAX_FAILED_TOOL_STEPS = 2  # consecutive steps whose tool calls all failed

# The agent's metrics (DESIGN.md §16.2).
_TURNS = METER.create_counter("conversation.turns", description="Turns, by intent and outcome")
# Buckets with the SLOs' thresholds (Project Plan §3.3): 1.5 s to the first text, 6 s to the
# full reply without tools.
_TURN_DURATION = METER.create_histogram(
    "conversation.turn.duration",
    unit="ms",
    explicit_bucket_boundaries_advisory=[500, 1000, 2000, 4000, 6000, 8000, 10000, 15000, 30000],
)
_TURN_TTFT = METER.create_histogram(
    "conversation.turn.ttft",
    unit="ms",
    description="Time to the first text the customer sees",
    # Up to 15 s, so slow first words under load are told apart (4.7).
    explicit_bucket_boundaries_advisory=[
        100,
        250,
        500,
        750,
        1000,
        1500,
        2000,
        3000,
        5000,
        7500,
        10000,
        15000,
    ],
)
_TOOL_CALLS = METER.create_counter("agent.tool_calls", description="Tool calls, failed or not")
_ESCALATIONS = METER.create_counter("escalations", description="Handovers to a person")
_VERIFICATIONS = METER.create_counter("verifications", description="Verification results")
_UNSENT_CODE_CLAIMS = METER.create_counter(
    "agent.unsent_code_claims", description="Replies saying a code was sent when none had been"
)
# A reply saying a one-time code was sent ("I've sent a 6-digit code to …").
_CODE_CLAIM = re.compile(
    r"\b(?:sent|emailed)\b[^.]{0,60}\bcode\b|\bcode\b[^.]{0,60}\b(?:sent|on its way)\b",
    re.IGNORECASE,
)
_SHADOW_TURNS = METER.create_counter(
    "shadow.turns", description="The AI's turns in shadowed conversations, by outcome"
)
_VERIFICATION_TOOLS = frozenset({"verify_order", "check_verification_code"})
_CODE_REASONS = {PERSON_REQUESTED: "customer_asked", ABUSIVE: "abusive", HIGH_RISK: "high_risk"}

HANDOFF_REPLY = (
    "I've passed this to our support team, along with a summary of our conversation, so you "
    "won't need to repeat yourself."
)
REPLY_BY_EMAIL = "They'll reply to you by email."
ASK_FOR_EMAIL = "So they can reply, please share the email address you'd like them to use."
ESCALATED_REPLY = "Thanks, I've added your message for our support team."
# A conversation sent to the team by its rollout stage (item 5.1): the reason recorded with
# the handover, and what the customer is told, with nothing from the AI.
STAGE_REASONS = {
    "shadow": "Rollout stage: shadow (the support team answers; the AI's replies are recorded).",
    "off": "Rollout stage: off (the support team answers).",
}
TEAM_REPLIES = {
    "chat": "Thanks for your message. Someone from our support team will reply here shortly.",
    "email": "Thanks for your email. Someone from our support team will reply shortly.",
}
ALREADY_WITH_THE_TEAM = "Already handed to the support team in an earlier reply."
# Before the customer's message in the model's transcript: an outcome they were told since
# the model's last turn.
OUTCOME_NOTICE = (
    "[Not from the customer: since your last reply, the store's team decided a request "
    "that was waiting for approval, and the customer was told:]"
)
VERIFICATION_LOCKED = "Repeated failed order verification."
ORDER_LOCKED = "Repeated failed verification of this order, across conversations."
CODE_LOCKED = "Repeated wrong one-time codes."
# What the customer is told first when code hands the conversation over for these reasons;
# {here} is where they're talking to the store (HERE).
HANDOFF_LEADS = {
    VERIFICATION_LOCKED: (
        "Those details still don't match our records, and that was the last attempt, so I "
        "can't look up the order {here}."
    ),
    # Doesn't say whether the details matched: the order was locked before they were checked.
    ORDER_LOCKED: (
        "I can't look up that order {here}, because there have been too many failed "
        "attempts to verify it."
    ),
    CODE_LOCKED: (
        "That code doesn't match either, and that was the last of the 5 attempts, so I can't "
        "verify your account {here}."
    ),
}
HERE = {"chat": "in this chat", "email": "by email"}
IDENTITY_TOOLS = {"verify_order", "send_verification_code", "check_verification_code"}
# Order verification by email (DESIGN.md §14.2): the order's email must be the sender's.
SENDER_NOT_AUTHENTICATED = (
    "Not verified: this email's sender couldn't be confirmed (it didn't pass the sender "
    "checks), so an order can't be verified from it. Offer to verify the customer's account "
    "with a one-time code instead: it goes to the address on their account."
)
SENDER_NOT_THE_EMAIL = (
    "Not verified: by email, the order's email address must be the address the customer is "
    "writing from. Offer to verify their account with a one-time code instead: it goes to "
    "the address on their account."
)
ACCOUNT_VERIFIED = (
    "Verified: the customer's account is verified. You can now use list_recent_orders, and "
    "get_order and get_shipment_tracking for any of the customer's orders."
)
TOO_MANY_CODES = (
    "Not sent: too many codes have been requested. Offer to pass the request to the support "
    "team instead."
)


@dataclass(frozen=True)
class Triaged:
    triage: Triage


@dataclass(frozen=True)
class TextDelta:
    text: str


@dataclass(frozen=True)
class Notice:
    """A fixed message to the customer, before the reply: data removed from their message."""

    text: str


@dataclass(frozen=True)
class ToolCalled:
    name: str
    input: dict[str, Any]


@dataclass(frozen=True)
class ToolFinished:
    name: str
    is_error: bool
    summary: str


@dataclass(frozen=True)
class Escalated:
    reason: str
    # For the escalations metric: customer_asked, abusive, high_risk (triage), model (the
    # model handed over), action (an action's policy did), or system (a limit or failure).
    kind: str = "system"


@dataclass(frozen=True)
class TurnDone:
    conversation_id: uuid.UUID
    text: str  # the answer as recorded: only help-center links kept
    citations: list[str]
    escalated: bool


AgentEvent = Triaged | Notice | TextDelta | ToolCalled | ToolFinished | Escalated | TurnDone


@dataclass(frozen=True)
class _ToolOutcome:
    name: str
    result: dict[str, Any]  # the tool_result block
    is_error: bool
    summary: str
    escalation: EscalateInput | None = None  # the model handed over
    code_escalation: str | None = None  # code requires a handover, for this reason


class Agent:
    def __init__(
        self,
        engine: AsyncEngine,
        gateway: GatewayClient,
        retriever: Retriever,
        systems: Systems,
        tenants: dict[str, TenantConfig],
        settings: Settings,
        # The worker's workflows. None: approvals go to the support team, and conversations
        # aren't followed after the turn (no idle resolution, no ticket retries in the
        # background).
        workflows: Workflows | None = None,
    ):
        self._store = AgentStore(sessions(engine))
        self._policies = Policies(sessions(engine), tenants, settings.tenants_dir)
        self._stages = Stages(sessions(engine))
        self._actions = ActionExecutor(self._store, systems, tenants, self._policies, workflows)
        self._workflows = workflows
        self._gateway = gateway
        self._retriever = retriever
        self._systems = systems
        self._tenants = tenants
        self._settings = settings
        self._prompts: dict[tuple[str, str, int, str], Prompt] = {}
        # Each store's tools: SolveStar's own, or with the order tools from the store's MCP
        # server (mcp_tools.py).
        self._definitions = {}
        for tenant_id in tenants:
            store_tools = systems.order_tools(tenant_id)
            self._definitions[tenant_id] = (
                mcp_definitions(dict(store_tools.pins)) if store_tools else DEFINITIONS
            )

    async def handle_message(self, message: InboundMessage) -> AsyncIterator[AgentEvent]:
        """The agent's turn on a customer's message, in a conversation.turn span (DESIGN.md
        §16.1)."""
        attributes = {"tenant": message.tenant_id, "channel": message.channel}
        intent, outcome = "unknown", "incomplete"  # incomplete: the caller stopped reading
        used_tools = False
        started = time.monotonic()
        first_text: float | None = None
        with TRACER.start_as_current_span("conversation.turn", attributes=attributes) as span:
            try:
                async for event in self._turn(message):
                    match event:
                        case Triaged(triage=triage):
                            intent = triage.intent
                            span.set_attribute("intent", intent)
                        case TextDelta() if first_text is None:
                            first_text = time.monotonic()
                            _TURN_TTFT.record(_ms(first_text - started), attributes)
                        case ToolFinished(name=name, is_error=is_error, summary=summary):
                            used_tools = True
                            _TOOL_CALLS.add(1, {**attributes, "tool": name, "error": is_error})
                            if name in _VERIFICATION_TOOLS and not is_error:
                                kind = {"tool": name, "result": summary}
                                _VERIFICATIONS.add(1, {**attributes, **kind})
                        case Escalated(kind=kind):
                            _ESCALATIONS.add(1, {**attributes, "reason": kind})
                        case TurnDone(conversation_id=conversation_id, escalated=escalated):
                            outcome = "escalated" if escalated else "answered"
                            span.set_attribute("conversation_id", str(conversation_id))
                            span.set_attribute("outcome", outcome)
                    yield event
            except Exception:
                outcome = "error"
                raise
            finally:
                labels: dict[str, str | bool] = {
                    **attributes,
                    "intent": intent,
                    "outcome": outcome,
                    "used_tools": used_tools,
                }
                _TURNS.add(1, labels)
                _TURN_DURATION.record(_ms(time.monotonic() - started), labels)

    async def _turn(self, message: InboundMessage) -> AsyncIterator[AgentEvent]:
        tenant_id = message.tenant_id
        redacted = redact(message.text)  # from here on, only the redacted text is used
        text = redacted.text
        if tenant_id not in self._tenants:
            raise ValueError(f"Unknown tenant {tenant_id!r}")
        require_tenant(tenant_id)  # the caller works in the message's tenant
        conversation = await self._store.conversation(
            tenant_id, message.channel, message.conversation_ref
        )
        trace.get_current_span().set_attribute("stage", conversation.stage)
        if not message.recorded:  # an email was recorded when it arrived (email/routes.py)
            await self._store.add_message(conversation, "customer", text)
        if redacted.kinds and not message.recorded:
            notice = removed_notice(redacted.kinds, conversation.channel)
            await self._store.add_message(conversation, "assistant", notice)
            kinds = sorted(redacted.kinds)
            await self._store.audit(conversation, "system", "pii.removed", {"kinds": kinds})
            yield Notice(notice)
        if conversation.status == "resolved":
            await self._store.reopen(conversation)  # within the reopen window: back to the AI

        if conversation.status == "escalated":
            # A person has the conversation; the AI no longer answers (FLOWS.md §2).
            await self._forward_to_ticket(conversation, text)
            if conversation.stage == "shadow":  # the AI works it in the background
                await self._shadow(conversation.id)
            if conversation.assigned_to is not None:  # the person in the chat answers
                yield TurnDone(conversation.id, "", [], escalated=True)
                return
            await self._store.add_message(conversation, "assistant", ESCALATED_REPLY)
            yield TextDelta(ESCALATED_REPLY)
            yield TurnDone(conversation.id, ESCALATED_REPLY, [], escalated=True)
            return

        if message.wants_person:
            async for event in self._escalate_by_code(conversation, PERSON_REQUESTED):
                yield event
            return

        intent = conversation.intent
        reason = None
        try:
            triaged = await classify(
                self._gateway,
                await self._prompt("triage", tenant_id),
                tenant_id,
                conversation.id,
                await self._store.history(conversation.id),
            )
        except TriageError as exc:
            # Triage only routes; the resolution model can still answer without it.
            _log_call_failure("Triage", conversation.id, exc)
        else:
            await self._store.record_decision(
                conversation,
                "triage",
                (await self._prompt("triage", tenant_id)).version,
                triaged.call,
                triage=triaged.triage.model_dump(),
            )
            # "other" (thanks, greetings) does not replace a specific intent seen earlier.
            if triaged.triage.intent != "other" or conversation.intent is None:
                await self._store.set_intent(conversation, triaged.triage.intent)
                intent = triaged.triage.intent
            yield Triaged(triaged.triage)
            reason = escalation_reason(triaged.triage)

        # The intent's rollout stage (item 5.1): off and shadow send it to the team.
        stage = await self._stages.stage(tenant_id, intent)
        if stage != PRODUCTION:
            async for event in self._to_team(conversation, stage):
                yield event
            return
        if reason:
            async for event in self._escalate_by_code(conversation, reason):
                yield event
            return

        # What the customer was told since the model's last turn (an approval's outcome),
        # which its transcript can't hold as a turn of its own.
        told = [
            {"type": "text", "text": f"{OUTCOME_NOTICE} {message}"}
            for message in await self._store.outcomes_for_the_model(conversation.id)
        ]
        await self._store.append_transcript(
            conversation, "user", [*told, {"type": "text", "text": text}]
        )
        async for event in self._resolve(conversation):
            yield event
        if self._workflows is not None:
            await self._workflows.conversation_event(conversation.id, "message")

    async def _to_team(self, conversation: Conversation, stage: str) -> AsyncIterator[AgentEvent]:
        """Hands the conversation to the support team for its rollout stage, with nothing
        from the AI; in shadow, the AI then works it in the background."""
        reason = STAGE_REASONS[stage]
        await self._store.to_shadow(conversation, stage)
        await self._hand_over(conversation, "system", reason, reason)
        reply = TEAM_REPLIES[conversation.channel]
        await self._store.add_message(conversation, "assistant", reply)
        if stage == "shadow":
            await self._shadow(conversation.id)
        yield Escalated(reason, "rollout")
        yield TextDelta(reply)
        yield TurnDone(conversation.id, reply, [], escalated=True)

    async def _shadow(self, conversation_id: uuid.UUID) -> None:
        """The AI's shadow turns for the conversation's new messages: on the worker, one at a
        time; without it (the terminal chat, tests), here and now."""
        if self._workflows is not None:
            await self._workflows.shadow_event(conversation_id)
            return
        while (message_id := await self._store.next_shadowed(conversation_id)) is not None:
            await self.shadow_turn(conversation_id, message_id)

    async def next_shadowed(self, conversation_id: uuid.UUID) -> uuid.UUID | None:
        """The next customer message the AI hasn't worked in shadow (for the worker)."""
        return await self._store.next_shadowed(conversation_id)

    async def shadow_turn(self, conversation_id: uuid.UUID, message_id: uuid.UUID) -> None:
        """The AI's turn on a customer message in a shadowed conversation, in its twin
        (item 5.1): triage, retrieval, the order tools, and the resolution model, exactly as
        live, with the conversation as it really went (the customer's messages and the
        person's replies) as its context. Nothing is delivered: its reply and actions are
        recorded (shadow_messages, shadow_actions). Safe to retry."""
        conversation = await self._store.get(conversation_id)
        attributes = {"tenant": conversation.tenant_id, "channel": conversation.channel}
        with TRACER.start_as_current_span("conversation.shadow_turn", attributes=attributes):
            twin = await self._store.twin(conversation)
            await self._store.forget_unfinished_shadow_turn(conversation.id)
            history = _as_it_went(await self._store.history_until(conversation.id, message_id))
            reply, handed_over, reason = "", False, None
            if twin.status == "escalated":  # it handed over earlier: the team has it
                reply, handed_over, reason = ESCALATED_REPLY, True, ALREADY_WITH_THE_TEAM
            else:
                async for event in self._shadow_events(twin, history):
                    match event:
                        case Escalated(reason=why):
                            handed_over, reason = True, reason or why
                        case TurnDone(text=text):
                            reply = text
            await self._store.record_shadow_reply(
                conversation, message_id, reply, handed_over, reason, _trace_id()
            )
            outcome = "handed_over" if handed_over else "answered"
            intent = (await self._store.get(twin.id)).intent or "unknown"
            _SHADOW_TURNS.add(1, {**attributes, "intent": intent, "outcome": outcome})

    async def _shadow_events(
        self, twin: Conversation, history: list[tuple[str, str]]
    ) -> AsyncIterator[AgentEvent]:
        tenant_id = twin.tenant_id
        try:
            triaged = await classify(
                self._gateway, await self._prompt("triage", tenant_id), tenant_id, twin.id, history
            )
        except TriageError as exc:
            _log_call_failure("Shadow triage", twin.id, exc)
        else:
            await self._store.record_decision(
                twin,
                "triage",
                (await self._prompt("triage", tenant_id)).version,
                triaged.call,
                triage=triaged.triage.model_dump(),
            )
            if triaged.triage.intent != "other" or twin.intent is None:
                await self._store.set_intent(twin, triaged.triage.intent)
            reason = escalation_reason(triaged.triage)
            if reason:
                async for event in self._escalate_by_code(twin, reason):
                    yield event
                return
        await self._store.reset_transcript(twin, _transcript_of(history))
        async for event in self._resolve(twin):
            yield event

    async def _resolve(self, conversation: Conversation) -> AsyncIterator[AgentEvent]:
        tenant_id = conversation.tenant_id
        prompt = await self._prompt("resolution", tenant_id, conversation.channel)
        answer: list[str] = []
        tool_calls = 0
        failed_tool_steps = 0
        escalation: EscalateInput | None = None
        steps = 0  # model steps in this turn

        while True:
            steps += 1
            with TRACER.start_as_current_span("agent.step", attributes={"step": steps}) as span:
                if (
                    await self._store.cost(conversation.id)
                    >= self._settings.agent_conversation_budget_usd
                ):
                    async for event in self._escalate_by_code(
                        conversation, "The conversation reached its AI cost budget.", answer
                    ):
                        yield event
                    return

                builder = MessageBuilder()
                step = StepText()
                call: dict[str, Any] | None = None
                separate = bool(
                    _join(answer)
                )  # blank line between this step's text and earlier text
                request = self._request(
                    prompt, conversation.tenant_id, await self._store.transcript(conversation.id)
                )
                try:
                    async for model_event in self._gateway.stream(
                        RESOLUTION_ROUTE, tenant_id, request, conversation.id
                    ):
                        if model_event["type"] == "gateway.done":
                            call = model_event["call"]
                            continue
                        delta = step.add(builder.add(model_event) or "")
                        if delta:
                            if separate:
                                delta, separate = "\n\n" + delta, False
                            yield TextDelta(delta)
                except GatewayCallError as exc:
                    logger.warning("Resolution call failed for %s: %s", conversation.id, exc)
                    why = (
                        "The store's AI budget is used up for now."
                        if exc.kind == "budget_exceeded"
                        else "The AI service was unavailable."
                    )
                    async for event in self._escalate_by_code(
                        conversation, why, [*answer, _text(builder)]
                    ):
                        yield event
                    return
                if call is not None:
                    await self._store.record_decision(
                        conversation, "resolution", prompt.version, call
                    )

                if builder.stop_reason not in ("end_turn", "tool_use"):
                    # Refusal, max_tokens, or anything unexpected: the reply can't be trusted
                    # to be complete, so it is not added to the transcript.
                    async for event in self._escalate_by_code(
                        conversation,
                        f"The AI stopped without finishing ({builder.stop_reason}).",
                        [*answer, _text(builder)],
                    ):
                        yield event
                    return

                await self._store.append_transcript(conversation, "assistant", builder.content)
                tool_uses = [block for block in builder.content if block["type"] == "tool_use"]
                span.set_attribute("tools", [block["name"] for block in tool_uses])
                rest, note = step.finish(
                    calls_tools=builder.stop_reason == "tool_use" and bool(tool_uses)
                )
                if rest:
                    if separate:
                        rest, separate = "\n\n" + rest, False
                    yield TextDelta(rest)
                if note:
                    logger.info("Kept a note out of the reply in %s: %r", conversation.id, note)
                answer.append(without_note(_text(builder), note))
                if builder.stop_reason == "end_turn" or not tool_uses:
                    break

                tool_calls += len(tool_uses)
                if tool_calls > self._settings.agent_max_tool_calls_per_turn:
                    # Every tool use needs a result, or the transcript is invalid.
                    await self._store.append_transcript(
                        conversation,
                        "user",
                        [
                            _tool_result(block["id"], "Not run: tool call limit reached.", True)
                            for block in tool_uses
                        ],
                    )
                    async for event in self._escalate_by_code(
                        conversation, "The AI reached its tool call limit for one reply.", answer
                    ):
                        yield event
                    return

                for block in tool_uses:
                    yield ToolCalled(block["name"], block["input"])
                one_at_a_time = asyncio.Lock()
                outcomes = await asyncio.gather(
                    *(self._run_tool(conversation, block, one_at_a_time) for block in tool_uses)
                )
                for outcome in outcomes:
                    yield ToolFinished(outcome.name, outcome.is_error, outcome.summary)
                await self._store.append_transcript(
                    conversation, "user", [outcome.result for outcome in outcomes]
                )

                handed = next((o for o in outcomes if o.escalation), None)
                if handed and handed.escalation and escalation is None:
                    escalation = handed.escalation  # recorded, with its ticket, when it ran
                    by = "model" if handed.name == "escalate_to_human" else "action"
                    yield Escalated(escalation.reason, by)
                if escalation is not None:
                    continue  # let the model tell the customer

                failed_tool_steps = (
                    failed_tool_steps + 1 if all(o.is_error for o in outcomes) else 0
                )
                reason = next((o.code_escalation for o in outcomes if o.code_escalation), None)
                if reason is None and failed_tool_steps >= MAX_FAILED_TOOL_STEPS:
                    reason = "Repeated tool errors."
                if reason:
                    async for event in self._escalate_by_code(conversation, reason, answer):
                        yield event
                    return

        articles = await self._store.help_center_urls(tenant_id)
        labels = await self._store.action_links(conversation.id)
        reply = filter_links(_join(answer), articles | labels)
        if reply.removed:
            logger.warning("Removed links from an answer in %s: %s", conversation.id, reply.removed)
        await self._store.add_message(conversation, "assistant", reply.text)
        if _CODE_CLAIM.search(reply.text) and not await self._store.codes_sent(conversation.id):
            # Resolution v10 once told a customer it had sent a code without sending one. Seen
            # in the logs and the metric, not blocked: the reply has already been streamed.
            logger.warning("A reply says a code was sent, but none was in %s", conversation.id)
            _UNSENT_CODE_CLAIMS.add(1, {"tenant": tenant_id})
        citations = [url for url in reply.cited if url in articles]
        yield TurnDone(conversation.id, reply.text, citations, escalated=escalation is not None)

    async def _run_tool(
        self, conversation: Conversation, block: dict[str, Any], one_at_a_time: asyncio.Lock
    ) -> _ToolOutcome:
        """Runs one tool call. Verification tools read an attempt count and then update it,
        and actions read the order and then change it, so they run one at a time: parallel
        calls would all see the same count or the same order."""
        if block["name"] in IDENTITY_TOOLS | ACTION_TOOLS:
            async with one_at_a_time:
                return await self._call_tool(conversation, block)
        return await self._call_tool(conversation, block)

    async def _call_tool(self, conversation: Conversation, block: dict[str, Any]) -> _ToolOutcome:
        name = block["name"]
        model = INPUTS.get(name)
        if model is None or not self._tenants[conversation.tenant_id].agent.allows(name):
            return _failed(block, f"Unknown tool {name!r}.")
        try:
            args = model.model_validate(block["input"])
        except ValidationError as exc:
            problems = "; ".join(
                f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()
            )
            return _failed(block, f"Invalid input: {problems}")

        match args:
            case SearchInput(query=query):
                try:
                    result = await self._retriever.search(
                        conversation.tenant_id, query, conversation_id=conversation.id
                    )
                except SQLAlchemyError:
                    logger.exception("Knowledge-base search failed")
                    return _failed(block, "The help center search is unavailable right now.")
                summary = f"{len(result.hits)} results"
                if result.degraded:
                    summary += f" (degraded: {', '.join(result.degraded)})"
                return _ToolOutcome(
                    name, _tool_result(block["id"], search_result_content(result)), False, summary
                )
            case VerifyOrderInput(order_id=order_id, email=email):
                return await self._verify_order(
                    conversation, block, normalize_order_id(order_id), normalize_email(email)
                )
            case OrderInput(order_id=order_id):
                return await self._order_tool(conversation, block, normalize_order_id(order_id))
            case SendCodeInput(email=email):
                return await self._send_code(conversation, block, normalize_email(email))
            case CheckCodeInput(code=code):
                return await self._check_code(conversation, block, code)
            case ListOrdersInput():
                return await self._list_orders(conversation, block)
            case CancelInput() | AddressInput() | ReturnInput() | RefundInput():
                return await self._action(conversation, block, args)
            case EscalateInput(reason=reason, summary=summary):
                reply_to = await self._hand_over(conversation, "ai", reason, summary)
                content = (
                    "Done: the conversation is now with the support team, who will reply to the "
                    "customer by email. Tell the customer, briefly."
                    if reply_to
                    else "Done: the conversation is now with the support team. Tell the customer "
                    "briefly, and ask for the email address the team should reply to."
                )
                return _ToolOutcome(
                    name, _tool_result(block["id"], content), False, "handed over", escalation=args
                )
        return _failed(block, f"Tool {name!r} is not available.")

    async def _verify_order(
        self, conversation: Conversation, block: dict[str, Any], order_id: str, email: str
    ) -> _ToolOutcome:
        """Order-level verification (DESIGN.md §14.2). "No such order" and "wrong email" get
        the same answer, so the chat cannot be used to find valid order numbers. By email,
        the email must also be the address the customer is writing from, and that sender
        must have passed SPF and DKIM; if not, that's said before the order is looked at,
        so the answer says nothing about the order and isn't a failed attempt."""
        name = block["name"]
        if conversation.channel == "email":
            refused = await self._sender_refused(conversation, email)
            if refused:
                return _ToolOutcome(name, _tool_result(block["id"], refused), False, "sender")
        failures = await self._store.verification_failures(conversation.id)
        if failures >= MAX_VERIFICATION_FAILURES:
            content = "Not verified: too many failed attempts in this conversation."
            return _ToolOutcome(
                name, _tool_result(block["id"], content), False, "locked", None, VERIFICATION_LOCKED
            )
        # Also per order, across conversations: a new chat must not mean three new guesses.
        if (
            await self._store.order_verification_failures(
                conversation.tenant_id, order_id, ORDER_VERIFICATION_WINDOW
            )
            >= MAX_ORDER_VERIFICATION_FAILURES
        ):
            content = "Not verified: too many failed attempts for this order."
            return _ToolOutcome(
                name, _tool_result(block["id"], content), False, "locked", None, ORDER_LOCKED
            )
        commerce = self._systems.commerce(conversation.tenant_id)
        try:
            order = await commerce.get_order(order_id)
            customer = await commerce.get_customer(order.customer_id) if order else None
        except UpstreamError:
            logger.warning("Order verification failed upstream", exc_info=True)
            return _failed(block, ORDER_SYSTEM_DOWN)

        if customer is not None and normalize_email(customer.email) == email:
            await self._store.record_verification(conversation, order_id, customer.id, email)
            content = (
                f"Verified: the customer placed order {order_id}. You can now use get_order "
                "and get_shipment_tracking for this order."
            )
            return _ToolOutcome(name, _tool_result(block["id"], content), False, "verified")

        await self._store.audit(
            conversation, "system", "verification.failed", {"order_id": order_id}
        )
        left = MAX_VERIFICATION_FAILURES - failures - 1
        if left > 0:
            content = (
                "Not verified: the order number and email address don't match our records. Ask "
                "the customer to check both, without saying which one is wrong. "
                f"Attempts left: {left}."
            )
            return _ToolOutcome(name, _tool_result(block["id"], content), False, "not verified")
        content = "Not verified, and no attempts are left."
        return _ToolOutcome(
            name,
            _tool_result(block["id"], content),
            False,
            "not verified",
            None,
            VERIFICATION_LOCKED,
        )

    async def _send_code(
        self, conversation: Conversation, block: dict[str, Any], email: str
    ) -> _ToolOutcome:
        """Account-level verification, step 1 (DESIGN.md §14.2): a one-time code, delivered
        by the store's own email system to the address on file. The model gets the same
        answer whether or not the email is on an account, so the chat cannot be used to find
        out who has one."""
        name = block["name"]
        notifications = self._systems.notifications(conversation.tenant_id)
        if notifications is None:
            return _failed(block, "One-time codes are not available for this store.")
        if (
            await self._store.codes_sent(conversation.id) >= MAX_CODES_PER_CONVERSATION
            or await self._store.codes_sent_to(
                conversation.tenant_id, email, CODES_PER_ADDRESS_WINDOW
            )
            >= MAX_CODES_PER_ADDRESS
        ):
            return _ToolOutcome(name, _tool_result(block["id"], TOO_MANY_CODES), False, "limit")
        try:
            customer = await self._systems.commerce(conversation.tenant_id).find_customer_by_email(
                email
            )
        except UpstreamError:
            logger.warning("Customer lookup failed upstream", exc_info=True)
            return _failed(block, ORDER_SYSTEM_DOWN)

        code, verification_id = new_code(), uuid.uuid4()
        expires_at = datetime.now(UTC) + CODE_LIFETIME
        if conversation.shadow_of is not None:
            return await self._shadow_code(
                conversation, block, email, customer.id if customer else None, verification_id
            )
        if customer is not None:
            try:
                await notifications.send_verification_code(customer.id, code, expires_at)
            except UpstreamError:
                logger.warning("Sending a one-time code failed upstream", exc_info=True)
                return _failed(block, "The code could not be sent right now. Try again shortly.")
        await self._store.add_code(
            conversation,
            verification_id,
            email,
            customer.id if customer else None,
            code_hash(verification_id, code),
            expires_at,
        )
        return _ToolOutcome(name, _tool_result(block["id"], CODE_SENT), False, "sent")

    async def _shadow_code(
        self,
        conversation: Conversation,
        block: dict[str, Any],
        email: str,
        customer_id: str | None,
        verification_id: uuid.UUID,
    ) -> _ToolOutcome:
        """In shadow mode (a twin), the code is recorded, never sent, and the customer can't
        enter it; so an address on an account counts as verified at once, as if they had,
        and the AI's would-be actions are judged as they would be once the customer verified
        (item 5.1). An address on no account verifies nothing, as live."""
        await self._store.add_code(
            conversation,
            verification_id,
            email,
            customer_id,
            code_hash(verification_id, new_code()),
            datetime.now(UTC) + CODE_LIFETIME,
        )
        verification = await self._store.latest_code(conversation.id)
        if customer_id is None or verification is None:
            return _ToolOutcome(block["name"], _tool_result(block["id"], CODE_SENT), False, "sent")
        await self._store.code_verified(conversation, verification, customer_id)
        return _ToolOutcome(
            block["name"], _tool_result(block["id"], ACCOUNT_VERIFIED), False, "verified (shadow)"
        )

    async def _check_code(
        self, conversation: Conversation, block: dict[str, Any], code: str
    ) -> _ToolOutcome:
        """Account-level verification, step 2: the latest code sent in this conversation,
        with a limited number of attempts."""
        name = block["name"]
        verification = await self._store.latest_code(conversation.id)
        if verification is None:
            return _failed(block, "No code has been sent in this conversation.")
        if verification.status == "verified":
            content = "The customer's account is already verified."
            return _ToolOutcome(name, _tool_result(block["id"], content), False, "verified")
        if verification.status != "pending" or verification.expires_at <= datetime.now(UTC):
            await self._store.code_expired(verification)
            content = "Not verified: the code has expired. Offer to send a new one."
            return _ToolOutcome(name, _tool_result(block["id"], content), False, "expired")
        digits = normalize_code(code)
        if digits is None:
            return _failed(block, "A code is 6 digits. Ask the customer to check it.")

        customer_id = verification.external_customer_id
        if customer_id is not None and code_matches(
            verification.id, digits, verification.code_hash
        ):
            await self._store.code_verified(conversation, verification, customer_id)
            return _ToolOutcome(
                name, _tool_result(block["id"], ACCOUNT_VERIFIED), False, "verified"
            )

        left = MAX_CODE_ATTEMPTS - verification.attempts - 1
        if left > 0:
            await self._store.code_failed(conversation, verification, "pending")
            content = (
                "Not verified: the code doesn't match. Ask the customer to check it. "
                f"Attempts left: {left}."
            )
            return _ToolOutcome(name, _tool_result(block["id"], content), False, "not verified")
        await self._store.code_failed(conversation, verification, "locked")
        content = "Not verified, and no attempts are left."
        return _ToolOutcome(
            name, _tool_result(block["id"], content), False, "locked", None, CODE_LOCKED
        )

    async def _action(
        self,
        conversation: Conversation,
        block: dict[str, Any],
        args: CancelInput | AddressInput | ReturnInput | RefundInput,
    ) -> _ToolOutcome:
        name = block["name"]
        outcome = await self._actions.run(conversation, name, args)
        if outcome.handoff is None:
            result = _tool_result(block["id"], outcome.content, outcome.is_error)
            return _ToolOutcome(name, result, outcome.is_error, outcome.summary)
        handoff = EscalateInput(reason=outcome.handoff.reason, summary=outcome.handoff.summary)
        reply_to = await self._hand_over(conversation, "system", handoff.reason, handoff.summary)
        content = outcome.content + (
            " They will reply to the customer by email. Tell the customer, briefly, without "
            "saying it's done."
            if reply_to
            else " Tell the customer, briefly, without saying it's done, and ask for the email "
            "address the team should reply to."
        )
        return _ToolOutcome(
            name, _tool_result(block["id"], content), False, outcome.summary, escalation=handoff
        )

    async def _list_orders(self, conversation: Conversation, block: dict[str, Any]) -> _ToolOutcome:
        customer_id = await self._store.account_customer_id(conversation.id)
        if customer_id is None:
            return _failed(block, NOT_ACCOUNT_VERIFIED)
        store_tools = self._systems.order_tools(conversation.tenant_id)
        if store_tools is not None:
            return await self._served(store_tools, block, {"customer_id": customer_id})
        try:
            orders = await self._systems.commerce(conversation.tenant_id).list_orders(
                customer_id, RECENT_ORDERS
            )
        except UpstreamError:
            logger.warning("Order list failed upstream", exc_info=True)
            return _failed(block, ORDER_SYSTEM_DOWN)
        content = json.dumps(recent_orders_view(orders, datetime.now(UTC)), ensure_ascii=False)
        return _ToolOutcome(
            block["name"], _tool_result(block["id"], content), False, f"{len(orders)} orders"
        )

    async def _order_tool(
        self, conversation: Conversation, block: dict[str, Any], order_id: str
    ) -> _ToolOutcome:
        """get_order and get_shipment_tracking: only for an order verified in this
        conversation, or one of the verified account's orders, whatever the model says."""
        verified = await self._store.is_verified(conversation.id, order_id)
        account = None if verified else await self._store.account_customer_id(conversation.id)
        if not verified and account is None:
            return _failed(block, NOT_VERIFIED)
        store_tools = self._systems.order_tools(conversation.tenant_id)
        if store_tools is not None and verified:
            return await self._served(store_tools, block, {"order_id": order_id})
        try:
            order = await self._systems.commerce(conversation.tenant_id).get_order(order_id)
        except UpstreamError:
            logger.warning("Order lookup failed upstream", exc_info=True)
            return _failed(block, ORDER_SYSTEM_DOWN)
        if not verified and (order is None or order.customer_id != account):
            return _failed(block, NOT_VERIFIED)
        if order is None:
            return _failed(block, f"Order {order_id} was not found.")
        if store_tools is not None:  # the account's own order, checked with the store's API
            return await self._served(store_tools, block, {"order_id": order_id})
        if block["name"] == "get_order":
            view = order_view(order, datetime.now(UTC))
        else:
            view = tracking_view(order, datetime.now(UTC))
        content = json.dumps(view, ensure_ascii=False)
        return _ToolOutcome(
            block["name"], _tool_result(block["id"], content), False, f"{order.id}: {order.status}"
        )

    async def _served(
        self, store_tools: McpTools, block: dict[str, Any], arguments: dict[str, Any]
    ) -> _ToolOutcome:
        """A read tool on the store's MCP server, once SolveStar's checks have passed: its
        result, checked against the reviewed copy, is what the model reads."""
        try:
            result = await store_tools.call(block["name"], arguments)
        except ToolRefused as exc:
            if exc.code == "order_not_found":
                return _failed(block, f"Order {arguments.get('order_id')} was not found.")
            return _failed(block, f"The store refused: {exc.message}")
        except UpstreamError:
            logger.warning("%s failed on the store's MCP server", block["name"], exc_info=True)
            return _failed(block, ORDER_SYSTEM_DOWN)
        content = json.dumps(result, ensure_ascii=False)
        if "orders" in result:
            summary = f"{len(result['orders'])} orders"
        else:
            status = result.get("status", result.get("order_status"))
            summary = f"{result.get('order_id')}: {status}"
        return _ToolOutcome(block["name"], _tool_result(block["id"], content), False, summary)

    async def _escalate_by_code(
        self, conversation: Conversation, reason: str, answer: list[str] | None = None
    ) -> AsyncIterator[AgentEvent]:
        """Hand over to a person for a reason code detected, with a handoff summary (in
        shadow mode, a twin, only recorded)."""
        if conversation.shadow_of is None:
            summary = await self._handoff_summary(conversation, reason)
        else:
            summary = reason
        email = await self._hand_over(conversation, "system", reason, summary)
        yield Escalated(reason, _CODE_REASONS.get(reason, "system"))
        handoff = " ".join(
            part
            for part in (
                handoff_lead(reason, conversation.channel),
                HANDOFF_REPLY,
                REPLY_BY_EMAIL if email else ASK_FOR_EMAIL,
            )
            if part
        )
        earlier = _join(answer or [])
        yield TextDelta(("\n\n" if earlier else "") + handoff)
        reply = filter_links(
            _join([earlier, handoff]),
            await self._store.help_center_urls(conversation.tenant_id),
        )
        await self._store.add_message(conversation, "assistant", reply.text)
        yield TurnDone(conversation.id, reply.text, reply.cited, escalated=True)

    async def hand_over(
        self, conversation: Conversation, actor: str, reason: str, summary: str
    ) -> str | None:
        """Hands the conversation to the support team (for the worker's workflows)."""
        return await self._hand_over(conversation, actor, reason, summary)

    async def execute_approved(
        self, action: Action, conversation: Conversation, approved_by: str
    ) -> dict[str, Any]:
        """Makes an approved change once (for the worker's ApprovalWorkflow)."""
        return await self._actions.execute_approved(action, conversation, approved_by)

    async def _hand_over(
        self, conversation: Conversation, actor: str, reason: str, summary: str
    ) -> str | None:
        """Record the escalation and open a helpdesk ticket. Returns the email address the
        team will reply to, if the customer is known. In shadow mode (a twin), only recorded:
        no ticket, nothing followed."""
        await self._store.escalate(conversation, actor, reason, summary)
        if conversation.shadow_of is not None:
            return None
        email = await self._customer_email(conversation)
        await self._open_ticket(conversation, reason, summary, email)
        if self._workflows is not None:  # follows the ticket, and retries it if it failed
            await self._workflows.conversation_event(conversation.id, "escalated")
        return email

    async def ensure_ticket(self, conversation_id: uuid.UUID) -> str | None:
        """The escalated conversation's ticket, created if the handoff couldn't (for the
        worker's ConversationWorkflow). None without a helpdesk; raises UpstreamError."""
        conversation = await self._store.get(conversation_id)
        if (
            conversation.helpdesk_ticket_id
            or self._systems.helpdesk(conversation.tenant_id) is None
        ):
            return conversation.helpdesk_ticket_id
        audit = await self._store.escalation(conversation.id)
        await self._create_ticket(
            conversation,
            audit.get("reason", "Escalated"),
            audit.get("summary", ""),
            await self._customer_email(conversation),
        )
        return (await self._store.get(conversation_id)).helpdesk_ticket_id

    async def file_resolved(self, conversation: Conversation, reason: str) -> None:
        """Records a conversation the AI resolved in the helpdesk, as a solved ticket tagged
        ai_resolved (one ticket per conversation: solved again if it was reopened). Raises
        UpstreamError."""
        helpdesk = self._systems.helpdesk(conversation.tenant_id)
        if helpdesk is None:
            return
        if conversation.helpdesk_ticket_id is None:
            await self._create_ticket(
                conversation,
                reason,
                "Resolved by the AI.",
                await self._customer_email(conversation),
                tags=["ai_resolved"],
            )
            conversation = await self._store.get(conversation.id)
        else:
            await helpdesk.add_comment(
                conversation.helpdesk_ticket_id,
                f"Resolved again by the AI: {reason}\n\n{await self._transcript(conversation)}",
                "solvestar",
            )
        assert conversation.helpdesk_ticket_id is not None
        await helpdesk.set_status(conversation.helpdesk_ticket_id, "solved")

    async def _open_ticket(
        self, conversation: Conversation, reason: str, summary: str, email: str | None
    ) -> None:
        try:
            await self._create_ticket(conversation, reason, summary, email)
        except UpstreamError as exc:
            logger.warning("Ticket creation failed for %s: %s", conversation.id, exc)
            await self._store.audit(conversation, "system", "ticket.failed", {"error": str(exc)})

    async def _create_ticket(
        self,
        conversation: Conversation,
        reason: str,
        summary: str,
        email: str | None,
        tags: list[str] | None = None,
    ) -> None:
        """The conversation's ticket: created, or, if the AI resolved the conversation
        before (its ticket is solved), opened again with the handoff. Raises UpstreamError."""
        helpdesk = self._systems.helpdesk(conversation.tenant_id)
        if helpdesk is None:
            return
        current = await self._store.get(conversation.id)
        intent = current.intent
        transcript = await self._transcript(conversation)
        if current.helpdesk_ticket_id is not None:
            await helpdesk.add_comment(
                current.helpdesk_ticket_id,
                f"{summary}\n\nReason for the handoff: {reason}\n\nConversation:\n\n{transcript}",
                "solvestar",
            )
            await helpdesk.set_status(current.helpdesk_ticket_id, "open")
            return
        if tags is None:  # a handoff
            body = f"{summary}\n\nReason for the handoff: {reason}\n\nConversation:\n\n{transcript}"
            tags = ["ai_escalated"]
        else:
            body = f"{summary}\n\n{reason}\n\nConversation:\n\n{transcript}"
        subject = f"{(intent or 'support request').replace('_', ' ').capitalize()}: {reason}"
        tags = ["solvestar", *tags, *([f"intent:{intent}"] if intent else [])]
        ticket_id = await helpdesk.create_ticket(
            subject[:150], body, tags, email, idempotency_key=f"solvestar-{conversation.id}"
        )
        await self._store.set_ticket(conversation, ticket_id)

    async def _transcript(self, conversation: Conversation) -> str:
        return "\n\n".join(
            f"{_SPEAKERS.get(role, role)}: {body}"
            for role, body in await self._store.history(conversation.id)
        )

    async def _forward_to_ticket(self, conversation: Conversation, text: str) -> None:
        """A message after the handoff goes to the ticket; if the ticket could not be
        created at the handoff, this retries it (the new message is in its transcript)."""
        helpdesk = self._systems.helpdesk(conversation.tenant_id)
        if helpdesk is None:
            return
        if conversation.helpdesk_ticket_id is None:
            audit = await self._store.escalation(conversation.id)
            await self._open_ticket(
                conversation,
                audit.get("reason", "Escalated"),
                audit.get("summary", ""),
                await self._customer_email(conversation),
            )
            return
        try:
            await helpdesk.add_comment(conversation.helpdesk_ticket_id, text, "customer")
        except UpstreamError as exc:
            logger.warning("Adding to ticket failed for %s: %s", conversation.id, exc)
            await self._store.audit(conversation, "system", "ticket.failed", {"error": str(exc)})

    async def _sender_refused(self, conversation: Conversation, email: str) -> str | None:
        """Why the email channel can't verify an order with this email, if it can't."""
        latest = await self._store.latest_inbound_email(conversation.id)
        if latest is None or not latest.authenticated:
            return SENDER_NOT_AUTHENTICATED
        if normalize_email(latest.sender["address"]) != email:
            return SENDER_NOT_THE_EMAIL
        return None

    async def _customer_email(self, conversation: Conversation) -> str | None:
        """The email on file for the customer verified in this conversation, if any; in an
        email conversation, otherwise the address they wrote from."""
        customer_id = await self._store.customer_id(conversation.id)
        if customer_id is None:
            if conversation.channel != "email":
                return None
            latest = await self._store.latest_inbound_email(conversation.id)
            return latest.sender["address"] if latest else None
        try:
            customer = await self._systems.commerce(conversation.tenant_id).get_customer(
                customer_id
            )
        except UpstreamError:
            logger.warning("Customer lookup failed upstream", exc_info=True)
            return None
        return customer.email if customer else None

    async def _handoff_summary(self, conversation: Conversation, reason: str) -> str:
        prompt = await self._prompt("handoff_summary", conversation.tenant_id)
        history = await self._store.history(conversation.id)
        request = {
            "system": [{"type": "text", "text": prompt.text}],
            "messages": [
                {
                    "role": "user",
                    "content": (
                        f"{render_conversation(history)}\n\nReason for the handoff: {reason}"
                    ),
                }
            ],
        }
        try:
            response = await self._gateway.generate(
                HANDOFF_ROUTE, conversation.tenant_id, request, conversation.id
            )
        except GatewayCallError as exc:
            _log_call_failure("Handoff summary", conversation.id, exc)
            return (
                f"Reason: {reason}\n(No AI summary: the summary call failed. See the transcript.)"
            )
        call = {key: value for key, value in response.items() if key != "message"}
        await self._store.record_decision(conversation, "handoff_summary", prompt.version, call)
        text = _text_blocks(response["message"]["content"])
        return text or f"Reason: {reason}\n(No AI summary. See the transcript.)"

    def _request(
        self, prompt: Prompt, tenant_id: str, transcript: list[dict[str, Any]]
    ) -> dict[str, Any]:
        # Tools and the system prompt never change within a conversation, and the
        # transcript is only appended to, so each call reuses the previous call's cache.
        agent = self._tenants[tenant_id].agent
        return {
            "system": [
                {"type": "text", "text": prompt.text, "cache_control": {"type": "ephemeral"}}
            ],
            "tools": [tool for tool in self._definitions[tenant_id] if agent.allows(tool["name"])],
            "thinking": {"type": "adaptive"},
            "cache_control": {"type": "ephemeral"},
            "messages": transcript,
        }

    async def _prompt(self, name: str, tenant_id: str, channel: str = "chat") -> Prompt:
        """Rendered once per policy version and channel: a new version in the console shows
        in the next turn's prompt."""
        policy = await self._policies.current(tenant_id)
        key = (name, tenant_id, policy.version, channel)
        if key not in self._prompts:
            self._prompts[key] = load_prompt(
                self._settings.prompts_dir,
                name,
                self._tenants[tenant_id],
                policy,
                self._settings.prompt_overrides.get(name),
                channel,
            )
        return self._prompts[key]


_SPEAKERS = {"customer": "Customer", "assistant": "Assistant", "system": "Notice"}
_REMOVED = {"card": "a card number", "id": "an ID number", "password": "a password"}


def removed_notice(kinds: frozenset[Kind], channel: str) -> str:
    """ "…I removed a card number and a password from your message…" """
    names = [_REMOVED[kind] for kind in ("card", "id", "password") if kind in kinds]
    removed = names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"
    return (
        f"For your security, I removed {removed} from your message. Please don't share card "
        f"numbers, passwords, or ID numbers {HERE[channel]}."
    )


def _as_it_went(history: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """A shadowed conversation as the customer saw it: their messages, and the support
    team's replies as the assistant's; the fixed acknowledgements and notices left out."""
    roles = {"customer": "customer", "agent": "assistant"}
    return [(roles[role], body) for role, body in history if role in roles]


def _transcript_of(history: list[tuple[str, str]]) -> list[dict[str, Any]]:
    """The model transcript for a shadow turn: alternating turns (a speaker's consecutive
    messages joined), starting and ending with the customer."""
    turns: list[dict[str, Any]] = []
    for role, body in history:
        speaker = "user" if role == "customer" else "assistant"
        if not turns and speaker == "assistant":
            continue
        if turns and turns[-1]["role"] == speaker:
            turns[-1]["content"][0]["text"] += f"\n\n{body}"
        else:
            turns.append({"role": speaker, "content": [{"type": "text", "text": body}]})
    return turns


def _trace_id() -> str | None:
    context = trace.get_current_span().get_span_context()
    return format(context.trace_id, "032x") if context.is_valid else None


def handoff_lead(reason: str, channel: str) -> str | None:
    lead = HANDOFF_LEADS.get(reason)
    return lead.format(here=HERE[channel]) if lead else None


def _tool_result(tool_use_id: str, content: str, is_error: bool = False) -> dict[str, Any]:
    result: dict[str, Any] = {"type": "tool_result", "tool_use_id": tool_use_id, "content": content}
    if is_error:
        result["is_error"] = True
    return result


def _failed(block: dict[str, Any], message: str) -> _ToolOutcome:
    return _ToolOutcome(block["name"], _tool_result(block["id"], message, True), True, message)


def _text_blocks(content: list[dict[str, Any]]) -> str:
    return "".join(block["text"] for block in content if block["type"] == "text").strip()


def _text(builder: MessageBuilder) -> str:
    return _text_blocks(builder.content)


def _join(parts: list[str]) -> str:
    return "\n\n".join(part for part in parts if part)


def _log_call_failure(what: str, conversation_id: uuid.UUID, exc: Exception) -> None:
    """A used-up budget is the tenant's limit working, not a fault: one line. Anything else
    is logged with its traceback."""
    cause = exc.__cause__ if isinstance(exc, TriageError) else exc
    if isinstance(cause, GatewayCallError) and cause.kind == "budget_exceeded":
        logger.warning("%s skipped for %s: %s", what, conversation_id, cause)
    else:
        logger.warning("%s failed for %s", what, conversation_id, exc_info=exc)


def _ms(seconds: float) -> int:
    return round(seconds * 1000)
