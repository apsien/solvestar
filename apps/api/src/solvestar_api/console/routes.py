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
POST /console/stores/{tenant}/conversations/{id}/finish    finish a shadowed conversation
                                                         you took over: what you did
GET  /console/stores/{tenant}/shadow?days=30             the shadow report (supervisor;
                                                         shadow_report.py)
GET  /console/stores/{tenant}/dashboard?days=30          the business dashboard: volume,
                                                         automated resolution, escalations,
                                                         cost (supervisor; dashboard.py)
GET  /console/stores/{tenant}/approvals                  pending approvals (supervisor)
POST /console/stores/{tenant}/approvals/{id}/decision    approve or reject (supervisor)
GET  /console/stores/{tenant}/policy                     the policy in use, as written,
                                                         and its saved versions (admin)
PUT  /console/stores/{tenant}/policy                     save a new version (admin)
GET  /console/stores/{tenant}/theme                      the chat widget's look (admin)
PUT  /console/stores/{tenant}/theme                      set it (admin)
GET  /console/stores/{tenant}/rollout                    the rollout stages: the store's
                                                         default and each intent's (admin)
PUT  /console/stores/{tenant}/rollout                    set one (admin)

Taking over (FLOWS.md F4): one person at a time has an escalated conversation's chat; the
first to ask gets it, and others get 409. Their replies are stored with the role `agent`,
reach the widget (which checks for new messages while the conversation is escalated), and
are added to the helpdesk ticket under their user name. Releasing hands the conversation
back to the team's queue, never to the AI; a supervisor can release someone else's.

Shadow mode (item 5.1): a shadowed conversation also has the AI's would-be replies and
actions, hidden while the conversation is with the team from whoever has it, and, while
nobody has it, from agents (any of them may take it), so they can't sway what the staff
member does. The staff member finishes it with what they did (the intent, and the action
on which order); that's compared with what the AI would have done (agent/agreement.py),
the conversation is resolved, and its ticket solved.

Approvals (FLOWS.md F5): a decision is the same signal to the approval's workflow as
`make approve` and `make reject`, by the signed-in user; the workflow records it and acts
on it (the first decision counts). A rejection needs a note for the customer.

Policies (policies.py): a save is based on the version the admin opened, and is refused
(409) if another was saved since, or (422) if it isn't a valid policy.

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
from decimal import Decimal
from typing import Annotated, Any, Literal, Protocol, get_args

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import String, cast, func, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from solvestar_api.agent.agreement import (
    COMPARED,
    HANDED_ON,
    REFUND,
    WRITE_TOOLS,
    StaffAction,
    StaffOutcome,
    ai_outcome,
    compare,
)
from solvestar_api.agent.agreement import describe as describe_outcome
from solvestar_api.agent.approvals import Decision, describe
from solvestar_api.agent.lifecycle import TEAM_SOLVED
from solvestar_api.agent.store import AgentStore
from solvestar_api.agent.support_hours import first_response_due
from solvestar_api.agent.triage import Intent
from solvestar_api.console.auth import ConsoleUser, InvalidToken, Role, TokenVerifier
from solvestar_api.console.dashboard import dashboard
from solvestar_api.console.shadow_report import shadow_report
from solvestar_api.email.replies import queue_reply
from solvestar_api.email.routes import EmailWorkflows
from solvestar_api.policies import InvalidPolicy, Policies, StalePolicy
from solvestar_api.rollout import DEFAULT, STAGES, Stage, Stages
from solvestar_api.tenants.config import TenantConfig
from solvestar_api.tenants.theme import Theme, get_theme, set_theme
from solvestar_db.models import (
    Action,
    Approval,
    AuditEvent,
    Conversation,
    Message,
    ShadowAction,
    ShadowMessage,
    ShadowOutcome,
)
from solvestar_db.scope import tenant_scope
from solvestar_domain.errors import UpstreamError
from solvestar_domain.ports import HelpdeskService
from solvestar_pii.personal import restore
from solvestar_pii.prohibited import redact
from solvestar_telemetry import METER

logger = logging.getLogger(__name__)

_AGREEMENTS = METER.create_counter(
    "shadow.agreements",
    description="Finished shadowed conversations, by what was compared and whether the AI agreed",
)

