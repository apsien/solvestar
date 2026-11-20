"""Helpdesk webhooks (DESIGN.md §11): a signed call for a ticket of an escalated
conversation wakes its workflow; anything unsigned, stale, or for another store's ticket
changes nothing. And the simulated helpdesk signs its calls the way SolveStar checks them."""

import json
import time
import uuid
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx2
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from eastwind_mock.main import _send_webhook
from eastwind_mock.settings import Webhook
from solvestar_api.agent.store import AgentStore
from solvestar_api.main import create_app
from solvestar_api.settings import Settings
from solvestar_api.webhooks import WebhookService, sign
from solvestar_db.models import Conversation
from solvestar_db.scope import sessions, tenant_scope

pytestmark = pytest.mark.anyio

ALEMBIC_INI = Path(__file__).parents[1] / "alembic.ini"
OUTDOOR, HOME = "eastwind-outdoor", "eastwind-home"
SECRETS = {OUTDOOR: "outdoor-secret", HOME: "home-secret"}


@pytest.fixture(scope="module")
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="module")
def database_url(make_database: Callable[[str], str]) -> str:
    url = make_database("solvestar_webhooks_test")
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
    def __init__(self) -> None:
        self.events: list[tuple[uuid.UUID, str]] = []

    async def conversation_event(self, conversation_id: uuid.UUID, event: str) -> None:
        self.events.append((conversation_id, event))


@pytest.fixture
def workflows() -> Workflows:
    return Workflows()


@pytest.fixture
async def client(engine: AsyncEngine, workflows: Workflows) -> AsyncIterator[httpx2.AsyncClient]:
    service = WebhookService(sessions(engine), SECRETS, workflows)  # type: ignore[arg-type]
    app = create_app(Settings(_env_file=None), webhooks=service)  # type: ignore[call-arg]
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://api.test"
    ) as client:
        yield client


async def _escalated(engine: AsyncEngine, tenant_id: str, ticket: str) -> Conversation:
    store = AgentStore(sessions(engine))
    with tenant_scope(tenant_id):
        conversation = await store.conversation(tenant_id, "chat", f"c-{uuid.uuid4().hex}")
        await store.escalate(conversation, "system", "asked for a person", "summary")
        await store.set_ticket(conversation, ticket)
    return conversation


def _ticket() -> str:
    return str(uuid.uuid4().int % 10**9)


async def _call(
    client: httpx2.AsyncClient,
    tenant: str,
    ticket: str,
    secret: str | None = None,
    timestamp: int | None = None,
) -> httpx2.Response:
    body = json.dumps({"ticket_id": ticket, "event": "ticket.status_changed"}).encode()
    stamp = str(timestamp if timestamp is not None else int(time.time()))
    headers = {
        "Content-Type": "application/json",
        "X-Webhook-Timestamp": stamp,
        "X-Webhook-Signature": sign(secret or SECRETS.get(tenant, "x"), stamp, body),
    }
    return await client.post(f"/webhooks/helpdesk/{tenant}", content=body, headers=headers)


async def test_a_signed_call_wakes_the_conversations_workflow(
    client: httpx2.AsyncClient, engine: AsyncEngine, workflows: Workflows
) -> None:
    ticket = _ticket()
    conversation = await _escalated(engine, OUTDOOR, ticket)

    response = await _call(client, OUTDOOR, ticket)

    assert response.status_code == 202 and response.json() == {"status": "accepted"}
    assert workflows.events == [(conversation.id, "ticket_changed")]


@pytest.mark.parametrize(
    ("secret", "age"),
    [("wrong-secret", 0), (None, 600)],
    ids=["wrong-signature", "too-old"],
)
async def test_an_unsigned_or_stale_call_is_refused(
    client: httpx2.AsyncClient,
    engine: AsyncEngine,
    workflows: Workflows,
    secret: str | None,
    age: int,
) -> None:
    ticket = _ticket()
    await _escalated(engine, OUTDOOR, ticket)

    response = await _call(client, OUTDOOR, ticket, secret, int(time.time()) - age)
    unsigned = await client.post(
        f"/webhooks/helpdesk/{OUTDOOR}", json={"ticket_id": ticket, "event": "x"}
    )

    assert response.status_code == unsigned.status_code == 401
    assert workflows.events == []


async def test_another_stores_ticket_or_an_unknown_tenant_changes_nothing(
    client: httpx2.AsyncClient, engine: AsyncEngine, workflows: Workflows
) -> None:
    ticket = _ticket()
    await _escalated(engine, HOME, ticket)

    as_outdoor = await _call(client, OUTDOOR, ticket)  # signed with Outdoor's own secret
    unknown = await _call(client, "acme", ticket)

    assert as_outdoor.status_code == 202 and as_outdoor.json() == {"status": "ignored"}
    assert unknown.status_code == 404
    assert workflows.events == []


def test_the_simulated_helpdesk_signs_as_solvestar_checks(monkeypatch: Any) -> None:
    sent: list[Any] = []

    class Response:
        def __enter__(self) -> "Response":
            return self

        def __exit__(self, *args: object) -> None:
            pass

    def urlopen(request: Any, timeout: float) -> Response:
        sent.append(request)
        return Response()

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    webhook = Webhook(url="http://api.test/webhooks/helpdesk/eastwind-outdoor", secret="s3cret")

    _send_webhook(webhook, {"ticket_id": "5001", "event": "comment.added"})

    (request,) = sent
    headers = {name.lower(): value for name, value in request.header_items()}
    expected = sign("s3cret", headers["x-webhook-timestamp"], request.data)
    assert headers["x-webhook-signature"] == expected
    assert json.loads(request.data) == {"ticket_id": "5001", "event": "comment.added"}
