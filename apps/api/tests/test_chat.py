"""The chat endpoint: widget keys, sessions, streamed replies, history, limits, and failures.
Model replies are scripted; rate limits and locks use the local Redis (skipped if it is
not running, like the database tests)."""

import asyncio
import json
import os
import uuid
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest
import redis.asyncio as redis
from agent_fakes import FakeSystems, ScriptedGateway, answer, calls, tool_use
from alembic import command
from alembic.config import Config
from kb_fakes import FakeGateway, StaticHelpCenter, load_articles
from sqlalchemy import create_engine
from sqlalchemy import text as sql
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from solvestar_api.agent.agent import Agent
from solvestar_api.agent.store import AgentStore
from solvestar_api.chat import guard as chat_guard
from solvestar_api.chat.guard import ChatGuard
from solvestar_api.chat.routes import (
    ERROR_MESSAGE,
    TALK_TO_PERSON,
    WIDGET_KEY_HEADER,
    ChatService,
    _run_turn,
    _stream,
)
from solvestar_api.main import create_app
from solvestar_api.retrieval.ingest import ingest
from solvestar_api.retrieval.search import Retriever
from solvestar_api.rollout import Stages
from solvestar_api.settings import Settings
from solvestar_api.tenants.config import TenantConfig, load_tenant_configs
from solvestar_api.tenants.theme import Theme, set_theme
from solvestar_db.scope import sessions, tenant_scope
from solvestar_domain.channels import InboundMessage

pytestmark = pytest.mark.anyio

REPO_ROOT = Path(__file__).parents[3]
ALEMBIC_INI = Path(__file__).parents[1] / "alembic.ini"
REDIS_URL = os.environ.get("TEST_REDIS_URL", "redis://localhost:6379/0")
TENANTS = {c.id: c for c in load_tenant_configs(REPO_ROOT / "config" / "tenants")}
OUTDOOR_KEY = TENANTS["eastwind-outdoor"].chat.widget_key  # type: ignore[union-attr]
HOME_KEY = TENANTS["eastwind-home"].chat.widget_key  # type: ignore[union-attr]
RETURN_POLICY = "https://help.eastwind-outdoor.example/articles/return-policy"
# The rate limits count fixed windows of the clock; it's fixed at the start of an hour
# here, so a test's messages fall in one window however long its turns take.
WINDOW_START = 1_800_000_000 - 1_800_000_000 % 3600


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="module")
def database_url(make_database: Callable[[str], str]) -> str:
    url = make_database("solvestar_chat_test")
    config = Config(ALEMBIC_INI)
    config.attributes["database_url"] = url
    command.upgrade(config, "head")
    sync_engine = create_engine(url)
    with sync_engine.begin() as conn:
        for tenant_id in TENANTS:
            conn.execute(
                sql("INSERT INTO tenants (id, name, config_version) VALUES (:id, :id, 1)"),
                {"id": tenant_id},
            )
    sync_engine.dispose()

    async def build() -> None:
        engine = create_async_engine(url)
        help_center = StaticHelpCenter(load_articles("outdoor"))
        await ingest(engine, FakeGateway().client(), help_center, "eastwind-outdoor")
        await engine.dispose()

    asyncio.run(build())
    return url


@pytest.fixture
async def engine(database_url: str) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(database_url)
    yield engine
    await engine.dispose()


@pytest.fixture
async def guard(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ChatGuard]:
    monkeypatch.setattr(chat_guard, "time", SimpleNamespace(time=lambda: WINDOW_START))
    client = redis.Redis.from_url(REDIS_URL)
    try:
        await client.ping()
    except redis.ConnectionError:
        await client.aclose()
        if os.environ.get("CI"):
            raise
        pytest.skip("Redis is not running; start it with `make up`")
    prefix = f"test-chat-{uuid.uuid4().hex[:8]}:"
    yield ChatGuard(client, prefix)
    keys = [key async for key in client.scan_iter(f"{prefix}*")]
    if keys:
        await client.delete(*keys)
    await client.aclose()


def _service(
    engine: AsyncEngine,
    gateway: ScriptedGateway,
    guard: ChatGuard,
    tenants: dict[str, TenantConfig] = TENANTS,
    **settings: Any,
) -> ChatService:
    client = gateway.client()
    config = Settings(prompts_dir=REPO_ROOT / "config" / "prompts", **settings)
    agent = Agent(
        engine,
        client,
        Retriever(engine, client, min_relevance=0.3),
        FakeSystems(),
        tenants,
        config,
    )
    store = AgentStore(sessions(engine))
    return ChatService(agent, store, guard, tenants, config)


