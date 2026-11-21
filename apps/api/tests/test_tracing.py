"""Tracing (item 4.1): one trace follows a conversation turn end to end. A chat message goes
through the api's chat endpoint and the real gateway app (both in-process, the gateway with
a scripted model platform), against a database; an email goes through the inbound endpoint
and is answered and sent later, outside the request, in the same trace."""

import asyncio
import contextvars
import json
import os
import time
import uuid
from collections.abc import AsyncIterator, Callable
from decimal import Decimal
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import httpx2
import pytest
import redis.asyncio as redis
from agent_fakes import TRIAGE_OK, FakeSystems, ScriptedGateway, answer
from alembic import command
from alembic.config import Config
from gateway_fakes import FakePlatform, message, stream_events
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import create_engine
from sqlalchemy import text as sql
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

import solvestar_telemetry as telemetry
from solvestar_api.agent.agent import Agent
from solvestar_api.agent.store import AgentStore
from solvestar_api.chat.guard import ChatGuard
from solvestar_api.chat.routes import WIDGET_KEY_HEADER, ChatService
from solvestar_api.email.replies import EmailSteps
from solvestar_api.email.routes import EmailService, signed_content
from solvestar_api.gateway import GatewayClient
from solvestar_api.main import create_app
from solvestar_api.retrieval.search import Retriever
from solvestar_api.settings import Settings
from solvestar_api.tenants.config import load_tenant_configs
from solvestar_api.webhooks import sign
from solvestar_db.scope import sessions, tenant_scope
from solvestar_gateway.config import (
    Budgets,
    GatewayConfig,
    ModelPrice,
    Pricing,
    Route,
    Target,
    TenantSettings,
)
from solvestar_gateway.executor import CallRecord, Executor
from solvestar_gateway.main import create_app as create_gateway_app
from solvestar_gateway.settings import Settings as GatewaySettings

pytestmark = pytest.mark.anyio

REPO_ROOT = Path(__file__).parents[3]
ALEMBIC_INI = Path(__file__).parents[1] / "alembic.ini"
REDIS_URL = os.environ.get("TEST_REDIS_URL", "redis://localhost:6379/0")
TENANTS = {c.id: c for c in load_tenant_configs(REPO_ROOT / "config" / "tenants")}
OUTDOOR = "eastwind-outdoor"
OUTDOOR_KEY = TENANTS[OUTDOOR].chat.widget_key  # type: ignore[union-attr]
SECRET = "email-secret"
CUSTOMER_TEXT = "Hi, can I return boots I wore once? I'm jo.park@example.com"


@pytest.fixture(scope="module")
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="module")
def database_url(make_database: Callable[[str], str]) -> str:
    url = make_database("solvestar_tracing_test")
    config = Config(ALEMBIC_INI)
    config.attributes["database_url"] = url
    command.upgrade(config, "head")
    engine = create_engine(url)
    with engine.begin() as conn:
        for tenant_id in TENANTS:
            conn.execute(
                sql("INSERT INTO tenants (id, name, config_version) VALUES (:id, :id, 1)"),
                {"id": tenant_id},
            )
    engine.dispose()
    return url


@pytest.fixture
async def engine(database_url: str) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(database_url)
    telemetry.instrument_engine(engine)
    yield engine
    await engine.dispose()


@pytest.fixture
async def guard() -> AsyncIterator[ChatGuard]:
    client = redis.Redis.from_url(REDIS_URL)
    try:
        await client.ping()
    except redis.ConnectionError:
        await client.aclose()
        if os.environ.get("CI"):
            raise
        pytest.skip("Redis is not running; start it with `make up`")
    prefix = f"test-tracing-{uuid.uuid4().hex[:8]}:"
    yield ChatGuard(client, prefix)
    keys = [key async for key in client.scan_iter(f"{prefix}*")]
    if keys:
        await client.delete(*keys)
    await client.aclose()


