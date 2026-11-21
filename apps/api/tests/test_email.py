"""Inbound email (DESIGN.md §4.3), item 3.1's acceptance tests: a signed delivery is stored
once however often it's delivered, even at the same moment, and a reply goes into the
conversation of the email it replies to."""

import asyncio
import time
import uuid
from collections.abc import AsyncIterator, Callable
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import httpx2
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from solvestar_api.agent.store import AgentStore
from solvestar_api.email.routes import MAX_BYTES, EmailService, signed_content
from solvestar_api.main import create_app
from solvestar_api.settings import Settings
from solvestar_api.tenants.config import load_tenant_configs
from solvestar_api.webhooks import sign
from solvestar_db.models import AuditEvent, Conversation, Email
from solvestar_db.scope import sessions, system_scope, tenant_scope

pytestmark = pytest.mark.anyio

REPO_ROOT = Path(__file__).parents[3]
ALEMBIC_INI = Path(__file__).parents[1] / "alembic.ini"
OUTDOOR, HOME = "eastwind-outdoor", "eastwind-home"
SUPPORT = {OUTDOOR: "support@eastwind-outdoor.example", HOME: "support@eastwind-home.example"}
SECRET = "email-secret"


@pytest.fixture(scope="module")
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="module")
def database_url(make_database: Callable[[str], str]) -> str:
    url = make_database("solvestar_email_test")
    config = Config(ALEMBIC_INI)
    config.attributes["database_url"] = url
    command.upgrade(config, "head")
    engine = create_engine(url)
    with engine.begin() as conn:
        for tenant_id in (OUTDOOR, HOME):
            conn.execute(
                text("INSERT INTO tenants (id, name, config_version) VALUES (:id, :id, 1)"),
                {"id": tenant_id},
            )
    engine.dispose()
    return url


@pytest.fixture
async def engine(database_url: str) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(database_url)
    yield engine
    await engine.dispose()


class Workflows:
    """Records the conversations woken; `down`: as if Temporal couldn't be reached."""

    def __init__(self) -> None:
        self.woken: list[str] = []
        self.down = False

    async def email_arrived(self, conversation_id: uuid.UUID) -> None:
        if self.down:
            raise ConnectionError("Temporal is down")
        self.woken.append(str(conversation_id))


@pytest.fixture
def workflows() -> Workflows:
    return Workflows()


def _service(
    engine: AsyncEngine, workflows: Workflows, secret: str | None = SECRET
) -> EmailService:
    tenants = {c.id: c for c in load_tenant_configs(REPO_ROOT / "config" / "tenants")}
    return EmailService(sessions(engine), tenants, secret, workflows)


@pytest.fixture
async def client(engine: AsyncEngine, workflows: Workflows) -> AsyncIterator[httpx2.AsyncClient]:
    app = create_app(Settings(_env_file=None), email=_service(engine, workflows))  # type: ignore[call-arg]
    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(transport=transport, base_url="http://api.test") as client:
        yield client


_count = 0


def _email(body: str = "Where is my order EO-101734?", **headers: str) -> bytes:
    """An email from Pat to Outdoor, with a new Message-ID unless given one."""
    global _count
    _count += 1
    email = EmailMessage()
    email["From"] = headers.pop("From", "Pat Lee <pat.lee@example.com>")
    email["To"] = headers.pop("To", SUPPORT[OUTDOOR])
    email["Subject"] = headers.pop("Subject", "My order")
    email["Message-ID"] = headers.pop("Message_ID", f"<m{_count}.{time.time_ns()}@example.com>")
    for name, value in headers.items():
        email[name.replace("_", "-")] = value
    email.set_content(body)
    return email.as_bytes()


def _id(raw: bytes) -> str:
    return next(
        line.split(b":", 1)[1].strip().decode()
        for line in raw.splitlines()
        if line.lower().startswith(b"message-id:")
    )