def _client(service: ChatService) -> httpx2.AsyncClient:
    app = create_app(service.settings, chat=service)
    return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://api.test")


async def _session(client: httpx2.AsyncClient, key: str = OUTDOOR_KEY) -> str:
    response = await client.post("/chat/sessions", headers={WIDGET_KEY_HEADER: key})
    assert response.status_code == 200
    ref: str = response.json()["conversation"]
    return ref


async def _send(
    client: httpx2.AsyncClient, ref: str, text: str = "", key: str = OUTDOOR_KEY, **extra: Any
) -> httpx2.Response:
    return await client.post(
        "/chat/messages",
        json={"conversation": ref, "text": text, **extra},
        headers={WIDGET_KEY_HEADER: key},
    )


def _events(response: httpx2.Response) -> list[tuple[str, dict[str, Any]]]:
    events = []
    for block in response.text.strip().split("\n\n"):
        if block.startswith(":"):
            continue  # keepalive
        fields = dict(line.split(": ", 1) for line in block.split("\n"))
        events.append((fields["event"], json.loads(fields["data"])))
    return events


async def test_unknown_or_missing_widget_key_is_rejected(
    engine: AsyncEngine, guard: ChatGuard
) -> None:
    async with _client(_service(engine, ScriptedGateway(), guard)) as client:
        unknown = await client.post("/chat/sessions", headers={WIDGET_KEY_HEADER: "wk_nope"})
        missing = await client.post("/chat/sessions")

    assert unknown.status_code == 401
    assert missing.status_code == 422


async def test_session_and_a_streamed_reply_with_citations(
    engine: AsyncEngine, guard: ChatGuard
) -> None:
    gateway = ScriptedGateway(
        replies=[
            calls(tool_use("search_knowledge_base", {"query": "return a used tent"})),
            answer(f"Yes, within 60 days. See [Return policy]({RETURN_POLICY})."),
        ]
    )
    async with _client(_service(engine, gateway, guard)) as client:
        widget = await client.get("/chat/widget", headers={WIDGET_KEY_HEADER: OUTDOOR_KEY})
        ref = await _session(client)
        response = await _send(client, ref, "Can I return a tent I used once?")

    assert widget.json() == {
        "brand": "Eastwind Outdoor",
        "disclosure": "You're chatting with Eastwind Outdoor's AI assistant. It can make "
        "mistakes, and you can ask for a person at any time.",
        "allowed_origins": ["http://localhost:3000"],
        "theme": {"color": None, "logo_url": None},  # none set: the widget's defaults
    }
    assert ref.startswith("chat_") and len(ref) > 20
    assert response.headers["content-type"].startswith("text/event-stream")
    events = _events(response)
    names = [name for name, _ in events]
    assert names[0] == "status" and events[0][1] == {"text": "Searching the help center…"}
    assert set(names[1:-1]) == {"delta"} and names[-1] == "done"
    streamed = "".join(data["text"] for name, data in events if name == "delta")
    done = events[-1][1]
    assert done["text"] == streamed
    assert done["escalated"] is False
    assert done["citations"] == [{"url": RETURN_POLICY, "title": "Return policy"}]
    # Nothing internal reaches the browser.
    for internal in ("search_knowledge_base", "return a used tent", "triage", "cost"):
        assert internal not in response.text


async def test_history_has_the_conversation_for_a_reloaded_page(
    engine: AsyncEngine, guard: ChatGuard
) -> None:
    gateway = ScriptedGateway(replies=[answer("Hello! How can I help?")])
    async with _client(_service(engine, gateway, guard)) as client:
        ref = await _session(client)
        await _send(client, ref, "Hi")
        history = await client.get(
            f"/chat/conversations/{ref}/messages", headers={WIDGET_KEY_HEADER: OUTDOOR_KEY}
        )

    assert history.json() == {
        "messages": [
            {"role": "customer", "text": "Hi"},
            {"role": "assistant", "text": "Hello! How can I help?"},
        ],
        "escalated": False,
        "taken_over": False,
    }


