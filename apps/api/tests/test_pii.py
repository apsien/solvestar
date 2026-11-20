"""PII end to end (DESIGN.md §15), with the test set in libs/pii/tests/corpus.yaml. Model
replies are scripted.

Prohibited data (item 2.7's acceptance test): each value goes through a conversation,
answered, handed to the support team, and written to again while escalated. Afterwards it
is in no table, no model call, no helpdesk ticket, and no log line; the customer was told
it was removed.

Personal data: each email and phone number goes through the same conversation, with the
model repeating it. Afterwards it is in no table as written and no log line, but the model
got it, the ticket has it, and the history reads as written."""

import json
import logging
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path

import pytest
import yaml
from agent_fakes import FakeSystems, ScriptedGateway, answer
from alembic import command
from alembic.config import Config
from sqlalchemy import LargeBinary, create_engine, inspect, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from solvestar_api.agent.agent import Agent, AgentEvent, Notice, TurnDone
from solvestar_api.agent.store import AgentStore
from solvestar_api.retrieval.search import Retriever
from solvestar_api.settings import Settings
from solvestar_api.tenants.config import load_tenant_configs
from solvestar_db.scope import sessions, tenant_scope
from solvestar_domain.channels import InboundMessage
from solvestar_pii import logs

pytestmark = pytest.mark.anyio

REPO_ROOT = Path(__file__).parents[3]
ALEMBIC_INI = Path(__file__).parents[1] / "alembic.ini"
TENANT = "eastwind-outdoor"
CORPUS = yaml.safe_load((REPO_ROOT / "libs" / "pii" / "tests" / "corpus.yaml").read_text())


@pytest.fixture(scope="module")
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def scope() -> Iterator[None]:
    with tenant_scope(TENANT):
        yield


@pytest.fixture(scope="module")
def database_url(make_database: Callable[[str], str]) -> str:
    url = make_database("solvestar_pii_test")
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


@pytest.fixture(autouse=True)
def redacted_logs() -> Iterator[None]:
    original = logging.getLogRecordFactory()
    logs.install()
    yield
    logging.setLogRecordFactory(original)


def _agent(engine: AsyncEngine, gateway: ScriptedGateway, systems: FakeSystems) -> Agent:
    client = gateway.client()
    return Agent(
        engine,
        client,
        Retriever(engine, client, min_relevance=0.3),
        systems,
        {c.id: c for c in load_tenant_configs(REPO_ROOT / "config" / "tenants")},
        Settings(prompts_dir=REPO_ROOT / "config" / "prompts"),
    )


async def _turn(agent: Agent, ref: str, message: str, person: bool = False) -> list[AgentEvent]:
    inbound = InboundMessage(
        tenant_id=TENANT, channel="chat", conversation_ref=ref, text=message, wants_person=person
    )
    return [event async for event in agent.handle_message(inbound)]


def _everything_stored(url: str) -> str:
    """Every row of every table, as text; byte columns (encrypted ones) as text too, which
    JSON would show only as hex."""
    engine = create_engine(url)
    with engine.connect() as conn:
        schema = inspect(conn)
        rows: list[str] = []
        for table in schema.get_table_names():
            rows += conn.scalars(text(f'SELECT row_to_json(t)::text FROM "{table}" t'))
            for column in schema.get_columns(table):
                if isinstance(column["type"], LargeBinary):
                    name = column["name"]
                    rows += conn.scalars(
                        text(
                            f'SELECT convert_from("{name}", \'UTF8\') FROM "{table}" '
                            f'WHERE "{name}" IS NOT NULL'
                        )
                    )
    engine.dispose()
    return "\n".join(rows)


def _forms(value: str) -> list[str]:
    """The value as typed, and its digits alone (in case something stripped the spaces)."""
    digits = "".join(c for c in value if c.isdigit())
    return [value, *([digits] if len(digits) >= 9 else [])]