async def _deliver(
    client: httpx2.AsyncClient,
    raw: bytes,
    secret: str = SECRET,
    age: int = 0,
    spf: str = "pass",
    dkim: str = "pass",
) -> httpx2.Response:
    timestamp = str(int(time.time()) - age)
    headers = {
        "Content-Type": "message/rfc822",
        "X-Webhook-Timestamp": timestamp,
        "X-Webhook-Signature": sign(secret, timestamp, signed_content(spf, dkim, raw)),
        "X-Email-SPF": spf,
        "X-Email-DKIM": dkim,
    }
    return await client.post("/webhooks/email/inbound", content=raw, headers=headers)


async def _conversation(engine: AsyncEngine, conversation_id: str) -> Conversation:
    with system_scope():
        async with sessions(engine)() as session:
            found = await session.get(Conversation, conversation_id)
    assert found is not None
    return found


async def _history(engine: AsyncEngine, tenant: str, conversation_id: str) -> list[Any]:
    with tenant_scope(tenant):
        return await AgentStore(sessions(engine)).history(conversation_id)  # type: ignore[arg-type]


async def test_an_email_becomes_the_customers_message_in_a_new_thread(
    client: httpx2.AsyncClient, engine: AsyncEngine
) -> None:
    raw = _email("Hi,\n\nWhere is my order EO-101734?\n\n-- \nPat")

    response = await _deliver(client, raw)

    assert response.status_code == 202
    assert response.json()["status"] == "stored"
    conversation = await _conversation(engine, response.json()["conversation_id"])
    assert (conversation.tenant_id, conversation.channel) == (OUTDOOR, "email")
    assert conversation.external_ref == _id(raw)  # the thread: its first email
    assert await _history(engine, OUTDOOR, str(conversation.id)) == [
        ("customer", "Hi,\n\nWhere is my order EO-101734?")
    ]
    with tenant_scope(OUTDOOR):
        async with sessions(engine)() as session:
            email = await session.scalar(select(Email).where(Email.message_id == _id(raw)))
    assert email is not None
    assert (email.thread_id, email.subject, email.direction) == (_id(raw), "My order", "inbound")
    assert email.sender == {"address": "pat.lee@example.com", "name": "Pat Lee"}
    async with engine.connect() as conn:
        stored = await conn.scalar(
            text("SELECT sender FROM email_messages WHERE message_id = :m"), {"m": _id(raw)}
        )
    assert b"pat.lee" not in stored  # encrypted


async def test_a_repeated_delivery_is_stored_once(
    client: httpx2.AsyncClient, engine: AsyncEngine
) -> None:
    raw = _email()

    first = await _deliver(client, raw)
    again = await _deliver(client, raw)

    assert first.json()["status"] == "stored"
    assert again.status_code == 202 and again.json() == {"status": "duplicate"}
    history = await _history(engine, OUTDOOR, first.json()["conversation_id"])
    assert len(history) == 1


async def test_deliveries_at_the_same_moment_are_stored_once(
    client: httpx2.AsyncClient, engine: AsyncEngine
) -> None:
    raw = _email()

    responses = await asyncio.gather(*(_deliver(client, raw) for _ in range(5)))

    statuses = sorted(r.json()["status"] for r in responses)
    assert statuses == ["duplicate"] * 4 + ["stored"]
    async with engine.connect() as conn:
        emails = await conn.scalar(
            text("SELECT count(*) FROM email_messages WHERE message_id = :m"), {"m": _id(raw)}
        )
        conversations = await conn.scalar(
            text("SELECT count(*) FROM conversations WHERE external_ref = :m"), {"m": _id(raw)}
        )
    assert (emails, conversations) == (1, 1)
    (stored,) = [r for r in responses if r.json()["status"] == "stored"]
    assert len(await _history(engine, OUTDOOR, stored.json()["conversation_id"])) == 1


