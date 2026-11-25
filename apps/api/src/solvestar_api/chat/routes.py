"""The chat channel's HTTP endpoints, used by the chat widget (DESIGN.md §3, §4.1, ADR-012).

GET  /chat/widget                        what the widget shows before a conversation starts
                                         (with the store's theme), and the sites allowed to
                                         embed it
POST /chat/sessions                      start a conversation
POST /chat/messages                      send a message; the reply streams back as
                                         Server-Sent Events
GET  /chat/conversations/{ref}/messages  the conversation so far, for a reloaded page, and
                                         checked every few seconds while it's with the
                                         support team (their replies arrive this way)

Every request carries the tenant's public widget key in the X-Widget-Key header. The
conversation reference is random and issued here, so holding it is what gives access to
the conversation. A message may carry a client message id: a repeat of one already
answered (a network retry, a double click) gets 409 instead of a second reply.
A message that arrives while this api task runs its most turns at once
(CHAT_MAX_TURNS_PER_TASK) gets 503 with Retry-After, at once.

Reply events:
  notice     {"text"}              before the reply: card numbers, ID numbers, or passwords
                                   were removed from the customer's message (a fixed text;
                                   the message is stored without them)
  delta      {"text"}              reply text as it is written
  status     {"text"}              what the assistant is doing ("Looking up your order…")
  escalated  {}                    the conversation is now with the support team
  done       {"text", "citations", "escalated"}
             the reply as recorded, with only help-center links kept; it replaces the
             streamed text. citations: [{"url", "title"}]
  error      {"message"}           the turn failed; safe to show the customer

Internal details (triage, tool names and inputs, reasons for a handoff, costs) are never
sent. A turn runs to the end even if the browser disconnects, so the conversation's record
stays complete; the widget gets the reply from the history endpoint.
"""

import asyncio
import json
import logging
import secrets
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator

from solvestar_api.agent.agent import (
    Agent,
    AgentEvent,
    Escalated,
    Notice,
    TextDelta,
    ToolCalled,
    TurnDone,
)
from solvestar_api.agent.store import AgentStore
from solvestar_api.agent.triage import MAX_MESSAGE_CHARS
from solvestar_api.chat.guard import ChatGuard
from solvestar_api.rollout import Stages
from solvestar_api.settings import Settings
from solvestar_api.tenants.config import TenantConfig
from solvestar_api.tenants.theme import get_theme
from solvestar_db.scope import tenant_scope
from solvestar_domain.channels import InboundMessage
from solvestar_telemetry import METER

logger = logging.getLogger(__name__)

CHANNEL = "chat"
WIDGET_KEY_HEADER = "X-Widget-Key"
TURN_LOCK_SECONDS = 300  # longer than any turn; the lock is released when the turn ends
SEEN_MESSAGE_SECONDS = 24 * 3600  # how long a client message id is remembered
HEARTBEAT_SECONDS = 15  # keeps proxies from closing a quiet stream
DISCLOSURE = (
    "You're chatting with {brand}'s AI assistant. It can make mistakes, and you can ask "
    "for a person at any time."
)
TEAM_DISCLOSURE = "You're chatting with {brand}'s support team."
TALK_TO_PERSON = "I'd like to talk to a person."
BUSY_RETRY_SECONDS = 5
_BUSY = METER.create_counter(
    "chat.busy_refusals", description="Messages refused because the api task was full"
)
ERROR_MESSAGE = "Sorry, something went wrong. Please try again in a moment."
STATUS = {
    "search_knowledge_base": "Searching the help center…",
    "verify_order": "Checking your order details…",
    "get_order": "Looking up your order…",
    "get_shipment_tracking": "Checking the tracking…",
}


