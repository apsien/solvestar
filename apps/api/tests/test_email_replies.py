"""Answering email (item 3.2): the workflow's steps against the database, with emails
delivered to the inbound endpoint, the agent with scripted model replies, and a sender that
records what it sends. The workflow around them is tested in apps/worker."""

import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from email.message import EmailMessage
from pathlib import Path

import httpx2
import pytest
from agent_fakes import (
    CUSTOMER_EMAIL,
    ORDER_ID,
    FakeSystems,
    ScriptedGateway,
    answer,
    calls,
    tool_use,
)
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from solvestar_api.agent.agent import SENDER_NOT_AUTHENTICATED, SENDER_NOT_THE_EMAIL, Agent
from solvestar_api.agent.store import AgentStore
from solvestar_api.email.replies import NOT_SENT, EmailSteps, EmailWork
from solvestar_api.email.routes import EmailService, signed_content
from solvestar_api.main import create_app
from solvestar_api.retrieval.search import Retriever
from solvestar_api.settings import Settings
from solvestar_api.tenants.config import load_tenant_configs
from solvestar_api.webhooks import sign
from solvestar_db.scope import sessions, tenant_scope
from solvestar_domain.errors import UpstreamError

pytestmark = pytest.mark.anyio

REPO_ROOT = Path(__file__).parents[3]
ALEMBIC_INI = Path(__file__).parents[1] / "alembic.ini"
TENANT = "eastwind-outdoor"
SUPPORT = "support@eastwind-outdoor.example"
SECRET = "email-secret"
TENANTS = {c.id: c for c in load_tenant_configs(REPO_ROOT / "config" / "tenants")}


@pytest.fixture(scope="module")
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def scope() -> Iterator[None]:
    with tenant_scope(TENANT):
        yield


@pytest.fixture(scope="module")
def database_url(make_database: Callable[[str], str]) -> str:
    url = make_database("solvestar_email_replies_test")
    config = Config(ALEMBIC_INI)
    config.attributes["database_url"] = url
    command.upgrade(config, "head")
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO tenants (id, name, config_version) VALUES (:id, :id, 1)"),
            {"id": TENANT},
        )
    engine.dispose()
    return url


@pytest.fixture
async def engine(database_url: str) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(database_url)
    yield engine
    await engine.dispose()


class Woken:
    async def email_arrived(self, conversation_id: uuid.UUID) -> None:
        pass


class Sender:
    """Records the emails sent; fails while `down`."""

    def __init__(self) -> None:
        self.sent: list[EmailMessage] = []
        self.down = False

    async def send(self, email: EmailMessage) -> None:
        if self.down:
            raise UpstreamError("SMTP localhost:1025: connection refused")
        self.sent.append(email)


class Setup:
    def __init__(self, engine: AsyncEngine) -> None:
        self.gateway = ScriptedGateway()
        self.systems = FakeSystems()
        self.sender = Sender()
        client = self.gateway.client()
        settings = Settings(_env_file=None, prompts_dir=REPO_ROOT / "config" / "prompts")  # type: ignore[call-arg]
        agent = Agent(
            engine,
            client,
            Retriever(engine, client, min_relevance=0.3),
            self.systems,
            TENANTS,
            settings,
        )
        self.store = AgentStore(sessions(engine))
        self.steps = EmailSteps(
            self.store, TENANTS, self.sender, agent.handle_message, agent.hand_over
        )
        app = create_app(
            Settings(_env_file=None),  # type: ignore[call-arg]
            email=EmailService(sessions(engine), TENANTS, SECRET, Woken()),
        )
        self.http = httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://api.test"
        )

    async def deliver(
        self,
        body: str,
        reply_to: str | None = None,
        sender: str = "Pat Lee <pat.lee@example.com>",
        authenticated: bool = True,
    ) -> tuple[str, str]:
        """An email to Outdoor, from Pat unless `sender` says: (its Message-ID, its
        conversation). `authenticated`: the sender passed SPF and DKIM."""
        email = EmailMessage()
        email["From"] = sender
        email["To"] = SUPPORT
        email["Subject"] = "My order"
        email["Message-ID"] = f"<{uuid.uuid4().hex}@example.com>"
        if reply_to:
            email["In-Reply-To"] = reply_to
        email.set_content(body)
        raw = email.as_bytes()
        timestamp = str(int(time.time()))
        verdict = "pass" if authenticated else "fail"
        headers = {
            "X-Webhook-Timestamp": timestamp,
            "X-Webhook-Signature": sign(SECRET, timestamp, signed_content(verdict, verdict, raw)),
            "X-Email-SPF": verdict,
            "X-Email-DKIM": verdict,
        }
        response = await self.http.post("/webhooks/email/inbound", content=raw, headers=headers)
        return str(email["Message-ID"]), response.json()["conversation_id"]

    async def work(self, conversation_id: str) -> EmailWork:
        return await self.steps.next_work(conversation_id)