PREVIEW_CHARS = 200  # of a conversation's last message, in the list
MAX_REPLY_CHARS = 4000


class Decisions(Protocol):
    async def decide(self, workflow_id: str, decision: Decision) -> None:
        """Raises if the workflow can't be reached."""
        ...


@dataclass
class ConsoleService:
    sessions: async_sessionmaker[AsyncSession]
    tenants: dict[str, TenantConfig]
    verifier: TokenVerifier
    helpdesk: Callable[[str], HelpdeskService | None]  # the tenant's, if it has one
    policies: Policies
    decisions: Decisions  # the approvals' workflows
    emails: EmailWorkflows | None = None  # conversations' workflows, which send email replies

    @property
    def store(self) -> AgentStore:
        return AgentStore(self.sessions)


class Reply(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=MAX_REPLY_CHARS)


class Finish(BaseModel):
    """What the staff member did in a shadowed conversation."""

    model_config = ConfigDict(extra="forbid")
    intent: Intent
    action: StaffAction
    order_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9-]{1,40}$")
    amount: Decimal | None = Field(default=None, gt=0, max_digits=12, decimal_places=2)

    @model_validator(mode="after")
    def _complete(self) -> "Finish":
        changed = self.action in WRITE_TOOLS
        if changed and self.order_id is None:
            raise ValueError("Which order? A change needs its order number")
        if not changed and self.order_id is not None:
            raise ValueError("An order goes with a change only")
        if (self.action == REFUND) != (self.amount is not None):
            raise ValueError("A refund, and only a refund, needs its amount")
        return self


class ApprovalDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approved: bool
    note: str | None = Field(default=None, max_length=1000)  # for the customer