@dataclass
class ChatService:
    agent: Agent
    store: AgentStore
    guard: ChatGuard
    tenants: dict[str, TenantConfig]
    settings: Settings
    turns: set[asyncio.Task[None]] = field(default_factory=set)

    def tenant(self, widget_key: str) -> TenantConfig:
        for config in self.tenants.values():
            if config.chat and secrets.compare_digest(config.chat.widget_key, widget_key):
                return config
        raise HTTPException(401, "Unknown widget key")

    async def finish_turns(self) -> None:
        """Wait for running turns at shutdown."""
        if self.turns:
            await asyncio.wait(self.turns, timeout=TURN_LOCK_SECONDS)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NewMessage(_Strict):
    conversation: str
    text: str = Field(default="", max_length=MAX_MESSAGE_CHARS)
    action: Literal["talk_to_person"] | None = None
    client_message_id: str | None = Field(default=None, max_length=64)

    @model_validator(mode="after")
    def _has_text(self) -> "NewMessage":
        self.text = self.text.strip()
        if not self.text and self.action is None:
            raise ValueError("text is empty")
        return self


router = APIRouter(prefix="/chat")

WidgetKey = Annotated[str, Header(alias=WIDGET_KEY_HEADER)]


@router.get("/widget")
async def widget(widget_key: WidgetKey, request: Request) -> dict[str, Any]:
    chat = _chat(request)
    tenant = chat.tenant(widget_key)
    assert tenant.chat is not None
    with tenant_scope(tenant.id):
        theme = await get_theme(chat.store.sessions, tenant.id)
        # A store whose conversations all go to its team (rollout stages off and shadow)
        # says so, instead of the AI disclosure (item 5.1).
        ai = await Stages(chat.store.sessions).ai_answers(tenant.id)
    return {
        "brand": tenant.name,
        "disclosure": (DISCLOSURE if ai else TEAM_DISCLOSURE).format(brand=tenant.name),
        "allowed_origins": tenant.chat.allowed_origins,
        "theme": {"color": theme.color, "logo_url": theme.logo_url},
    }


@router.post("/sessions")
async def start_session(widget_key: WidgetKey, request: Request) -> dict[str, str]:
    chat = _chat(request)
    tenant = chat.tenant(widget_key)
    with tenant_scope(tenant.id):  # every query below is this store's
        settings = chat.settings
        if not await chat.guard.allow(
            f"sessions:{tenant.id}:{_client_ip(request)}",
            settings.chat_sessions_per_ip_per_hour,
            3600,
        ):
            raise HTTPException(429, "Too many new conversations; try again later")
        ref = f"chat_{secrets.token_urlsafe(16)}"
        await chat.store.conversation(tenant.id, CHANNEL, ref)
        return {"conversation": ref}


@router.post("/messages")
async def send_message(
    body: NewMessage, widget_key: WidgetKey, request: Request
) -> StreamingResponse:
    chat = _chat(request)
    tenant = chat.tenant(widget_key)
    if len(chat.turns) >= chat.settings.chat_max_turns_per_task:
        _BUSY.add(1, {"tenant": tenant.id})
        raise HTTPException(
            503,
            "The assistant is busy; try again in a moment",
            headers={"Retry-After": str(BUSY_RETRY_SECONDS)},
        )
    with tenant_scope(tenant.id):  # every query below is this store's
        settings = chat.settings
        conversation = await chat.store.find(tenant.id, CHANNEL, body.conversation)
        if conversation is None:
            raise HTTPException(404, "Unknown conversation")
        assert tenant.chat is not None
        if (
            not await chat.guard.allow(f"messages:{tenant.id}", tenant.chat.messages_per_minute, 60)
            or not await chat.guard.allow(
                f"messages:{tenant.id}:ip:{_client_ip(request)}",
                settings.chat_messages_per_ip_per_minute,
                60,
            )
            or not await chat.guard.allow(
                f"messages:conversation:{conversation.id}",
                settings.chat_messages_per_conversation_per_hour,
                3600,
            )
        ):
            raise HTTPException(429, "Too many messages; try again later")
        lock = f"turn:{conversation.id}"
        if not await chat.guard.lock(lock, TURN_LOCK_SECONDS):
            raise HTTPException(409, "The assistant is still replying to the previous message")
        # Marked only once the turn can start, so a rejected message can be sent again.
        if body.client_message_id and not await chat.guard.lock(
            f"seen:{conversation.id}:{body.client_message_id}", SEEN_MESSAGE_SECONDS
        ):
            await chat.guard.unlock(lock)
            raise HTTPException(409, "Duplicate message")

        message = InboundMessage(
            tenant_id=tenant.id,
            channel=CHANNEL,
            conversation_ref=body.conversation,
            text=body.text or TALK_TO_PERSON,
            wants_person=body.action == "talk_to_person",
        )
        queue: asyncio.Queue[str | None] = asyncio.Queue()
        task = asyncio.create_task(_run_turn(chat, message, queue, lock))
        chat.turns.add(task)
        task.add_done_callback(chat.turns.discard)
        return StreamingResponse(
            _stream(queue),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )


@router.get("/conversations/{ref}/messages")
async def conversation_messages(
    ref: str, widget_key: WidgetKey, request: Request
) -> dict[str, Any]:
    chat = _chat(request)
    tenant = chat.tenant(widget_key)
    with tenant_scope(tenant.id):  # every query below is this store's
        conversation = await chat.store.find(tenant.id, CHANNEL, ref)
        if conversation is None:
            raise HTTPException(404, "Unknown conversation")
        history = await chat.store.history(conversation.id)
        escalated = conversation.status == "escalated"
        return {
            # Notices (role "system") are internal: they record why a conversation was handed over.
            # "agent": a person on the support team, who took over the chat in the console.
            "messages": [
                {"role": role, "text": text}
                for role, text in history
                if role in ("customer", "assistant", "agent")
            ],
            "escalated": escalated,
            "taken_over": escalated and conversation.assigned_to is not None,
        }


async def _run_turn(
    chat: ChatService, message: InboundMessage, queue: asyncio.Queue[str | None], lock: str
) -> None:
    """The agent's turn, as SSE events on the queue. Runs as its own task so that a
    disconnected browser does not cut the turn short."""
    try:
        async for event in chat.agent.handle_message(message):
            item = await _event(chat, message.tenant_id, event)
            if item:
                queue.put_nowait(item)
    except Exception:
        logger.exception("Chat turn failed for %s", message.conversation_ref)
        queue.put_nowait(_sse("error", {"message": ERROR_MESSAGE}))
    finally:
        await chat.guard.unlock(lock)
        queue.put_nowait(None)


async def _event(chat: ChatService, tenant_id: str, event: AgentEvent) -> str | None:
    match event:
        case Notice(text=text):
            return _sse("notice", {"text": text})
        case TextDelta(text=text):
            return _sse("delta", {"text": text})
        case ToolCalled(name=name) if name in STATUS:
            return _sse("status", {"text": STATUS[name]})
        case Escalated():
            return _sse("escalated", {})
        case TurnDone(text=text, citations=urls, escalated=escalated):
            titles = await chat.store.article_titles(tenant_id, urls)
            citations = [{"url": url, "title": titles.get(url, url)} for url in urls]
            return _sse("done", {"text": text, "citations": citations, "escalated": escalated})
    return None


async def _stream(queue: asyncio.Queue[str | None]) -> AsyncIterator[str]:
    while True:
        try:
            item = await asyncio.wait_for(queue.get(), HEARTBEAT_SECONDS)
        except TimeoutError:
            yield ": keepalive\n\n"
            continue
        if item is None:
            return
        yield item


def _sse(name: str, data: dict[str, Any]) -> str:
    return f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _chat(request: Request) -> ChatService:
    chat: ChatService = request.app.state.chat
    return chat


def _client_ip(request: Request) -> str:
    # Behind a proxy, run uvicorn with --forwarded-allow-ips so this is the client's address.
    return request.client.host if request.client else "unknown"
