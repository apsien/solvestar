"""The console's HTTP endpoints, used by the support team's console in the web app
(DESIGN.md §14.1).

GET /console/me                                          the signed-in user and their stores
GET /console/stores/{tenant}/conversations               the store's conversations, latest
                                                         activity first
GET /console/stores/{tenant}/conversations/{id}          one conversation: its messages,
                                                         audit trail and ticket
GET /console/stores/{tenant}/escalations                 conversations with the support
                                                         team, longest waiting first
POST /console/stores/{tenant}/conversations/{id}/takeover  take over the chat of an
                                                         escalated conversation
POST /console/stores/{tenant}/conversations/{id}/messages  reply in a chat you took over
POST /console/stores/{tenant}/conversations/{id}/release   back to the team's queue

Taking over (FLOWS.md F4): one person at a time has an escalated conversation's chat; the
first to ask gets it, and others get 409. Their replies are stored with the role `agent`,
reach the widget (which checks for new messages while the conversation is escalated), and
are added to the helpdesk ticket under their user name. Releasing hands the conversation
back to the team's queue, never to the AI; a supervisor can release someone else's.

Every request carries the user's access token (`Authorization: Bearer`): without a valid
one the answer is 401. Each endpoint needs a role, and a store's endpoints need the user to
work in that store; otherwise the answer is 403. A store's endpoints then run in that
store's tenant scope (§13), so a conversation of another store is not found (404).
"""

import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import String, cast, func, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from solvestar_api.agent.store import AgentStore
from solvestar_api.agent.support_hours import first_response_due
from solvestar_api.console.auth import ConsoleUser, InvalidToken, Role, TokenVerifier
from solvestar_api.tenants.config import TenantConfig
from solvestar_db.models import AuditEvent, Conversation, Message
from solvestar_db.scope import tenant_scope
from solvestar_domain.errors import UpstreamError
from solvestar_domain.ports import HelpdeskService

logger = logging.getLogger(__name__)

PREVIEW_CHARS = 200  # of a conversation's last message, in the list
MAX_REPLY_CHARS = 4000


@dataclass
class ConsoleService:
    sessions: async_sessionmaker[AsyncSession]
    tenants: dict[str, TenantConfig]
    verifier: TokenVerifier
    helpdesk: Callable[[str], HelpdeskService | None]  # the tenant's, if it has one

    @property
    def store(self) -> AgentStore:
        return AgentStore(self.sessions)


class Reply(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=MAX_REPLY_CHARS)


@dataclass(frozen=True)
class StoreAccess:
    user: ConsoleUser
    tenant: TenantConfig


router = APIRouter(prefix="/console")
bearer = HTTPBearer(auto_error=False)