class PolicySave(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: str = Field(min_length=1, max_length=100_000)
    based_on: int  # the version the admin opened


# The intents a stage can be set for: "other" (greetings, thanks) has the store's default.
ROLLOUT_INTENTS = [intent for intent in get_args(Intent) if intent != "other"]


class StageUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    intent: str  # an intent, or "*" for the store's default
    stage: Stage | None  # None: an intent takes the store's default again

    @model_validator(mode="after")
    def _known_intent(self) -> "StageUpdate":
        if self.intent != DEFAULT and self.intent not in ROLLOUT_INTENTS:
            raise ValueError(f"Unknown intent {self.intent!r}")
        return self


class ThemeUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    color: str | None = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")
    logo_url: str | None = Field(default=None, pattern=r"^https?://\S+$", max_length=500)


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
        .where(Conversation.shadow_of.is_(None))  # not shadow mode's hidden twins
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
                select(Message.conversation_id, Message.role, Message.body, Message.pii_tokens)
                .where(Message.conversation_id.in_(ids))
                .order_by(Message.conversation_id, Message.created_at.desc(), Message.id.desc())
                .ext(distinct_on(Message.conversation_id))
            )
            previews = {
                cid: (role, restore(body, values))
                for cid, role, body, values in await session.execute(latest)
            }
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
            if found is None or found.shadow_of is not None:  # a twin isn't a conversation
                raise HTTPException(404, "Unknown conversation")
            messages = await session.execute(
                select(
                    Message.id, Message.role, Message.body, Message.pii_tokens, Message.created_at
                )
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
                "messages": [
                    {"id": str(id_), "role": role, "text": restore(body, values), "at": at}
                    for id_, role, body, values, at in messages
                ],
                "audit": [
                    {"at": e.created_at, "actor": e.actor, "event": e.event, "details": e.details}
                    for e in events
                ],
                "shadow": await _shadow_view(_console(request).store, found, access.user)
                if found.stage == "shadow"
                else None,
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
        .where(Conversation.status == "escalated", Conversation.shadow_of.is_(None))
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
    text = redact(body.text).text.strip()  # staff can paste a card number too
    if not text:
        raise HTTPException(422, "The reply is empty")
    with tenant_scope(access.tenant.id):  # every query below is this store's
        conversation = await _conversation(console.store, conversation_id)
        if conversation.status != "escalated" or conversation.assigned_to != access.user.username:
            raise HTTPException(409, "Take over the conversation to reply")
        await console.store.add_message(conversation, "agent", text)
        await _add_to_ticket(console, conversation, text, access.user.username)
        if conversation.channel == "email":
            await _email(console, conversation, text)
    return {"status": "sent"}


async def _email(console: ConsoleService, conversation: Conversation, text: str) -> None:
    """In an email conversation, the reply is emailed to the customer."""
    queued = await queue_reply(console.store, console.tenants, conversation, text)
    if queued is None or console.emails is None:
        return
    try:
        await console.emails.email_arrived(conversation.id)
    except Exception:  # sent with the conversation's next email, or by the team's helpdesk
        logger.warning("Couldn't wake conversation %s to send a reply", conversation.id)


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


@router.post("/stores/{tenant}/conversations/{conversation_id}/finish")
async def finish(
    request: Request,
    conversation_id: uuid.UUID,
    body: Finish,
    access: Annotated[StoreAccess, Depends(store_needs("agent"))],
) -> Any:
    console = _console(request)
    store, person = console.store, access.user.username
    with tenant_scope(access.tenant.id):  # every query below is this store's
        conversation = await _conversation(store, conversation_id)
        if conversation.stage != "shadow":
            raise HTTPException(409, "Only a shadowed conversation is finished here")
        staff = StaffOutcome(body.intent, body.action, body.order_id, body.amount)
        ai = ai_outcome(
            await store.twin_intent(conversation.id), await store.shadow_replies(conversation.id)
        )
        comparison = compare(staff, ai)
        did = describe_outcome(staff.action, staff.order_id, staff.amount)
        finished = await store.finish_shadowed(
            conversation.id,
            person,
            {
                "intent": staff.intent,
                "action": staff.action,
                "order_id": staff.order_id,
                "amount": staff.amount,
                "ai_intent": ai.intent,
                "ai_action": ai.action,
                "ai_order_id": ai.order_id,
                "ai_amount": ai.amount,
                "ai_handed_over": ai.handed_over,
                "intent_agrees": comparison.intent,
                "action_agrees": comparison.action,
                "handover_agrees": comparison.handover,
                "agrees": comparison.agrees,
            },
            {"intent": staff.intent, "did": did, "agreed": comparison.results()},
            TEAM_SOLVED,
        )
        if finished is None:
            raise HTTPException(409, "Take over the conversation to finish it")
        for compared, agreed in comparison.results().items():
            _AGREEMENTS.add(
                1,
                {
                    "tenant": access.tenant.id,
                    "intent": staff.intent,
                    "compared": compared,
                    "agreed": str(agreed).lower(),
                },
            )
        await _solve_ticket(console, finished, f"Finished in SolveStar's console: {did}.", person)
    return {**_summary(finished), "agreed": comparison.results()}


@router.get("/stores/{tenant}/shadow")
async def shadow(
    request: Request,
    access: Annotated[StoreAccess, Depends(store_needs("supervisor"))],
    days: Annotated[int, Query(ge=1, le=90)] = 30,
) -> Any:
    today = datetime.now(UTC).date()
    return await shadow_report(_console(request).sessions, access.tenant.id, days, today)


@router.get("/stores/{tenant}/dashboard")
async def business_dashboard(
    request: Request,
    access: Annotated[StoreAccess, Depends(store_needs("supervisor"))],
    days: Annotated[int, Query(ge=1, le=90)] = 30,
) -> Any:
    today = datetime.now(UTC).date()
    return await dashboard(_console(request).sessions, access.tenant.id, days, today)


@router.get("/stores/{tenant}/approvals")
async def approvals(
    request: Request, access: Annotated[StoreAccess, Depends(store_needs("supervisor"))]
) -> Any:
    console = _console(request)
    query = (
        select(Approval, Action)
        .join(Action, Action.id == Approval.action_id)
        .where(Approval.status == "pending")
        .order_by(Approval.due_at)
    )
    with tenant_scope(access.tenant.id):  # every query below is this store's
        async with console.sessions() as session:
            rows = (await session.execute(query)).all()
        policy = await console.policies.current(access.tenant.id)
    reasons = {rule.id: rule.reason for rule in policy.rules}
    return {
        "approvals": [
            {
                "id": str(approval.id),
                "conversation_id": str(approval.conversation_id),
                "change": describe(action),
                "tool": action.tool,
                "order_id": action.order_id,
                "args": action.args,
                # The rules that sent it for approval; their reasons from the policy in use.
                "rules": [{"id": i, "reason": reasons.get(i)} for i in action.rule_ids],
                "policy_version": action.policy_version,
                "requested_at": approval.created_at,
                "due_at": approval.due_at,
            }
            for approval, action in rows
        ]
    }


@router.post("/stores/{tenant}/approvals/{approval_id}/decision")
async def decide(
    request: Request,
    approval_id: uuid.UUID,
    body: ApprovalDecision,
    access: Annotated[StoreAccess, Depends(store_needs("supervisor"))],
) -> Any:
    console = _console(request)
    note = (body.note or "").strip() or None
    if not body.approved and note is None:
        raise HTTPException(422, "A rejection needs a note for the customer")
    with tenant_scope(access.tenant.id):  # every query below is this store's
        async with console.sessions() as session:
            approval = await session.get(Approval, approval_id)
    if approval is None:
        raise HTTPException(404, "Unknown approval")
    if approval.status != "pending":
        raise HTTPException(409, f"This approval is already {approval.status}")
    decision = Decision(approved=body.approved, by=access.user.username, note=note)
    try:
        await console.decisions.decide(approval.workflow_id, decision)
    except Exception:
        logger.warning("Couldn't send the decision on %s", approval_id, exc_info=True)
        raise HTTPException(503, "Couldn't reach the approval's workflow; try again") from None
    return {"status": "sent"}


@router.get("/stores/{tenant}/policy")
async def policy(
    request: Request, access: Annotated[StoreAccess, Depends(store_needs("admin"))]
) -> Any:
    policies = _console(request).policies
    with tenant_scope(access.tenant.id):  # every query below is this store's
        current = await policies.source(access.tenant.id)
        saved = await policies.history(access.tenant.id)
    return {
        "version": current.version,
        "source": current.source,
        "saved_by": current.saved_by,  # None: the store's policy.yaml
        "saved_at": current.saved_at,
        "history": [
            {"version": v.version, "saved_by": v.created_by, "saved_at": v.created_at}
            for v in saved
        ],
    }


@router.put("/stores/{tenant}/policy")
async def save_policy(
    request: Request,
    body: PolicySave,
    access: Annotated[StoreAccess, Depends(store_needs("admin"))],
) -> Any:
    policies = _console(request).policies
    with tenant_scope(access.tenant.id):  # every query below is this store's
        try:
            saved = await policies.save(
                access.tenant.id, body.source, body.based_on, access.user.username
            )
        except StalePolicy as exc:
            raise HTTPException(409, str(exc)) from None
        except InvalidPolicy as exc:
            raise HTTPException(422, f"Not a valid policy: {exc}") from None
    return {"version": saved.version}


@router.get("/stores/{tenant}/theme")
async def theme(
    request: Request, access: Annotated[StoreAccess, Depends(store_needs("admin"))]
) -> Any:
    with tenant_scope(access.tenant.id):
        current = await get_theme(_console(request).sessions, access.tenant.id)
    return {"color": current.color, "logo_url": current.logo_url}


@router.put("/stores/{tenant}/theme")
async def save_theme(
    request: Request,
    body: ThemeUpdate,
    access: Annotated[StoreAccess, Depends(store_needs("admin"))],
) -> Any:
    new = Theme(color=body.color, logo_url=body.logo_url)
    with tenant_scope(access.tenant.id):
        await set_theme(_console(request).sessions, access.tenant.id, new, access.user.username)
    return {"color": new.color, "logo_url": new.logo_url}


@router.get("/stores/{tenant}/rollout")
async def rollout(
    request: Request, access: Annotated[StoreAccess, Depends(store_needs("admin"))]
) -> Any:
    with tenant_scope(access.tenant.id):
        return await _rollout(Stages(_console(request).sessions), access.tenant.id)


@router.put("/stores/{tenant}/rollout")
async def set_rollout(
    request: Request,
    body: StageUpdate,
    access: Annotated[StoreAccess, Depends(store_needs("admin"))],
) -> Any:
    stages = Stages(_console(request).sessions)
    with tenant_scope(access.tenant.id):
        await stages.set(access.tenant.id, body.intent, body.stage, access.user.username)
        return await _rollout(stages, access.tenant.id)


async def _rollout(stages: Stages, tenant_id: str) -> dict[str, Any]:
    """The store's stages as set, each with who set it and when; the default is
    production until set."""
    settings = {s.intent: s for s in await stages.settings(tenant_id)}

    def setting(intent: str) -> dict[str, Any] | None:
        found = settings.get(intent)
        if found is None:
            return None
        return {"stage": found.stage, "updated_by": found.updated_by, "at": found.updated_at}

    return {
        "stages": list(STAGES),
        "default": setting(DEFAULT) or {"stage": "production", "updated_by": None, "at": None},
        "intents": {intent: setting(intent) for intent in ROLLOUT_INTENTS},
    }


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


async def _solve_ticket(
    console: ConsoleService, conversation: Conversation, note: str, author: str
) -> None:
    """A finished shadowed conversation's ticket: what the staff member did, and solved. A
    failure is logged and audited; the ticket is then solved in the helpdesk."""
    helpdesk = console.helpdesk(conversation.tenant_id)
    if helpdesk is None or conversation.helpdesk_ticket_id is None:
        return
    try:
        await helpdesk.add_comment(conversation.helpdesk_ticket_id, note, author)
        await helpdesk.set_status(conversation.helpdesk_ticket_id, "solved")
    except UpstreamError as exc:
        logger.warning("Solving the ticket failed for %s: %s", conversation.id, exc)
        await console.store.audit(conversation, "system", "ticket.failed", {"error": str(exc)})


async def _shadow_view(
    store: AgentStore, conversation: Conversation, user: ConsoleUser
) -> dict[str, Any]:
    """A shadowed conversation's AI side: its would-be reply to each customer message (by
    the message's id) with its would-be actions, and the outcome once finished. Hidden,
    while the conversation is with the team, from whoever has it, and while nobody has it
    from agents, who may take it."""
    with_team = conversation.status == "escalated"
    hidden = with_team and (
        conversation.assigned_to == user.username
        or (conversation.assigned_to is None and not user.can("supervisor"))
    )
    if hidden:
        return {"hidden": True, "working": False, "ai_intent": None, "replies": {}, "outcome": None}
    replies = await store.shadow_replies(conversation.id)
    outcome = await store.shadow_outcome(conversation.id)
    return {
        "hidden": False,
        "working": await store.next_shadowed(conversation.id) is not None,
        "ai_intent": await store.twin_intent(conversation.id),
        "replies": {
            str(reply.message_id): _shadow_reply(reply, actions) for reply, actions in replies
        },
        "outcome": _outcome(outcome) if outcome else None,
    }


def _shadow_reply(reply: ShadowMessage, actions: list[ShadowAction]) -> dict[str, Any]:
    return {
        "text": reply.body,
        "at": reply.created_at,
        "handed_over": reply.handed_over,
        "handover_reason": reply.handover_reason,
        "actions": [
            {
                "action": describe_outcome(a.tool, a.order_id, a.args.get("amount")),
                "policy": a.policy_outcome,
                "rules": a.rule_ids,
            }
            for a in actions
        ],
    }


def _outcome(outcome: ShadowOutcome) -> dict[str, Any]:
    return {
        "finished_by": outcome.finished_by,
        "finished_at": outcome.finished_at,
        "intent": outcome.intent,
        "action": describe_outcome(outcome.action, outcome.order_id, outcome.amount),
        "handed_on": outcome.action == HANDED_ON,
        "ai_intent": outcome.ai_intent,
        "ai_action": describe_outcome(outcome.ai_action, outcome.ai_order_id, outcome.ai_amount),
        "ai_handed_over": outcome.ai_handed_over,
        "agreed": dict(
            zip(
                COMPARED,
                (
                    outcome.intent_agrees,
                    outcome.action_agrees,
                    outcome.handover_agrees,
                    outcome.agrees,
                ),
                strict=True,
            )
        ),
    }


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