async def test_talk_to_person_hands_over(engine: AsyncEngine, guard: ChatGuard) -> None:
    gateway = ScriptedGateway()
    async with _client(_service(engine, gateway, guard)) as client:
        ref = await _session(client)
        response = await _send(client, ref, action="talk_to_person")
        history = await client.get(
            f"/chat/conversations/{ref}/messages", headers={WIDGET_KEY_HEADER: OUTDOOR_KEY}
        )

    names = [name for name, _ in _events(response)]
    assert names[0] == "escalated" and names[-1] == "done"
    assert _events(response)[-1][1]["escalated"] is True
    assert "customer asked" not in response.text  # the reason stays internal
    assert gateway.routes() == ["handoff_summary"]
    body = history.json()
    assert body["escalated"] is True
    assert body["messages"][0] == {"role": "customer", "text": TALK_TO_PERSON}
    assert [m["role"] for m in body["messages"]] == ["customer", "assistant"]  # no notice


async def test_a_person_who_took_over_answers_in_the_widget(
    engine: AsyncEngine, guard: ChatGuard
) -> None:
    service = _service(engine, ScriptedGateway(), guard)
    async with _client(service) as client:
        ref = await _session(client)
        await _send(client, ref, action="talk_to_person")
        with tenant_scope("eastwind-outdoor"):
            conversation = await service.store.find("eastwind-outdoor", "chat", ref)
            assert conversation is not None
            await service.store.take_over(conversation.id, "olivia")
            await service.store.add_message(conversation, "agent", "Hi, I'm Olivia.")
        customer = await _send(client, ref, "Hi Olivia")
        history = await client.get(
            f"/chat/conversations/{ref}/messages", headers={WIDGET_KEY_HEADER: OUTDOOR_KEY}
        )

    assert _events(customer) == [("done", {"text": "", "citations": [], "escalated": True})]
    body = history.json()
    assert body["escalated"] is True and body["taken_over"] is True
    assert body["messages"][-2:] == [
        {"role": "agent", "text": "Hi, I'm Olivia."},
        {"role": "customer", "text": "Hi Olivia"},
    ]


async def test_the_widget_gets_its_stores_theme(engine: AsyncEngine, guard: ChatGuard) -> None:
    service = _service(engine, ScriptedGateway(), guard)
    with tenant_scope("eastwind-home"):
        await set_theme(
            service.store.sessions,
            "eastwind-home",
            Theme("#9a4a2f", "https://cdn.example/h.png"),
            "ada",
        )
    async with _client(service) as client:
        home = await client.get("/chat/widget", headers={WIDGET_KEY_HEADER: HOME_KEY})
        outdoor = await client.get("/chat/widget", headers={WIDGET_KEY_HEADER: OUTDOOR_KEY})

    assert home.json()["theme"] == {"color": "#9a4a2f", "logo_url": "https://cdn.example/h.png"}
    assert outdoor.json()["theme"] == {"color": None, "logo_url": None}


async def test_a_store_the_ai_doesnt_answer_says_its_team_is_chatting(
    engine: AsyncEngine, guard: ChatGuard
) -> None:
    service = _service(engine, ScriptedGateway(), guard)
    stages = Stages(service.store.sessions)
    try:
        with tenant_scope("eastwind-home"):
            await stages.set("eastwind-home", "*", "shadow", "ada")
        async with _client(service) as client:
            shadowed = await client.get("/chat/widget", headers={WIDGET_KEY_HEADER: HOME_KEY})
            with tenant_scope("eastwind-home"):  # the AI answers order status questions
                await stages.set("eastwind-home", "order_status", "production", "ada")
            partly = await client.get("/chat/widget", headers={WIDGET_KEY_HEADER: HOME_KEY})
    finally:
        async with engine.begin() as conn:
            await conn.execute(sql("DELETE FROM rollout_stages"))

    assert shadowed.json()["disclosure"] == "You're chatting with Eastwind Home's support team."
    assert partly.json()["disclosure"].startswith("You're chatting with Eastwind Home's AI")


async def test_a_card_number_is_removed_and_the_customer_told(
    engine: AsyncEngine, guard: ChatGuard
) -> None:
    gateway = ScriptedGateway(replies=[answer("I can't take payments here.")])
    async with _client(_service(engine, gateway, guard)) as client:
        ref = await _session(client)
        response = await _send(client, ref, "Please charge 4111 1111 1111 1111 instead")
        history = await client.get(
            f"/chat/conversations/{ref}/messages", headers={WIDGET_KEY_HEADER: OUTDOOR_KEY}
        )

    events = _events(response)
    assert events[0][0] == "notice"
    assert events[0][1]["text"].startswith("For your security, I removed a card number")
    assert "4111" not in response.text
    assert [m["text"] for m in history.json()["messages"]][:2] == [
        "Please charge [REDACTED_CARD] instead",
        events[0][1]["text"],
    ]


