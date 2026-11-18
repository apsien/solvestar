"""The support agent: triage, then the resolution tool-use loop (DESIGN.md §5, ADR-001).

`Agent.handle_message` takes one customer message and yields events as the turn
progresses (triage result, text deltas, tool calls, escalation, done), so a channel can
stream them (item 1.6) and the terminal chat can print them.

A turn:
1. Record the message. If the conversation is already with a person, acknowledge only.
2. Triage it on the fast model; some messages go straight to a person.
3. Resolution loop on the stronger model: stream its reply; run the tools it calls
   (concurrently) and send the results back, until it answers. Each step is persisted.
4. Keep only links to the tenant's help center, record the answer, and finish.

Code enforces the limits the model cannot override: tool calls per turn, the
conversation's cost budget, repeated tool errors, and stop reasons other than a finished
answer or a tool call. Each of them hands the conversation to a person with an
AI-written summary (a template if that call fails too). Creating a helpdesk ticket for the
handoff arrives in part B of item 1.5; the console where people take over, in item 2.6.
"""

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from solvestar_api.agent.citations import filter_links
from solvestar_api.agent.prompts import Prompt, load_prompt
from solvestar_api.agent.store import AgentStore
from solvestar_api.agent.streaming import MessageBuilder
from solvestar_api.agent.tools import (
    DEFINITIONS,
    INPUTS,
    EscalateInput,
    SearchInput,
    search_result_content,
)
from solvestar_api.agent.triage import (
    Triage,
    TriageError,
    classify,
    escalation_reason,
    render_conversation,
)
from solvestar_api.gateway import GatewayCallError, GatewayClient
from solvestar_api.retrieval.search import Retriever
from solvestar_api.settings import Settings
from solvestar_api.tenants.config import TenantConfig
from solvestar_db.models import Conversation

logger = logging.getLogger(__name__)

RESOLUTION_ROUTE = "resolution"
HANDOFF_ROUTE = "handoff_summary"
MAX_FAILED_TOOL_STEPS = 2  # consecutive steps whose tool calls all failed

HANDOFF_REPLY = (
    "I've passed this to our support team, along with a summary of our conversation, so you "
    "won't need to repeat yourself. A member of the team will follow up with you."
)
ESCALATED_REPLY = (
    "Thanks, I've added your message for our support team, who will follow up with you."
)


@dataclass(frozen=True)
class Triaged:
    triage: Triage


@dataclass(frozen=True)
class TextDelta:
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


@dataclass(frozen=True)
class TurnDone:
    conversation_id: uuid.UUID
    text: str  # the answer as recorded: only help-center links kept
    citations: list[str]
    escalated: bool


AgentEvent = Triaged | TextDelta | ToolCalled | ToolFinished | Escalated | TurnDone


@dataclass(frozen=True)
class _ToolOutcome:
    name: str
    result: dict[str, Any]  # the tool_result block
    is_error: bool
    summary: str
    escalation: EscalateInput | None = None