async def test_prohibited_data_never_reaches_storage_models_tickets_or_logs(
    engine: AsyncEngine, database_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    gateway = ScriptedGateway()
    systems = FakeSystems()
    agent = _agent(engine, gateway, systems)
    notices: list[str] = []
    with caplog.at_level(logging.DEBUG):
        for case in CORPUS["prohibited"]:
            ref = f"pii-{uuid.uuid4().hex[:8]}"
            gateway.replies.append(answer("Thanks, let me look into that."))
            first = await _turn(agent, ref, case["text"])
            await _turn(agent, ref, "", person=True)  # handed to the team: a ticket
            later = await _turn(agent, ref, f"Also: {case['text']}")  # added to the ticket
            notices += [e.text for e in [*first, *later] if isinstance(e, Notice)]
            logging.getLogger("solvestar.test").warning("Customer wrote: %s", case["text"])

    stored = _everything_stored(database_url)
    sent = json.dumps(gateway.requests)
    tickets = json.dumps(systems.helpdesk_system.tickets, default=str)
    logged = caplog.text
    for case in CORPUS["prohibited"]:
        # A short code ("cvv 123") would match unrelated text (ids, times): for those, the
        # sentence that holds it must be gone.
        long = [v for v in case["values"] if len(v.split()[-1]) >= 6]
        searched = [form for value in long for form in _forms(value)]
        if len(long) < len(case["values"]):
            searched.append(case["text"])
        for form in searched:
            where = [
                name
                for name, haystack in [
                    ("storage", stored),
                    ("model calls", sent),
                    ("tickets", tickets),
                    ("logs", logged),
                ]
                if form in haystack
            ]
            assert not where, f"{form!r} from {case['text']!r} reached {where}"
    assert len(notices) == 2 * len(CORPUS["prohibited"])  # told each time
    assert all(n.startswith("For your security, I removed") for n in notices)


async def test_the_customer_is_told_and_the_rest_of_the_message_is_kept(
    engine: AsyncEngine,
) -> None:
    gateway = ScriptedGateway(replies=[answer("I can help with order EO-101631.")])
    agent = _agent(engine, gateway, FakeSystems())

    events = await _turn(
        agent, "pii-told", "Order EO-101631: card 4111 1111 1111 1111, password: hunter2"
    )

    notice, done = events[0], events[-1]
    assert isinstance(notice, Notice) and isinstance(done, TurnDone)
    assert notice.text == (
        "For your security, I removed a card number and a password from your message. Please "
        "don't share card numbers, passwords, or ID numbers in this chat."
    )
    (resolution,) = gateway.resolution_requests()
    last = resolution["messages"][-1]["content"][-1]["text"]
    assert last == "Order EO-101631: card [REDACTED_CARD], password: [REDACTED_PASSWORD]"


async def test_a_message_without_prohibited_data_gets_no_notice(engine: AsyncEngine) -> None:
    gateway = ScriptedGateway(replies=[answer("Sure.")])
    agent = _agent(engine, gateway, FakeSystems())

    events = await _turn(agent, "pii-none", "My order EO-101631, code 482913, call 415-555-0132")

    assert not any(isinstance(event, Notice) for event in events)


async def test_personal_data_is_stored_masked_and_encrypted_but_reaches_who_needs_it(
    engine: AsyncEngine, database_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    gateway = ScriptedGateway()
    systems = FakeSystems()
    agent = _agent(engine, gateway, systems)
    store = AgentStore(sessions(engine))
    histories: dict[str, list[tuple[str, str]]] = {}
    with caplog.at_level(logging.DEBUG):
        for case in CORPUS["personal"]:
            ref = f"pii-{uuid.uuid4().hex[:8]}"
            gateway.replies.append(answer(f"Noted: {', '.join(case['values'])}."))
            done = (await _turn(agent, ref, case["text"]))[-1]
            await _turn(agent, ref, "", person=True)  # handed to the team: a ticket
            await _turn(agent, ref, f"Also: {case['text']}")  # added to the ticket
            logging.getLogger("solvestar.test").warning("Customer wrote: %s", case["text"])
            assert isinstance(done, TurnDone)
            histories[case["text"]] = await store.history(done.conversation_id)

    stored = _everything_stored(database_url)
    sent = json.dumps(gateway.requests)
    tickets = json.dumps(systems.helpdesk_system.tickets, default=str)
    for case in CORPUS["personal"]:
        for value in case["values"]:
            assert value not in stored, f"{value!r} stored as written"
            assert value not in caplog.text, f"{value!r} logged"
            assert value in sent, f"{value!r} didn't reach the model"
            assert value in tickets, f"{value!r} isn't in the ticket"
        assert histories[case["text"]][0] == ("customer", case["text"])
        assert ("assistant", f"Noted: {', '.join(case['values'])}.") in histories[case["text"]]
    assert "[EMAIL_1]" in stored and "[PHONE_1]" in stored


async def test_audit_details_have_emails_and_phone_numbers_masked(
    engine: AsyncEngine, database_url: str
) -> None:
    store = AgentStore(sessions(engine))
    conversation = await store.conversation(TENANT, "chat", f"pii-{uuid.uuid4().hex[:8]}")

    await store.escalate(
        conversation,
        "ai",
        "Wants a call back on 415-555-0132",
        "Customer jane.doe@example.com asked about order EO-101631.",
    )

    assert await store.escalation(conversation.id) == {
        "reason": "Wants a call back on [PHONE]",
        "summary": "Customer [EMAIL] asked about order EO-101631.",
    }
    assert (await store.history(conversation.id))[-1] == (
        "system",
        "Handed to the support team: Wants a call back on 415-555-0132",
    )