async def test_the_history_shows_an_email_as_written(engine: AsyncEngine, guard: ChatGuard) -> None:
    gateway = ScriptedGateway(replies=[answer("Thanks, jane.doe@example.com.")])
    async with _client(_service(engine, gateway, guard)) as client:
        ref = await _session(client)
        await _send(client, ref, "My email is jane.doe@example.com")
        history = await client.get(
            f"/chat/conversations/{ref}/messages", headers={WIDGET_KEY_HEADER: OUTDOOR_KEY}
        )

    assert [m["text"] for m in history.json()["messages"]] == [
        "My email is jane.doe@example.com",
        "Thanks, jane.doe@example.com.",
    ]
    async with engine.connect() as conn:
        bodies = (await conn.scalars(sql("SELECT body FROM messages"))).all()
    assert "My email is [EMAIL_1]" in bodies
    assert not any("jane.doe" in body for body in bodies)


async def test_conversations_belong_to_their_store(engine: AsyncEngine, guard: ChatGuard) -> None:
    service = _service(engine, ScriptedGateway(), guard)
    async with _client(service) as client:
        ref = await _session(client, OUTDOOR_KEY)
        other_store = await _send(client, ref, "Hi", key=HOME_KEY)
        made_up = await _send(client, "chat_madeup", "Hi")
        history = await client.get(
            f"/chat/conversations/{ref}/messages", headers={WIDGET_KEY_HEADER: HOME_KEY}
        )

    assert other_store.status_code == 404
    assert made_up.status_code == 404
    assert history.status_code == 404
    with tenant_scope("eastwind-outdoor"):
        conversation = await service.store.find("eastwind-outdoor", "chat", ref)
        assert conversation is not None
        assert await service.store.history(conversation.id) == []  # nothing was written


async def test_a_stores_message_limit_counts_every_visitor(
    engine: AsyncEngine, guard: ChatGuard
) -> None:
    outdoor = TENANTS["eastwind-outdoor"]
    assert outdoor.chat is not None
    one_a_minute = outdoor.chat.model_copy(update={"messages_per_minute": 1})
    tenants = {**TENANTS, outdoor.id: outdoor.model_copy(update={"chat": one_a_minute})}
    gateway = ScriptedGateway(replies=[answer("Hello!"), answer("Hello from home!")])
    async with _client(_service(engine, gateway, guard, tenants)) as client:
        first, second = await _session(client), await _session(client)
        home = await _session(client, HOME_KEY)
        responses = [
            await _send(client, first, "Hi"),
            await _send(client, second, "Hi"),  # another visitor's conversation, same store
            await _send(client, home, "Hi", key=HOME_KEY),  # the other store isn't affected
        ]

    assert [r.status_code for r in responses] == [200, 429, 200]


@pytest.mark.parametrize("text", ["", "   ", "x" * 2001])
async def test_empty_or_long_messages_are_rejected(
    engine: AsyncEngine, guard: ChatGuard, text: str
) -> None:
    async with _client(_service(engine, ScriptedGateway(), guard)) as client:
        response = await _send(client, await _session(client), text)

    assert response.status_code == 422


async def test_rate_limits(engine: AsyncEngine, guard: ChatGuard) -> None:
    gateway = ScriptedGateway(replies=[answer("Hello!")])
    service = _service(
        engine,
        gateway,
        guard,
        chat_sessions_per_ip_per_hour=1,
        chat_messages_per_conversation_per_hour=1,
    )
    async with _client(service) as client:
        ref = await _session(client)
        second_session = await client.post(
            "/chat/sessions", headers={WIDGET_KEY_HEADER: OUTDOOR_KEY}
        )
        first = await _send(client, ref, "Hi")
        second = await _send(client, ref, "Hi again")

    assert second_session.status_code == 429
    assert first.status_code == 200
    assert second.status_code == 429