def _gateway_executor() -> Executor:
    """The gateway's executor with a scripted platform: triage's answer, then a reply."""
    route = {"timeout_s": 5.0, "max_tokens": 256}
    price = ModelPrice(input=Decimal(1), output=Decimal(2))
    config = GatewayConfig(
        routes={
            "triage": Route(primary=Target(platform="anthropic", model="triage-model"), **route),
            "resolution": Route(primary=Target(platform="anthropic", model="reply-model"), **route),
        },
        pricing=Pricing(
            cache_write_multipliers={"5m": Decimal("1.25"), "1h": Decimal(2)},
            models={"triage-model": price, "reply-model": price},
        ),
    )
    platform = FakePlatform(
        script={
            "triage-model": [message(json.dumps(TRIAGE_OK))],
            "reply-model": [stream_events("Boots worn outdoors can't be returned, sorry.")],
        }
    )

    async def meter(record: CallRecord) -> None:
        pass

    return Executor(
        config, {"anthropic": platform}, meter, tenants={OUTDOOR: TenantSettings(budgets=Budgets())}
    )


class OwnProcess:
    """An ASGI app run as if in its own process: none of the caller's context, so only the
    request's headers can carry the trace (in-process, the caller's span would leak in)."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        await asyncio.create_task(self.app(scope, receive, send), context=contextvars.Context())


PAYLOADS = ("langfuse.observation.input", "langfuse.observation.output")


def _attributes(spans: list[ReadableSpan]) -> str:
    """Every span's attributes but llm.call's payloads, which go to Langfuse only (the
    collector deletes them from what goes to Tempo)."""
    return json.dumps(
        [{k: v for k, v in (span.attributes or {}).items() if k not in PAYLOADS} for span in spans],
        default=str,
    )


def _parent_names(span: ReadableSpan, by_id: dict[int, ReadableSpan]) -> list[str]:
    names = []
    while span.parent is not None and span.parent.span_id in by_id:
        span = by_id[span.parent.span_id]
        names.append(span.name)
    return names


async def test_a_chat_turn_is_one_trace_through_the_gateway(
    engine: AsyncEngine, guard: ChatGuard, spans: InMemorySpanExporter
) -> None:
    gateway_app = create_gateway_app(
        GatewaySettings(_env_file=None),
        executor=_gateway_executor(),  # type: ignore[call-arg]
    )
    settings = Settings(prompts_dir=REPO_ROOT / "config" / "prompts")
    async with (
        gateway_app.router.lifespan_context(gateway_app),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=OwnProcess(gateway_app)),
            base_url="http://gateway",
            event_hooks=telemetry.HTTP_HOOKS,
        ) as gateway_http,
    ):
        gateway = GatewayClient(gateway_http)
        agent = Agent(
            engine, gateway, Retriever(engine, gateway, 0.3), FakeSystems(), TENANTS, settings
        )
        service = ChatService(agent, AgentStore(sessions(engine)), guard, TENANTS, settings)
        app = create_app(settings, chat=service)
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://api.test"
        ) as client:
            headers = {WIDGET_KEY_HEADER: OUTDOOR_KEY}
            ref = (await client.post("/chat/sessions", headers=headers)).json()["conversation"]
            spans.clear()  # the turn only
            response = await client.post(
                "/chat/messages", json={"conversation": ref, "text": CUSTOMER_TEXT}, headers=headers
            )
            assert "can't be returned" in response.text
            await service.finish_turns()

    finished = list(spans.get_finished_spans())
    by_id = {span.context.span_id: span for span in finished}
    assert len({span.context.trace_id for span in finished}) == 1  # one trace
    request = next(s for s in finished if s.name == "POST /chat/messages")
    assert request.parent is None  # it starts the trace

    turn = next(s for s in finished if s.name == "conversation.turn")
    assert dict(turn.attributes or {}) == {
        "tenant": OUTDOOR,
        "channel": "chat",
        "stage": "production",
        "intent": "returns_refunds",
        "conversation_id": str(turn.attributes["conversation_id"]),  # type: ignore[index]
        "outcome": "answered",
    }
    step = next(s for s in finished if s.name == "agent.step")
    assert (step.attributes or {})["step"] == 1
    calls = [s for s in finished if s.name == "llm.call"]
    assert sorted((s.attributes or {})["route"] for s in calls) == ["resolution", "triage"]
    for call in calls:
        # In the gateway, under its request, under the api's turn.
        parents = _parent_names(call, by_id)
        assert parents[0].startswith("POST /v1/generate")
        assert "conversation.turn" in parents and parents[-1] == "POST /chat/messages"
    reply = next(s for s in calls if (s.attributes or {})["route"] == "resolution")
    assert (reply.attributes or {})["model"] == "reply-model"
    assert (reply.attributes or {})["tokens.output"] == 20
    assert "ttft_ms" in (reply.attributes or {})
    assert any(s.name.startswith(("INSERT", "SELECT")) for s in finished)  # the queries
    assert not any(s.name.endswith(("http send", "http receive")) for s in finished)
    # No message text or contact details in any span.
    assert "jo.park@example.com" not in _attributes(finished)
    assert "boots" not in _attributes(finished).lower()
    # The model calls' prompts and completions, for Langfuse: masked.
    prompt = str((reply.attributes or {})["langfuse.observation.input"])
    assert "can I return boots" in prompt and "[EMAIL]" in prompt
    assert "jo.park@example.com" not in prompt
    completion = str((reply.attributes or {})["langfuse.observation.output"])
    assert "can't be returned" in completion
    assert (reply.attributes or {})["langfuse.session.id"] == turn.attributes["conversation_id"]  # type: ignore[index]


async def test_an_email_is_answered_and_sent_in_the_trace_it_arrived_in(
    engine: AsyncEngine,
    spans: InMemorySpanExporter,
    metrics: Callable[[str], list[tuple[dict[str, Any], float]]],
) -> None:
    gateway = ScriptedGateway(replies=[answer("Hi Jo, boots worn outdoors can't be returned.")])
    client = gateway.client()
    settings = Settings(_env_file=None, prompts_dir=REPO_ROOT / "config" / "prompts")  # type: ignore[call-arg]
    agent = Agent(engine, client, Retriever(engine, client, 0.3), FakeSystems(), TENANTS, settings)
    store = AgentStore(sessions(engine))
    sent: list[EmailMessage] = []

    class Sender:
        async def send(self, email: EmailMessage) -> None:
            sent.append(email)

    class Woken:
        async def email_arrived(self, conversation_id: uuid.UUID) -> None:
            pass

    steps = EmailSteps(store, TENANTS, Sender(), agent.handle_message, agent.hand_over)
    app = create_app(settings, email=EmailService(sessions(engine), TENANTS, SECRET, Woken()))
    email = EmailMessage()
    email["From"] = "Jo Park <jo.park@example.com>"
    email["To"] = "support@eastwind-outdoor.example"
    email["Subject"] = "Return"
    email["Message-ID"] = f"<{uuid.uuid4().hex}@example.com>"
    email.set_content("Can I return boots I wore once?")
    raw = email.as_bytes()
    timestamp = str(int(time.time()))
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://api.test"
    ) as http:
        response = await http.post(
            "/webhooks/email/inbound",
            content=raw,
            headers={
                "X-Webhook-Timestamp": timestamp,
                "X-Webhook-Signature": sign(SECRET, timestamp, signed_content("pass", "pass", raw)),
                "X-Email-SPF": "pass",
                "X-Email-DKIM": "pass",
            },
        )
    conversation_id = response.json()["conversation_id"]

    # Later, outside the request: as the conversation's workflow runs it.
    with tenant_scope(OUTDOOR):
        work = await steps.next_work(conversation_id)
        await steps.answer(work.email_id)
        work = await steps.next_work(conversation_id)
        await steps.send(work.email_id)

    assert len(sent) == 1
    finished = list(spans.get_finished_spans())
    request = next(s for s in finished if s.name == "POST /webhooks/email/inbound")
    answered = next(s for s in finished if s.name == "email.answer")
    turn = next(s for s in finished if s.name == "conversation.turn")
    sending = next(s for s in finished if s.name == "email.send")
    trace_id = request.context.trace_id
    assert {s.context.trace_id for s in (answered, turn, sending)} == {trace_id}
    assert answered.parent is not None and answered.parent.span_id == request.context.span_id
    assert (turn.attributes or {})["channel"] == "email"
    assert "jo.park@example.com" not in _attributes(finished)
    # From its arrival to its answer, for the email SLO (Project Plan §3.3).
    assert metrics("email.answer.latency") == [({"tenant": OUTDOOR}, 1)]
