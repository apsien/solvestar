"""Webhooks from tenants' helpdesks (DESIGN.md §11).

POST /webhooks/helpdesk/{tenant}   a ticket changed: a comment was added or its status set

The helpdesk signs each call with the tenant's secret (settings.helpdesk_webhook_secrets):

  X-Webhook-Timestamp   Unix seconds when it was sent
  X-Webhook-Signature   sha256=<hex HMAC-SHA256 of "<timestamp>.<body>">

A call older than five minutes, or with a wrong signature, gets 401; a tenant without a
secret gets 404. The body is {"ticket_id": "...", "event": "..."}. The call only wakes the
conversation's workflow, which reads the ticket itself, so a webhook can't change anything
by its contents, and a lost one costs only the wait until the next poll. 202 either way,
including for a ticket SolveStar doesn't know (another team's ticket).
"""

import hashlib
import hmac
import logging
import time
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from solvestar_api.agent.store import AgentStore
from solvestar_api.agent.workflows import Workflows
from solvestar_db.scope import tenant_scope

logger = logging.getLogger(__name__)

MAX_AGE_SECONDS = 300


@dataclass
class WebhookService:
    sessions: async_sessionmaker[AsyncSession]
    secrets: dict[str, str]  # tenant id -> secret
    workflows: Workflows


class TicketChanged(BaseModel):
    ticket_id: str
    event: str


def sign(secret: str, timestamp: str, body: bytes) -> str:
    """The X-Webhook-Signature value for a call (also used by the simulated helpdesk)."""
    digest = hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256)
    return f"sha256={digest.hexdigest()}"


def signed(secret: str, timestamp: str, signature: str, body: bytes) -> bool:
    """A recent call, signed with the secret (also for inbound email)."""
    try:
        fresh = abs(time.time() - int(timestamp)) <= MAX_AGE_SECONDS
    except ValueError:
        fresh = False
    return fresh and hmac.compare_digest(sign(secret, timestamp, body), signature)


router = APIRouter(prefix="/webhooks")


@router.post("/helpdesk/{tenant}", status_code=202)
async def helpdesk(
    tenant: str,
    request: Request,
    timestamp: Annotated[str, Header(alias="X-Webhook-Timestamp")] = "",
    signature: Annotated[str, Header(alias="X-Webhook-Signature")] = "",
) -> dict[str, Any]:
    service: WebhookService = request.app.state.webhooks
    secret = service.secrets.get(tenant)
    if secret is None:
        raise HTTPException(404, "No helpdesk webhooks for this tenant")
    body = await request.body()
    if not signed(secret, timestamp, signature, body):
        raise HTTPException(401, "Invalid signature")
    try:
        change = TicketChanged.model_validate_json(body)
    except ValidationError as exc:
        raise HTTPException(422, "Expected ticket_id and event") from exc
    with tenant_scope(tenant):
        conversation = await AgentStore(service.sessions).with_ticket(change.ticket_id)
    if conversation is None or conversation.status != "escalated":
        return {"status": "ignored"}
    await service.workflows.conversation_event(conversation.id, "ticket_changed")
    return {"status": "accepted"}