async def _user(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> ConsoleUser:
    if credentials is None:
        raise HTTPException(401, "Sign in to use the console", {"WWW-Authenticate": "Bearer"})
    try:
        return await _console(request).verifier.user(credentials.credentials)
    except InvalidToken:
        raise HTTPException(
            401, "Your sign-in is not valid; sign in again", {"WWW-Authenticate": "Bearer"}
        ) from None


def needs(role: Role) -> Callable[..., Awaitable[ConsoleUser]]:
    """The signed-in user, who must have `role` (or a higher one)."""

    async def check(user: Annotated[ConsoleUser, Depends(_user)]) -> ConsoleUser:
        if not user.can(role):
            raise HTTPException(403, f"This needs the {role} role")
        return user

    return check


def store_needs(role: Role) -> Callable[..., Awaitable[StoreAccess]]:
    """The signed-in user, who must have `role` (or a higher one) and work in the store."""

    async def check(
        tenant: str, request: Request, user: Annotated[ConsoleUser, Depends(needs(role))]
    ) -> StoreAccess:
        config = _console(request).tenants.get(tenant)
        if tenant not in user.stores or config is None:
            raise HTTPException(403, "You don't work in this store")
        return StoreAccess(user, config)

    return check


@router.get("/me")
async def me(request: Request, user: Annotated[ConsoleUser, Depends(needs("agent"))]) -> Any:
    tenants = _console(request).tenants
    return {
        "username": user.username,
        "name": user.name,
        "role": user.role,
        "stores": [
            {"id": tenant_id, "name": config.name}
            for tenant_id, config in sorted(tenants.items())
            if tenant_id in user.stores
        ],
    }


@router.get("/stores/{tenant}/conversations")
async def conversations(
    request: Request,
    access: Annotated[StoreAccess, Depends(store_needs("agent"))],
    status: Literal["active", "escalated", "resolved", "closed"] | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> Any:
    last = (
        select(Message.conversation_id, func.max(Message.created_at).label("at"))
        .group_by(Message.conversation_id)
        .subquery()
    )
    activity = func.coalesce(last.c.at, Conversation.started_at)
    query = (
        select(Conversation, activity)
        .outerjoin(last, last.c.conversation_id == Conversation.id)
        .order_by(activity.desc())
        .limit(limit)
    )
    if status:
        query = query.where(Conversation.status == status)
    with tenant_scope(access.tenant.id):  # every query below is this store's
        async with _console(request).sessions() as session:
            rows = (await session.execute(query)).all()
            ids = [conversation.id for conversation, _ in rows]
            latest = (
                select(Message.conversation_id, Message.role, Message.body)
                .where(Message.conversation_id.in_(ids))
                .order_by(Message.conversation_id, Message.created_at.desc(), Message.id.desc())
                .ext(distinct_on(Message.conversation_id))
            )
            previews = {cid: (role, body) for cid, role, body in await session.execute(latest)}
    return {
        "conversations": [
            {
                **_summary(conversation),
                "last_activity_at": at,
                "last_message": _last_message(previews.get(conversation.id)),
            }
            for conversation, at in rows
        ]
    }


@router.get("/stores/{tenant}/conversations/{conversation_id}")
async def conversation(
    request: Request,
    conversation_id: uuid.UUID,
    access: Annotated[StoreAccess, Depends(store_needs("agent"))],
) -> Any:
    with tenant_scope(access.tenant.id):  # every query below is this store's
        async with _console(request).sessions() as session:
            found = await session.get(Conversation, conversation_id)
            if found is None:
                raise HTTPException(404, "Unknown conversation")
            messages = await session.execute(
                select(Message.role, Message.body, Message.created_at)
                .where(Message.conversation_id == conversation_id)
                .order_by(Message.created_at, Message.id)
            )
            events = await session.scalars(
                select(AuditEvent)
                .where(AuditEvent.subject == str(conversation_id))
                .order_by(AuditEvent.created_at, AuditEvent.id)
            )
            return {
                **_summary(found),
                "resolved_at": found.resolved_at,
                "closed_at": found.closed_at,
                "messages": [{"role": role, "text": body, "at": at} for role, body, at in messages],
                "audit": [
                    {"at": e.created_at, "actor": e.actor, "event": e.event, "details": e.details}
                    for e in events
                ],
            }


@router.get("/stores/{tenant}/escalations")
async def escalations(
    request: Request, access: Annotated[StoreAccess, Depends(store_needs("agent"))]
) -> Any:
    handoff = (
        select(AuditEvent.subject, AuditEvent.created_at, AuditEvent.details)
        .where(AuditEvent.event == "conversation.escalated")
        .order_by(AuditEvent.subject, AuditEvent.created_at.desc())
        .ext(distinct_on(AuditEvent.subject))
        .subquery()
    )
    since = func.coalesce(handoff.c.created_at, Conversation.started_at)
    query = (
        select(Conversation, since, handoff.c.details)
        .outerjoin(handoff, handoff.c.subject == cast(Conversation.id, String))
        .where(Conversation.status == "escalated")
        .order_by(since, Conversation.id)
    )
    support = access.tenant.support
    with tenant_scope(access.tenant.id):  # every query below is this store's
        async with _console(request).sessions() as session:
            rows = (await session.execute(query)).all()
    now = datetime.now(UTC)
    escalated = []
    for conversation, at, details in rows:
        # The first-response deadline, in the store's support hours (none without them).
        due = first_response_due(at, support) if support else None
        escalated.append(
            {
                **_summary(conversation),
                "escalated_at": at,
                "reason": (details or {}).get("reason"),
                "due_at": due,
                "overdue": due is not None and due < now,
            }
        )
    return {"escalations": escalated}


@router.post("/stores/{tenant}/conversations/{conversation_id}/takeover")
async def take_over(
    request: Request,
    conversation_id: uuid.UUID,
    access: Annotated[StoreAccess, Depends(store_needs("agent"))],
) -> Any:
    store = _console(request).store
    with tenant_scope(access.tenant.id):  # every query below is this store's
        try:
            conversation, taken = await store.take_over(conversation_id, access.user.username)
        except LookupError:
            raise HTTPException(404, "Unknown conversation") from None
    if not taken:
        if conversation.status != "escalated":
            raise HTTPException(409, "This conversation isn't with the support team")
        raise HTTPException(409, f"{conversation.assigned_to} has this conversation")
    return _summary(conversation)


@router.post("/stores/{tenant}/conversations/{conversation_id}/messages")
async def reply(
    request: Request,
    conversation_id: uuid.UUID,
    body: Reply,
    access: Annotated[StoreAccess, Depends(store_needs("agent"))],
) -> Any:
    console = _console(request)
    text = body.text.strip()
    if not text:
        raise HTTPException(422, "The reply is empty")
    with tenant_scope(access.tenant.id):  # every query below is this store's
        conversation = await _conversation(console.store, conversation_id)
        if conversation.status != "escalated" or conversation.assigned_to != access.user.username:
            raise HTTPException(409, "Take over the conversation to reply")
        await console.store.add_message(conversation, "agent", text)
        await _add_to_ticket(console, conversation, text, access.user.username)
    return {"status": "sent"}


@router.post("/stores/{tenant}/conversations/{conversation_id}/release")
async def release(
    request: Request,
    conversation_id: uuid.UUID,
    access: Annotated[StoreAccess, Depends(store_needs("agent"))],
) -> Any:
    store = _console(request).store
    user = access.user
    with tenant_scope(access.tenant.id):  # every query below is this store's
        current = await _conversation(store, conversation_id)
        if current.assigned_to not in (None, user.username) and not user.can("supervisor"):
            raise HTTPException(403, f"{current.assigned_to} has this conversation")
        released = await store.release(conversation_id, user.username)
    return _summary(released)


async def _conversation(store: AgentStore, conversation_id: uuid.UUID) -> Conversation:
    try:
        return await store.get(conversation_id)
    except LookupError:
        raise HTTPException(404, "Unknown conversation") from None


async def _add_to_ticket(
    console: ConsoleService, conversation: Conversation, text: str, author: str
) -> None:
    """The reply on the ticket too, so it stays complete. The customer has the reply either
    way; a failure is logged and audited."""
    helpdesk = console.helpdesk(conversation.tenant_id)
    if helpdesk is None or conversation.helpdesk_ticket_id is None:
        return
    try:
        await helpdesk.add_comment(conversation.helpdesk_ticket_id, text, author)
    except UpstreamError as exc:
        logger.warning("Adding a reply to the ticket failed for %s: %s", conversation.id, exc)
        await console.store.audit(conversation, "system", "ticket.failed", {"error": str(exc)})


def _summary(conversation: Conversation) -> dict[str, Any]:
    return {
        "id": str(conversation.id),
        "channel": conversation.channel,
        "status": conversation.status,
        "intent": conversation.intent,
        "assigned_to": conversation.assigned_to,
        "ticket": conversation.helpdesk_ticket_id,
        "started_at": conversation.started_at,
    }


def _last_message(preview: tuple[str, str] | None) -> dict[str, str] | None:
    if preview is None:
        return None
    role, body = preview
    text = body if len(body) <= PREVIEW_CHARS else body[: PREVIEW_CHARS - 1] + "…"
    return {"role": role, "text": text}


def _console(request: Request) -> ConsoleService:
    console: ConsoleService = request.app.state.console
    return console
