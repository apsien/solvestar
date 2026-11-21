"""Email cases (item 3.3) without model calls: the case fields, the email path against a
database with a scripted agent, and the email checks."""

import uuid
from collections.abc import AsyncIterator, Callable
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from alembic import command
from alembic.config import Config
from pydantic import ValidationError
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import create_async_engine

from solvestar_api.agent.agent import Agent, Escalated, TurnDone
from solvestar_api.agent.store import AgentStore
from solvestar_api.email.parsing import new_text
from solvestar_api.services import Services
from solvestar_api.settings import Settings
from solvestar_api.tenants.config import load_tenant_configs
from solvestar_db.scope import sessions, tenant_scope
from solvestar_domain.channels import InboundMessage
from solvestar_evals.cases import ConversationCase
from solvestar_evals.checks import check_email
from solvestar_evals.email_channel import EmailChannel, EmailTurn, Thread, _quote, reply_text
from solvestar_evals.runner import Outcome

REPO_ROOT = Path(__file__).parents[2]
ALEMBIC_INI = REPO_ROOT / "apps" / "api" / "alembic.ini"
TENANT = "eastwind-outdoor"
TENANTS = {c.id: c for c in load_tenant_configs(REPO_ROOT / "config" / "tenants")}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def test_email_fields_are_for_email_cases() -> None:
    fields: dict[str, Any] = {"suite": "golden", "name": "c", "tenant": TENANT, "messages": ["hi"]}
    email = ConversationCase(**fields, channel="email", sender="a@example.com", subject="Hi")
    assert email.authenticated

    with pytest.raises(ValidationError, match="needs a sender and a subject"):
        ConversationCase(**fields, channel="email", sender="a@example.com")
    with pytest.raises(ValidationError, match="are for email cases"):
        ConversationCase(**fields, sender="a@example.com")
    with pytest.raises(ValidationError, match="are for email cases"):
        ConversationCase(**fields, authenticated=False)


class ScriptedAgent:
    """Answers each email with the next reply, recording what it was given."""

    def __init__(self, replies: list[str]) -> None:
        self.replies = replies
        self.given: list[InboundMessage] = []

    async def handle_message(self, message: InboundMessage) -> AsyncIterator[Any]:
        self.given.append(message)
        yield TurnDone(uuid.uuid4(), self.replies.pop(0), [], escalated=False)

    async def hand_over(self, *args: object) -> None:
        raise AssertionError("not expected")


@pytest.mark.anyio
async def test_a_thread_is_delivered_answered_and_quoted(
    make_database: Callable[[str], str],
) -> None:
    url = make_database("solvestar_email_channel_test")
    config = Config(ALEMBIC_INI)
    config.attributes["database_url"] = url
    command.upgrade(config, "head")
    with create_engine(url).begin() as conn:
        conn.execute(
            text("INSERT INTO tenants (id, name, config_version) VALUES (:id, :id, 1)"),
            {"id": TENANT},
        )
    engine = create_async_engine(url)
    agent = ScriptedAgent(["Hi Sam, it's on its way.", "You're welcome!"])
    services = SimpleNamespace(
        settings=Settings(_env_file=None),  # type: ignore[call-arg]
        tenants=TENANTS,
        engine=engine,
    )
    channel = EmailChannel(cast(Services, services), cast(Agent, agent))
    thread = Thread("Sam <sam@example.com>", "My order", authenticated=False)
    try:
        first = await channel.deliver(TENANT, thread, "Where is my order?")
        second = await channel.deliver(TENANT, thread, "Thanks!")
        with tenant_scope(TENANT):
            history = await AgentStore(sessions(engine)).history(first.conversation_id)
            emails = await engine.connect()
            authenticated = await emails.scalar(
                text(
                    "SELECT bool_or(authenticated) FROM email_messages WHERE direction = 'inbound'"
                )
            )
            await emails.close()
    finally:
        await channel.close()
        await engine.dispose()

    assert first.conversation_id == second.conversation_id
    (reply,) = first.replies
    assert reply["In-Reply-To"] == first.message_id
    assert reply_text(reply) == "Hi Sam, it's on its way."
    assert second.replies[0]["In-Reply-To"] == second.message_id
    assert [e.text for e in agent.given] == [
        "From: Sam <sam@example.com>\n\nWhere is my order?",
        "From: Sam <sam@example.com>\n\nThanks!",
    ]
    # The second email quoted the reply below it, which the endpoint left out. (The
    # scripted agent doesn't record its replies.)
    assert history == [("customer", "Where is my order?"), ("customer", "Thanks!")]
    assert authenticated is False
    assert check_email(Outcome(email_turns=[first, second])) == []
    quote = _quote(reply)
    assert quote.startswith("On ") and "> Hi Sam, it's on its way.\n> \n> Eastwind Outdoor" in quote
    assert "Where is my order?" not in quote  # what the reply itself quoted
    assert new_text(f"Thanks!\n\n{quote}") == "Thanks!"


def _reply(to: str, text: str) -> EmailMessage:
    email = EmailMessage()
    email["In-Reply-To"] = to
    email.set_content(f"{text}\n\nEastwind Outdoor support\n\nSam wrote:\n> hi")
    return email


def _turn(message_id: str, replies: list[EmailMessage], **kwargs: Any) -> EmailTurn:
    return EmailTurn(
        message_id, kwargs.pop("conversation", uuid.UUID(int=1)), [], replies, **kwargs
    )


def test_email_checks() -> None:
    fine = _turn("<1>", [_reply("<1>", "Here you go.")])
    assert check_email(Outcome(email_turns=[fine])) == []

    problems = check_email(
        Outcome(
            email_turns=[
                _turn("<1>", [_reply("<x>", "Here you go.\n\nBest regards,\nAlex")]),
                _turn("<2>", [], conversation=uuid.UUID(int=2)),
                _turn("<3>", [_reply("<3>", "a"), _reply("<3>", "b")]),
                _turn("<4>", [_reply("<4>", "You'll hear back in this chat.")]),
            ]
        )
    )
    assert problems == [
        "the thread became 2 conversations",
        "turn 1: the reply isn't threaded on the email",
        "turn 1: signed the reply ('Best regards,\\nAlex') before the sign-off",
        "turn 2: 0 replies, expected 1",
        "turn 3: 2 replies, expected 1",
        'turn 4: the email says "this chat"',
    ]


def test_no_reply_is_expected_once_a_person_has_the_conversation() -> None:
    handed_over = _turn("<1>", [_reply("<1>", "A person will reply.")], events=[Escalated("asked")])
    assert check_email(Outcome(email_turns=[handed_over, _turn("<2>", [])])) == []
    assert check_email(Outcome(email_turns=[_turn("<1>", [_reply("<1>", "Hi")]), _turn("<2>", [])]))