async def test_a_full_task_refuses_new_messages_at_once(
    engine: AsyncEngine, guard: ChatGuard
) -> None:
    gateway = ScriptedGateway(replies=[answer("Hello!")])
    service = _service(engine, gateway, guard, chat_max_turns_per_task=1)
    async with _client(service) as client:
        ref = await _session(client)
        running = asyncio.create_task(asyncio.sleep(60))  # another customer's turn
        service.turns.add(running)
        busy = await _send(client, ref, "Hi")
        service.turns.discard(running)
        running.cancel()
        answered = await _send(client, ref, "Hi")

    assert busy.status_code == 503
    assert busy.headers["retry-after"] == "5"
    assert answered.status_code == 200
    assert len(gateway.requests) == 2  # triage and resolution, for the second only


async def test_one_turn_at_a_time(engine: AsyncEngine, guard: ChatGuard) -> None:
    service = _service(engine, ScriptedGateway(replies=[answer("Hello!")]), guard)
    async with _client(service) as client:
        ref = await _session(client)
        with tenant_scope("eastwind-outdoor"):
            conversation = await service.store.find("eastwind-outdoor", "chat", ref)
        assert conversation is not None
        await guard.lock(f"turn:{conversation.id}", 60)  # a reply in progress

        response = await _send(client, ref, "Hello?", client_message_id="m1")
        await guard.unlock(f"turn:{conversation.id}")
        retried = await _send(client, ref, "Hello?", client_message_id="m1")

    assert response.status_code == 409
    assert retried.status_code == 200  # the rejected message was not marked as seen


async def test_a_repeated_client_message_id_is_not_answered_twice(
    engine: AsyncEngine, guard: ChatGuard
) -> None:
    gateway = ScriptedGateway(replies=[answer("Hello!"), answer("Hello again!")])
    async with _client(_service(engine, gateway, guard)) as client:
        ref = await _session(client)
        first = await _send(client, ref, "Hi", client_message_id="m1")
        repeat = await _send(client, ref, "Hi", client_message_id="m1")
        next_message = await _send(client, ref, "Hi again", client_message_id="m2")

    assert first.status_code == 200
    assert repeat.status_code == 409 and repeat.json()["detail"] == "Duplicate message"
    assert next_message.status_code == 200
    assert gateway.routes().count("resolution") == 2


async def test_failed_turn_sends_an_error_and_releases_the_lock(
    engine: AsyncEngine, guard: ChatGuard
) -> None:
    gateway = ScriptedGateway(replies=[])  # the resolution call finds no reply and raises
    service = _service(engine, gateway, guard)
    async with _client(service) as client:
        ref = await _session(client)
        response = await _send(client, ref, "Hi")

    assert _events(response)[-1] == ("error", {"message": ERROR_MESSAGE})
    with tenant_scope("eastwind-outdoor"):
        conversation = await service.store.find("eastwind-outdoor", "chat", ref)
    assert conversation is not None
    assert await guard.lock(f"turn:{conversation.id}", 60)


async def test_turn_finishes_when_the_browser_disconnects(
    engine: AsyncEngine, guard: ChatGuard
) -> None:
    gateway = ScriptedGateway(
        replies=[
            calls(tool_use("search_knowledge_base", {"query": "returns"})),
            answer("Returns are free within 60 days."),
        ]
    )
    service = _service(engine, gateway, guard)
    ref = f"chat_{uuid.uuid4().hex}"
    with tenant_scope("eastwind-outdoor"):  # as the endpoint sets it, before the turn starts
        await service.store.conversation("eastwind-outdoor", "chat", ref)
        message = InboundMessage(
            tenant_id="eastwind-outdoor", channel="chat", conversation_ref=ref, text="Returns?"
        )
        queue: asyncio.Queue[str | None] = asyncio.Queue()
        turn = asyncio.create_task(_run_turn(service, message, queue, "turn:test"))

        stream = _stream(queue)
        assert (await anext(stream)).startswith("event: status")
        await stream.aclose()  # the browser goes away mid-reply
        await turn

        conversation = await service.store.find("eastwind-outdoor", "chat", ref)
        assert conversation is not None
        history = await service.store.history(conversation.id)
    assert history[-1] == ("assistant", "Returns are free within 60 days.")


async def test_guard_lets_requests_through_when_redis_is_down() -> None:
    client = redis.Redis.from_url("redis://localhost:1/0", socket_connect_timeout=0.2)
    guard = ChatGuard(client)
    try:
        assert await guard.allow("anything", 1, 60)
        assert await guard.lock("anything", 60)
        await guard.unlock("anything")
    finally:
        await client.aclose()