async def test_replies_go_into_the_thread_of_the_email_they_reply_to(
    client: httpx2.AsyncClient, engine: AsyncEngine
) -> None:
    first = _email("Where is my order?")
    reply = _email(
        "It's EO-101734.\n\nOn Tue, Eastwind wrote:\n> Which order?",
        In_Reply_To=_id(first),
        References=_id(first),
    )
    # A client that sets only References, ending with the email it replies to.
    later = _email("Any news?", References=f"{_id(first)} {_id(reply)}")
    # A reply to an email SolveStar never saw: a new thread.
    unknown = _email("Hello?", In_Reply_To="<never-seen@example.com>")

    started = (await _deliver(client, first)).json()["conversation_id"]
    replied = (await _deliver(client, reply)).json()["conversation_id"]
    followed = (await _deliver(client, later)).json()["conversation_id"]
    elsewhere = (await _deliver(client, unknown)).json()["conversation_id"]

    assert replied == followed == started
    assert elsewhere != started
    assert await _history(engine, OUTDOOR, started) == [
        ("customer", "Where is my order?"),
        ("customer", "It's EO-101734."),
        ("customer", "Any news?"),
    ]
    async with engine.connect() as conn:
        threads = await conn.scalars(
            text("SELECT DISTINCT thread_id FROM email_messages WHERE conversation_id = :c"),
            {"c": started},
        )
        assert threads.all() == [_id(first)]


async def test_a_reply_to_a_closed_conversation_starts_a_new_one(
    client: httpx2.AsyncClient, engine: AsyncEngine
) -> None:
    first = _email("Thanks, all sorted.")
    closed = (await _deliver(client, first)).json()["conversation_id"]
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE conversations SET status = 'closed', closed_at = now() WHERE id = :c"),
            {"c": closed},
        )

    reopened = await _deliver(client, _email("One more question", In_Reply_To=_id(first)))

    new = await _conversation(engine, reopened.json()["conversation_id"])
    assert str(new.id) != closed
    assert new.external_ref == _id(first)  # the same thread


async def test_prohibited_data_is_removed_and_personal_data_masked(
    client: httpx2.AsyncClient, engine: AsyncEngine
) -> None:
    raw = _email("Charge 4111 1111 1111 1111 and reply to pat.other@example.com")

    conversation_id = (await _deliver(client, raw)).json()["conversation_id"]

    assert await _history(engine, OUTDOOR, conversation_id) == [
        ("customer", "Charge [REDACTED_CARD] and reply to pat.other@example.com")
    ]
    async with engine.connect() as conn:
        body = await conn.scalar(
            text("SELECT body FROM messages WHERE conversation_id = :c"), {"c": conversation_id}
        )
        kinds = await conn.scalar(
            select(AuditEvent.details).where(
                AuditEvent.subject == conversation_id, AuditEvent.event == "pii.removed"
            )
        )
    assert body == "Charge [REDACTED_CARD] and reply to [EMAIL_1]"
    assert kinds == {"kinds": ["card"]}


async def test_each_store_by_its_address_and_the_same_id_at_two_stores(
    client: httpx2.AsyncClient, engine: AsyncEngine
) -> None:
    raw_home = _email("Hello Home", To=SUPPORT[HOME], Message_ID="<shared@example.com>")
    raw_outdoor = _email("Hello Outdoor", Message_ID="<shared@example.com>")
    elsewhere = _email("Hello?", To="sales@eastwind-outdoor.example")

    home = await _deliver(client, raw_home)
    outdoor = await _deliver(client, raw_outdoor)
    ignored = await _deliver(client, elsewhere)

    assert (home.json()["status"], outdoor.json()["status"]) == ("stored", "stored")
    assert (await _conversation(engine, home.json()["conversation_id"])).tenant_id == HOME
    assert (await _conversation(engine, outdoor.json()["conversation_id"])).tenant_id == OUTDOOR
    assert ignored.status_code == 202 and ignored.json() == {"status": "ignored"}
    async with engine.connect() as conn:
        refs = await conn.scalar(
            text("SELECT count(*) FROM conversations WHERE external_ref = :m"),
            {"m": _id(elsewhere)},
        )
    assert refs == 0


