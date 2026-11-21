"""Inbound email (DESIGN.md §4.3).

POST /webhooks/email/inbound   the raw email (RFC 5322), signed

Signed as the helpdesk webhooks are (webhooks.py), with the deployment's secret
(settings.email_webhook_secret): 401 for a wrong or stale signature, 404 without a secret.
In AWS, an adapter in front turns SES's notification into this call (item 4.4); locally,
`make email` makes it.

The email is parsed, its store found from the recipient (the tenants' `email.address`),
and it's recorded once per Message-ID, as the customer's message in its thread's
conversation: the thread of the email it replies to (In-Reply-To, then References), or a
new one. Then the conversation's workflow is woken to answer it (item 3.2). 202 with what
happened: stored, duplicate (a repeated delivery), or ignored (no store has that address).

If the workflow can't be woken, 503, so the mail service delivers it again: the repeat is
a duplicate, which wakes the workflow too, so no email waits unanswered and none is
answered twice.
"""

import logging
import uuid
from dataclasses import dataclass
from typing import Annotated, Any, Protocol

from fastapi import APIRouter, Header, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from solvestar_api.agent.store import AgentStore
from solvestar_api.email.parsing import parse
from solvestar_api.tenants.config import TenantConfig
from solvestar_api.webhooks import signed
from solvestar_db.scope import tenant_scope
from solvestar_pii.prohibited import redact

logger = logging.getLogger(__name__)

MAX_BYTES = 10 * 1024 * 1024  # SES accepts up to 40 MB; attachments aren't kept anyway


class EmailWorkflows(Protocol):
    async def email_arrived(self, conversation_id: uuid.UUID) -> None:
        """Wakes the conversation's workflow. Raises if it can't."""
        ...


@dataclass
class EmailService:
    sessions: async_sessionmaker[AsyncSession]
    tenants: dict[str, TenantConfig]
    secret: str | None
    workflows: EmailWorkflows

    def tenant_for(self, recipients: list[str]) -> str | None:
        addresses = {t.email.address: t.id for t in self.tenants.values() if t.email}
        return next((addresses[r] for r in recipients if r in addresses), None)


router = APIRouter(prefix="/webhooks/email")


@router.post("/inbound", status_code=202)
async def inbound(
    request: Request,
    timestamp: Annotated[str, Header(alias="X-Webhook-Timestamp")] = "",
    signature: Annotated[str, Header(alias="X-Webhook-Signature")] = "",
) -> dict[str, Any]:
    service: EmailService = request.app.state.email
    if service.secret is None:
        raise HTTPException(404, "Inbound email isn't set up")
    body = await request.body()
    if not signed(service.secret, timestamp, signature, body):
        raise HTTPException(401, "Invalid signature")
    if len(body) > MAX_BYTES:
        raise HTTPException(413, "The email is too large")
    try:
        email = parse(body)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    tenant_id = service.tenant_for(email.recipients)
    if tenant_id is None:
        return {"status": "ignored"}
    with tenant_scope(tenant_id):
        store = AgentStore(service.sessions)
        known = await store.email_known(email.message_id)
        if known is not None:
            await _wake(service, known)
            return {"status": "duplicate"}
        replied_to = [i for i in [email.in_reply_to, *reversed(email.references)] if i]
        thread = await store.email_thread(replied_to) or email.message_id
        conversation = await store.conversation(tenant_id, "email", thread)
        redacted = redact(email.text or "(no text)")
        stored = await store.add_email(
            conversation,
            {
                "message_id": email.message_id,
                "thread_id": thread,
                "in_reply_to": email.in_reply_to,
                "references": email.references,
                "subject": email.subject,
                "sender": {"address": email.sender, "name": email.sender_name},
                "body": redacted.text,
                "removed": sorted(redacted.kinds),
                "attachments": email.attachments,
            },
            redacted.text,
            sorted(redacted.kinds),
        )
    await _wake(service, conversation.id)
    if not stored:  # delivered again at the same moment
        return {"status": "duplicate"}
    return {"status": "stored", "conversation_id": str(conversation.id)}


async def _wake(service: EmailService, conversation_id: uuid.UUID) -> None:
    try:
        await service.workflows.email_arrived(conversation_id)
    except Exception as exc:
        logger.warning("Couldn't wake conversation %s for its email", conversation_id)
        raise HTTPException(503, "Try again: the email is stored, but not yet queued") from exc