class Agent:
    def __init__(
        self,
        engine: AsyncEngine,
        gateway: GatewayClient,
        retriever: Retriever,
        tenants: dict[str, TenantConfig],
        settings: Settings,
    ):
        self._store = AgentStore(async_sessionmaker(engine, expire_on_commit=False))
        self._gateway = gateway
        self._retriever = retriever
        self._tenants = tenants
        self._settings = settings
        self._prompts: dict[tuple[str, str], Prompt] = {}

    async def handle_message(
        self, tenant_id: str, channel: str, external_ref: str, text: str
    ) -> AsyncIterator[AgentEvent]:
        if tenant_id not in self._tenants:
            raise ValueError(f"Unknown tenant {tenant_id!r}")
        conversation = await self._store.conversation(tenant_id, channel, external_ref)
        await self._store.add_message(conversation, "customer", text)

        if conversation.status == "escalated":
            # A person has the conversation; the AI no longer answers (FLOWS.md §2).
            await self._store.add_message(conversation, "assistant", ESCALATED_REPLY)
            yield TextDelta(ESCALATED_REPLY)
            yield TurnDone(conversation.id, ESCALATED_REPLY, [], escalated=True)
            return

        try:
            triaged = await classify(
                self._gateway,
                self._prompt("triage", tenant_id),
                tenant_id,
                conversation.id,
                await self._store.history(conversation.id),
            )
        except TriageError:
            # Triage only routes; the resolution model can still answer without it.
            logger.warning("Triage failed for conversation %s", conversation.id, exc_info=True)
        else:
            await self._store.record_decision(
                conversation,
                "triage",
                self._prompt("triage", tenant_id).version,
                triaged.call,
                triage=triaged.triage.model_dump(),
            )
            # "other" (thanks, greetings) does not replace a specific intent seen earlier.
            if triaged.triage.intent != "other" or conversation.intent is None:
                await self._store.set_intent(conversation, triaged.triage.intent)
            yield Triaged(triaged.triage)
            reason = escalation_reason(triaged.triage)
            if reason:
                async for event in self._escalate_by_code(conversation, reason):
                    yield event
                return

        await self._store.append_transcript(conversation, "user", [{"type": "text", "text": text}])
        async for event in self._resolve(conversation):
            yield event

    async def _resolve(self, conversation: Conversation) -> AsyncIterator[AgentEvent]:
        tenant_id = conversation.tenant_id
        prompt = self._prompt("resolution", tenant_id)
        answer: list[str] = []
        tool_calls = 0
        failed_tool_steps = 0
        escalation: EscalateInput | None = None

        while True:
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
            call: dict[str, Any] | None = None
            separate = bool(_join(answer))  # blank line between this step's text and earlier text
            request = self._request(prompt, await self._store.transcript(conversation.id))
            try:
                async for model_event in self._gateway.stream(
                    RESOLUTION_ROUTE, tenant_id, request, conversation.id
                ):
                    if model_event["type"] == "gateway.done":
                        call = model_event["call"]
                        continue
                    delta = builder.add(model_event)
                    if delta:
                        if separate:
                            delta, separate = "\n\n" + delta, False
                        yield TextDelta(delta)
            except GatewayCallError as exc:
                logger.warning("Resolution call failed for %s: %s", conversation.id, exc)
                async for event in self._escalate_by_code(
                    conversation, "The AI service was unavailable.", [*answer, _text(builder)]
                ):
                    yield event
                return
            if call is not None:
                await self._store.record_decision(conversation, "resolution", prompt.version, call)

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
            answer.append(_text(builder))
            tool_uses = [block for block in builder.content if block["type"] == "tool_use"]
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
            outcomes = await asyncio.gather(
                *(self._run_tool(conversation, block) for block in tool_uses)
            )
            for outcome in outcomes:
                yield ToolFinished(outcome.name, outcome.is_error, outcome.summary)
            await self._store.append_transcript(
                conversation, "user", [outcome.result for outcome in outcomes]
            )

            requested = next((o.escalation for o in outcomes if o.escalation), None)
            if requested and escalation is None:
                escalation = requested
                await self._store.escalate(conversation, "ai", requested.reason, requested.summary)
                yield Escalated(requested.reason)

            failed_tool_steps = failed_tool_steps + 1 if all(o.is_error for o in outcomes) else 0
            if failed_tool_steps >= MAX_FAILED_TOOL_STEPS and escalation is None:
                async for event in self._escalate_by_code(
                    conversation, "Repeated tool errors.", answer
                ):
                    yield event
                return

        reply = filter_links(_join(answer), await self._store.help_center_urls(tenant_id))
        if reply.removed:
            logger.warning("Removed links from an answer in %s: %s", conversation.id, reply.removed)
        await self._store.add_message(conversation, "assistant", reply.text)
        yield TurnDone(conversation.id, reply.text, reply.cited, escalated=escalation is not None)

    async def _run_tool(self, conversation: Conversation, block: dict[str, Any]) -> _ToolOutcome:
        name = block["name"]
        model = INPUTS.get(name)
        if model is None:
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
            case EscalateInput():
                content = (
                    "Done: the conversation is now with the support team, who will follow up "
                    "with the customer. Tell the customer, briefly."
                )
                return _ToolOutcome(
                    name, _tool_result(block["id"], content), False, "handed over", escalation=args
                )
        return _failed(block, f"Tool {name!r} is not available.")

    async def _escalate_by_code(
        self, conversation: Conversation, reason: str, answer: list[str] | None = None
    ) -> AsyncIterator[AgentEvent]:
        """Hand over to a person for a reason code detected, with a handoff summary."""
        summary = await self._handoff_summary(conversation, reason)
        await self._store.escalate(conversation, "system", reason, summary)
        yield Escalated(reason)
        earlier = _join(answer or [])
        yield TextDelta(("\n\n" if earlier else "") + HANDOFF_REPLY)
        reply = filter_links(
            _join([earlier, HANDOFF_REPLY]),
            await self._store.help_center_urls(conversation.tenant_id),
        )
        await self._store.add_message(conversation, "assistant", reply.text)
        yield TurnDone(conversation.id, reply.text, reply.cited, escalated=True)

    async def _handoff_summary(self, conversation: Conversation, reason: str) -> str:
        prompt = self._prompt("handoff_summary", conversation.tenant_id)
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
        except GatewayCallError:
            logger.warning("Handoff summary failed for %s", conversation.id, exc_info=True)
            return (
                f"Reason: {reason}\n(No AI summary: the summary call failed. See the transcript.)"
            )
        call = {key: value for key, value in response.items() if key != "message"}
        await self._store.record_decision(conversation, "handoff_summary", prompt.version, call)
        text = _text_blocks(response["message"]["content"])
        return text or f"Reason: {reason}\n(No AI summary. See the transcript.)"

    def _request(self, prompt: Prompt, transcript: list[dict[str, Any]]) -> dict[str, Any]:
        # Tools and the system prompt never change within a conversation, and the
        # transcript is only appended to, so each call reuses the previous call's cache.
        return {
            "system": [
                {"type": "text", "text": prompt.text, "cache_control": {"type": "ephemeral"}}
            ],
            "tools": DEFINITIONS,
            "thinking": {"type": "adaptive"},
            "cache_control": {"type": "ephemeral"},
            "messages": transcript,
        }

    def _prompt(self, name: str, tenant_id: str) -> Prompt:
        key = (name, tenant_id)
        if key not in self._prompts:
            self._prompts[key] = load_prompt(
                self._settings.prompts_dir, name, self._tenants[tenant_id]
            )
        return self._prompts[key]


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