async def test_only_signed_recent_deliveries_are_accepted(
    client: httpx2.AsyncClient, engine: AsyncEngine
) -> None:
    raw = _email()

    wrong = await _deliver(client, raw, secret="not-the-secret")
    stale = await _deliver(client, raw, age=600)
    unsigned = await client.post("/webhooks/email/inbound", content=raw)

    assert wrong.status_code == stale.status_code == unsigned.status_code == 401
    async with engine.connect() as conn:
        assert (
            await conn.scalar(
                text("SELECT count(*) FROM email_messages WHERE message_id = :m"), {"m": _id(raw)}
            )
            == 0
        )


async def test_without_a_secret_there_is_no_inbound_email(
    engine: AsyncEngine, workflows: Workflows
) -> None:
    service = _service(engine, workflows, secret=None)
    app = create_app(Settings(_env_file=None), email=service)  # type: ignore[call-arg]
    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(transport=transport, base_url="http://api.test") as client:
        response = await _deliver(client, _email())

    assert response.status_code == 404


async def test_an_email_without_a_sender_or_too_large_is_refused(
    client: httpx2.AsyncClient,
) -> None:
    no_sender = b"To: support@eastwind-outdoor.example\nSubject: x\n\nhello\n"

    refused = await _deliver(client, no_sender)
    too_large = await _deliver(client, _email("x" * (MAX_BYTES + 1)))

    assert refused.status_code == 422
    assert too_large.status_code == 413


async def test_each_delivery_wakes_the_conversations_workflow(
    client: httpx2.AsyncClient, workflows: Workflows
) -> None:
    raw = _email()

    stored = await _deliver(client, raw)
    again = await _deliver(client, raw)

    conversation_id = stored.json()["conversation_id"]
    assert again.json() == {"status": "duplicate"}
    assert workflows.woken == [conversation_id, conversation_id]  # the repeat wakes it too


async def test_temporal_down_asks_for_the_email_again_and_the_repeat_queues_it(
    client: httpx2.AsyncClient, engine: AsyncEngine, workflows: Workflows
) -> None:
    raw = _email()
    workflows.down = True

    refused = await _deliver(client, raw)
    workflows.down = False
    again = await _deliver(client, raw)

    assert refused.status_code == 503  # stored, but not queued: the mail service retries
    assert again.status_code == 202 and again.json() == {"status": "duplicate"}
    async with engine.connect() as conn:
        conversation_id = await conn.scalar(
            text("SELECT conversation_id FROM email_messages WHERE message_id = :m"),
            {"m": _id(raw)},
        )
    assert workflows.woken == [str(conversation_id)]
    assert len(await _history(engine, OUTDOOR, str(conversation_id))) == 1  # stored once


async def test_whether_the_sender_passed_spf_and_dkim_is_stored(
    client: httpx2.AsyncClient, engine: AsyncEngine
) -> None:
    passed, spoofed, half = _email(), _email(), _email()

    await _deliver(client, passed)
    await _deliver(client, spoofed, spf="fail", dkim="fail")
    await _deliver(client, half, spf="pass", dkim="fail")

    async with engine.connect() as conn:
        rows = dict(
            (
                await conn.execute(
                    text(
                        "SELECT message_id, authenticated FROM email_messages "
                        "WHERE message_id IN (:a, :b, :c)"
                    ),
                    {"a": _id(passed), "b": _id(spoofed), "c": _id(half)},
                )
            ).all()
        )
    assert rows == {_id(passed): True, _id(spoofed): False, _id(half): False}


async def test_the_signature_covers_the_spf_and_dkim_results(client: httpx2.AsyncClient) -> None:
    raw = _email()
    timestamp = str(int(time.time()))
    # Signed as failing, then sent as passing: someone changed the results on the way.
    headers = {
        "X-Webhook-Timestamp": timestamp,
        "X-Webhook-Signature": sign(SECRET, timestamp, signed_content("fail", "fail", raw)),
        "X-Email-SPF": "pass",
        "X-Email-DKIM": "pass",
    }

    response = await client.post("/webhooks/email/inbound", content=raw, headers=headers)

    assert response.status_code == 401