@pytest.fixture
async def setup(engine: AsyncEngine) -> AsyncIterator[Setup]:
    setup = Setup(engine)
    yield setup
    await setup.http.aclose()


async def test_an_email_is_answered_by_email_in_its_thread(setup: Setup) -> None:
    setup.gateway.replies.append(answer("Hi Pat, your order is on its way."))
    message_id, conversation_id = await setup.deliver("Where is my order?")

    work = await setup.work(conversation_id)
    assert work.kind == "answer"
    await setup.steps.answer(work.email_id)
    reply = await setup.work(conversation_id)
    assert reply.kind == "send"
    await setup.steps.send(reply.email_id)

    assert (await setup.work(conversation_id)).kind == "none"
    (sent,) = setup.sender.sent
    assert sent["To"] == "Pat Lee <pat.lee@example.com>"
    assert sent["From"] == f"Eastwind Outdoor <{SUPPORT}>"
    assert (sent["Subject"], sent["In-Reply-To"], sent["References"]) == (
        "Re: My order",
        message_id,
        message_id,
    )
    plain = sent.get_body(("plain",)).get_content()  # type: ignore[union-attr]
    assert plain.startswith("Hi Pat, your order is on its way.\n\nEastwind Outdoor support")
    assert "> Where is my order?" in plain
    # The message was stored on arrival, not again by the agent's turn.
    assert await setup.store.history(uuid.UUID(conversation_id)) == [
        ("customer", "Where is my order?"),
        ("assistant", "Hi Pat, your order is on its way."),
    ]
    system = setup.gateway.resolution_requests()[0]["system"][0]["text"]
    assert "You answer the store's customers by email." in system
    assert (await setup.store.email(uuid.UUID(reply.email_id))).status == "sent"


async def test_emails_are_answered_in_the_order_they_arrived(setup: Setup) -> None:
    first, conversation_id = await setup.deliver("Where is my order?")
    await setup.deliver("Also, can I change the address?", reply_to=first)

    work = await setup.work(conversation_id)
    email = await setup.store.email(uuid.UUID(work.email_id))

    assert email.message_id == first


async def test_removed_data_is_noticed_at_the_top_of_the_reply(setup: Setup) -> None:
    setup.gateway.replies.append(answer("I can't take payments by email."))
    _, conversation_id = await setup.deliver("Charge 4111 1111 1111 1111 for express shipping")

    await setup.steps.answer((await setup.work(conversation_id)).email_id)

    reply = await setup.store.email(uuid.UUID((await setup.work(conversation_id)).email_id))
    assert (reply.body or "").startswith(
        "For your security, I removed a card number from your message. Please don't share "
        "card numbers, passwords, or ID numbers by email.\n\n"
    )
    assert (reply.body or "").endswith("\n\nI can't take payments by email.")


async def test_answering_again_does_nothing(setup: Setup) -> None:
    setup.gateway.replies.append(answer("On its way."))
    _, conversation_id = await setup.deliver("Where is my order?")
    email_id = (await setup.work(conversation_id)).email_id

    await setup.steps.answer(email_id)
    await setup.steps.answer(email_id)  # a retried step

    assert len(setup.gateway.resolution_requests()) == 1
    async with setup.store.sessions() as session:
        replies = await session.scalar(
            text(
                "SELECT count(*) FROM email_messages "
                "WHERE direction = 'outbound' AND conversation_id = :c"
            ),
            {"c": conversation_id},
        )
    assert replies == 1


async def test_a_conversation_a_person_has_gets_no_reply_from_the_ai(setup: Setup) -> None:
    first, conversation_id = await setup.deliver("I need a person")
    conversation = await setup.store.get(uuid.UUID(conversation_id))
    await setup.store.escalate(conversation, "system", "asked for a person", "summary")
    await setup.store.take_over(conversation.id, "olivia")
    await setup.steps.answer((await setup.work(conversation_id)).email_id)
    await setup.deliver("Hello?", reply_to=first)

    await setup.steps.answer((await setup.work(conversation_id)).email_id)

    assert (await setup.work(conversation_id)).kind == "none"  # answered, nothing to send
    assert setup.gateway.resolution_requests() == []


async def test_a_failed_send_stays_waiting_and_is_sent_once(setup: Setup) -> None:
    setup.gateway.replies.append(answer("On its way."))
    _, conversation_id = await setup.deliver("Where is my order?")
    await setup.steps.answer((await setup.work(conversation_id)).email_id)
    reply_id = (await setup.work(conversation_id)).email_id
    setup.sender.down = True

    with pytest.raises(UpstreamError):
        await setup.steps.send(reply_id)
    assert (await setup.work(conversation_id)).email_id == reply_id  # still to send
    setup.sender.down = False
    await setup.steps.send(reply_id)
    await setup.steps.send(reply_id)  # a retried step

    assert len(setup.sender.sent) == 1


