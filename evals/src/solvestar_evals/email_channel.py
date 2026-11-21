"""The email path for email cases (item 3.3): each customer email goes through the signed
inbound endpoint (parsing, redaction, deduplication, threading, the SPF/DKIM verdict), then
is answered and sent by EmailSteps as the conversation's workflow does, one email at a time
in the order they arrived, without Temporal. The replies are rendered as sent and kept here
instead of going out by SMTP.

The customer's next email replies to the store's latest reply and quotes it below, as a
mail client does.
"""

import re
import secrets
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid

import httpx2
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from solvestar_api.agent.agent import Agent, AgentEvent
from solvestar_api.agent.store import AgentStore
from solvestar_api.email.replies import EmailSteps
from solvestar_api.email.routes import EmailService, signed_content
from solvestar_api.main import create_app
from solvestar_api.services import Services
from solvestar_api.webhooks import sign
from solvestar_db.models import Email
from solvestar_db.scope import tenant_scope
from solvestar_domain.channels import InboundMessage

MAX_STEPS = 10  # next_work steps per delivery; more means the steps loop
_ATTRIBUTION = re.compile(r"\n\n[^\n]*wrote:\n")  # where a reply's quote of the customer starts


@dataclass
class EmailTurn:
    """One customer email and what came of it."""

    message_id: str
    conversation_id: uuid.UUID
    removed: list[str]  # kinds of prohibited data removed from it
    replies: list[EmailMessage]  # sent in reply to it, as rendered
    events: list[AgentEvent] = field(default_factory=list)


@dataclass
class Thread:
    """A case's email thread so far, from the customer's side."""

    sender: str
    subject: str
    authenticated: bool
    last_reply: EmailMessage | None = None
    references: list[str] = field(default_factory=list)


class _Kept:
    """The EmailSender: keeps what would be sent."""

    def __init__(self) -> None:
        self.sent: dict[str, EmailMessage] = {}  # by Message-ID

    async def send(self, email: EmailMessage) -> None:
        self.sent[str(email["Message-ID"])] = email


class _Woken:
    """The conversation's workflow, woken by the endpoint: the runner answers instead."""

    async def email_arrived(self, conversation_id: uuid.UUID) -> None:
        pass


class EmailChannel:
    def __init__(self, services: Services, agent: Agent):
        self._services = services
        self._agent = agent
        self._secret = secrets.token_hex(16)
        sessions = async_sessionmaker(services.engine, expire_on_commit=False)
        self._store = AgentStore(sessions)
        self._kept = _Kept()
        service = EmailService(sessions, services.tenants, self._secret, _Woken())
        self._http = httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=create_app(services.settings, email=service)),
            base_url="http://api",
        )

    async def close(self) -> None:
        await self._http.aclose()

    async def deliver(self, tenant_id: str, thread: Thread, text: str) -> EmailTurn:
        """Sends the customer's email and answers it; the thread moves on to the reply."""
        tenant = self._services.tenants[tenant_id]
        assert tenant.email is not None, f"{tenant_id} has no email address"
        email = EmailMessage()
        email["From"] = thread.sender
        email["To"] = tenant.email.address
        email["Subject"] = f"Re: {thread.subject}" if thread.last_reply else thread.subject
        email["Message-ID"] = make_msgid(domain="customer.example")
        email["Date"] = format_datetime(datetime.now().astimezone())
        body = text
        if thread.last_reply is not None:
            replied = str(thread.last_reply["Message-ID"])
            thread.references.append(replied)
            email["In-Reply-To"] = replied
            email["References"] = " ".join(thread.references)
            body += "\n\n" + _quote(thread.last_reply)
        email.set_content(body)
        message_id = str(email["Message-ID"])
        thread.references.append(message_id)

        raw = email.as_bytes()
        verdict = "pass" if thread.authenticated else "fail"
        timestamp = str(int(time.time()))
        response = await self._http.post(
            "/webhooks/email/inbound",
            content=raw,
            headers={
                "X-Webhook-Timestamp": timestamp,
                "X-Webhook-Signature": sign(
                    self._secret, timestamp, signed_content(verdict, verdict, raw)
                ),
                "X-Email-SPF": verdict,
                "X-Email-DKIM": verdict,
            },
        )
        stored = response.json()
        if response.status_code != 202 or stored.get("status") != "stored":
            raise RuntimeError(f"The email wasn't stored: {response.status_code} {stored}")
        conversation_id = uuid.UUID(stored["conversation_id"])

        events: list[AgentEvent] = []

        async def handle_message(message: InboundMessage) -> AsyncIterator[AgentEvent]:
            async for event in self._agent.handle_message(message):
                events.append(event)
                yield event

        steps = EmailSteps(
            self._store, self._services.tenants, self._kept, handle_message, self._agent.hand_over
        )
        with tenant_scope(tenant_id):
            for _ in range(MAX_STEPS):
                work = await steps.next_work(str(conversation_id))
                if work.kind == "answer":
                    await steps.answer(work.email_id)
                elif work.kind == "send":
                    await steps.send(work.email_id)
                else:
                    break
            else:
                raise RuntimeError(f"Email work didn't finish in {MAX_STEPS} steps")
            async with self._store.sessions() as session:
                inbound = await session.scalar(
                    select(Email).where(
                        Email.tenant_id == tenant_id, Email.message_id == message_id
                    )
                )
                reply_ids = (
                    await session.scalars(
                        select(Email.message_id)
                        .where(
                            Email.conversation_id == conversation_id,
                            Email.direction == "outbound",
                            Email.in_reply_to == message_id,
                        )
                        .order_by(Email.received_at)
                    )
                ).all()
        assert inbound is not None
        replies = [self._kept.sent[i] for i in reply_ids if i in self._kept.sent]
        if replies:
            thread.last_reply = replies[-1]
        return EmailTurn(message_id, conversation_id, list(inbound.removed), replies, events)


def plain_text(email: EmailMessage) -> str:
    part = email.get_body(("plain",))
    assert part is not None
    return str(part.get_content())


def reply_text(email: EmailMessage) -> str:
    """A reply's own text: without its quote of the customer's email and the store's
    sign-off, the paragraph the renderer ends it with."""
    text = _ATTRIBUTION.split(plain_text(email), maxsplit=1)[0].rstrip()
    return text.rsplit("\n\n", 1)[0]


def _quote(reply: EmailMessage) -> str:
    """The store's reply quoted as a mail client quotes it."""
    text = _ATTRIBUTION.split(plain_text(reply), maxsplit=1)[0]  # without what it quoted
    when = format_datetime(datetime.now().astimezone())
    lines = "\n".join(f"> {line}" for line in text.strip().split("\n"))
    return f"On {when}, {reply['From']} wrote:\n{lines}"