async def test_a_reply_that_cant_be_sent_goes_to_the_team(
    setup: Setup, engine: AsyncEngine
) -> None:
    setup.gateway.replies.append(answer("On its way."))
    _, conversation_id = await setup.deliver("Where is my order?")
    await setup.steps.answer((await setup.work(conversation_id)).email_id)
    reply_id = (await setup.work(conversation_id)).email_id

    await setup.steps.send_failed(reply_id)

    assert (await setup.store.email(uuid.UUID(reply_id))).status == "failed"
    conversation = await setup.store.get(uuid.UUID(conversation_id))
    assert conversation.status == "escalated"
    (ticket,) = setup.systems.helpdesk_system.tickets.values()
    assert ticket["requester_email"] == "pat.lee@example.com"  # the team replies to them
    assert NOT_SENT in ticket["subject"]
    async with engine.connect() as conn:
        events = await conn.scalars(
            text("SELECT event FROM audit_events WHERE subject = :c"), {"c": conversation_id}
        )
        assert "email.failed" in events.all()


# Order verification by email (DESIGN.md §14.2, item 3.2 part B): the order's email must be
# the sender's, and the sender must have passed SPF and DKIM.

OLIVIA = f"Olivia Johnson <{CUSTOMER_EMAIL}>"  # the fake store's customer, who placed ORDER_ID


def _verify(email: str = CUSTOMER_EMAIL) -> object:
    return calls(tool_use("verify_order", {"order_id": ORDER_ID, "email": email}, "toolu_v"))


def _result(setup: Setup, tool_id: str) -> str:
    request = setup.gateway.resolution_requests()[-1]
    return next(
        block["content"]
        for message in request["messages"]
        if isinstance(message["content"], list)
        for block in message["content"]
        if block.get("type") == "tool_result" and block["tool_use_id"] == tool_id
    )


async def _answer(setup: Setup, conversation_id: str) -> None:
    await setup.steps.answer((await setup.work(conversation_id)).email_id)


async def test_an_authenticated_sender_verifies_their_order_by_writing_from_its_email(
    setup: Setup,
) -> None:
    setup.gateway.replies += [_verify(), answer("Your order is on its way.")]
    _, conversation_id = await setup.deliver(f"Where is {ORDER_ID}?", sender=OLIVIA)

    await _answer(setup, conversation_id)

    assert _result(setup, "toolu_v").startswith("Verified: the customer placed order")
    first = setup.gateway.resolution_requests()[0]["messages"][-1]["content"][-1]["text"]
    assert first == f"From: {OLIVIA}\n\nWhere is {ORDER_ID}?"  # the model sees who wrote
    assert await setup.store.is_verified(uuid.UUID(conversation_id), ORDER_ID)


async def test_a_sender_who_failed_the_checks_cant_verify_an_order(
    setup: Setup, engine: AsyncEngine
) -> None:
    setup.gateway.replies += [_verify(), answer("I'll send you a code instead.")]
    _, conversation_id = await setup.deliver(
        f"Where is {ORDER_ID}?", sender=OLIVIA, authenticated=False
    )

    await _answer(setup, conversation_id)

    assert _result(setup, "toolu_v") == SENDER_NOT_AUTHENTICATED
    assert not await setup.store.is_verified(uuid.UUID(conversation_id), ORDER_ID)
    assert await setup.store.verification_failures(uuid.UUID(conversation_id)) == 0  # no guess


async def test_an_order_email_other_than_the_senders_cant_verify_it(setup: Setup) -> None:
    setup.gateway.replies += [_verify(), answer("I'll send you a code instead.")]
    # Pat writes, authenticated, giving Olivia's address: the order isn't looked at.
    _, conversation_id = await setup.deliver(f"Where is {ORDER_ID}? It's {CUSTOMER_EMAIL}")

    await _answer(setup, conversation_id)

    assert _result(setup, "toolu_v") == SENDER_NOT_THE_EMAIL
    assert not await setup.store.is_verified(uuid.UUID(conversation_id), ORDER_ID)


async def test_a_one_time_code_comes_back_in_a_reply(setup: Setup) -> None:
    send = tool_use("send_verification_code", {"email": CUSTOMER_EMAIL}, "toolu_s")
    setup.gateway.replies += [calls(send), answer("Please reply with the code.")]
    first, conversation_id = await setup.deliver("Show me my orders", sender=OLIVIA)
    await _answer(setup, conversation_id)
    (_, code, _) = setup.systems.notifications_system.sent[-1]
    check = tool_use("check_verification_code", {"code": code}, "toolu_c")
    setup.gateway.replies += [calls(check), answer("You're verified.")]

    await setup.deliver(
        f"Here it is: {code}\n\nOn Fri, Eastwind wrote:\n> Please reply with the code.",
        reply_to=first,
        sender=OLIVIA,
    )
    await _answer(setup, conversation_id)

    assert "Verified" in _result(setup, "toolu_c")
    assert await setup.store.account_customer_id(uuid.UUID(conversation_id)) is not None
