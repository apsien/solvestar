"""The console endpoints (DESIGN.md §14.1): sign-in tokens, roles and stores checked on
every endpoint, and the conversation list and transcript, each store seeing only its own.
Tokens are signed with a test key in place of Keycloak's."""

import asyncio
import time
import uuid
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx2
import jwt
import pytest
from alembic import command
from alembic.config import Config
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from solvestar_api.agent.store import AgentStore
from solvestar_api.console.auth import InvalidToken, IssuerKeys, TokenVerifier
from solvestar_api.console.routes import ConsoleService
from solvestar_api.main import create_app
from solvestar_api.settings import Settings
from solvestar_api.tenants.config import load_tenant_configs
from solvestar_db.models import Conversation
from solvestar_db.scope import sessions, tenant_scope
from solvestar_domain.errors import UpstreamError

pytestmark = pytest.mark.anyio

REPO_ROOT = Path(__file__).parents[3]
ALEMBIC_INI = Path(__file__).parents[1] / "alembic.ini"
TENANTS = {c.id: c for c in load_tenant_configs(REPO_ROOT / "config" / "tenants")}
OUTDOOR, HOME = "eastwind-outdoor", "eastwind-home"
ISSUER, AUDIENCE, KEY_ID = "https://id.test/realms/solvestar", "solvestar-api", "test-key"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="module")
def anyio_backend() -> str:
    return "asyncio"


class TestKeys:
    async def get(self, key_id: str) -> jwt.PyJWK:
        if key_id != KEY_ID:
            raise InvalidToken(f"Unknown signing key {key_id!r}")
        return jwt.PyJWK.from_dict(_jwk(KEY), algorithm="RS256")


def _jwk(key: rsa.RSAPrivateKey) -> dict[str, Any]:
    return {**jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True), "kid": KEY_ID}


def token(
    *groups: str,
    key: rsa.RSAPrivateKey = KEY,
    key_id: str = KEY_ID,
    **claims: Any,
) -> str:
    now = int(time.time())
    payload = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "sub": str(uuid.uuid4()),
        "preferred_username": "olivia",
        "name": "Olivia Park",
        "iat": now,
        "exp": now + 300,
        "groups": list(groups),
        **claims,
    }
    return jwt.encode(payload, key, algorithm="RS256", headers={"kid": key_id})


AGENT_OUTDOOR = token("/roles/agent", "/stores/eastwind-outdoor")
OTHER_AGENT_OUTDOOR = token("/roles/agent", "/stores/eastwind-outdoor", preferred_username="noah")
AGENT_HOME = token("/roles/agent", "/stores/eastwind-home", preferred_username="hiro")
SUPERVISOR_OUTDOOR = token(
    "/roles/supervisor", "/stores/eastwind-outdoor", preferred_username="sam"
)
ADMIN_BOTH = token(
    "/roles/admin", "/stores/eastwind-outdoor", "/stores/eastwind-home", preferred_username="ada"
)
NO_ROLE = token("/stores/eastwind-outdoor")


@pytest.fixture(scope="module")
def database_url(make_database: Callable[[str], str]) -> str:
    url = make_database("solvestar_console_test")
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


class Helpdesk:
    """Records the comments added to tickets; fails while `down`."""

    def __init__(self) -> None:
        self.comments: list[tuple[str, str, str]] = []  # ticket, body, author
        self.down = False

    async def add_comment(self, ticket_id: str, body: str, author: str) -> None:
        if self.down:
            raise UpstreamError("The helpdesk is unavailable")
        self.comments.append((ticket_id, body, author))


@pytest.fixture
def helpdesk() -> Helpdesk:
    return Helpdesk()


@pytest.fixture
async def client(engine: AsyncEngine, helpdesk: Helpdesk) -> AsyncIterator[httpx2.AsyncClient]:
    console = ConsoleService(
        sessions(engine),
        TENANTS,
        TokenVerifier(TestKeys(), ISSUER, AUDIENCE),
        lambda tenant_id: helpdesk,  # type: ignore[arg-type,return-value]
    )
    app = create_app(Settings(_env_file=None), console=console)  # type: ignore[call-arg]
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://api.test"
    ) as client:
        yield client


def _as(bearer: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {bearer}"}


async def _conversation(store: AgentStore, tenant_id: str, *messages: str) -> Conversation:
    with tenant_scope(tenant_id):
        conversation = await store.conversation(tenant_id, "chat", f"c-{uuid.uuid4().hex}")
        for body in messages:
            await store.add_message(conversation, "customer", body)
        await store.audit(conversation, "system", "test.event", {"n": 1})
    return conversation


@pytest.mark.parametrize(
    "bearer",
    [
        token("/roles/agent", "/stores/eastwind-outdoor", exp=int(time.time()) - 120),
        token("/roles/agent", "/stores/eastwind-outdoor", key=OTHER_KEY),
        token("/roles/agent", "/stores/eastwind-outdoor", aud="another-app"),
        token("/roles/agent", "/stores/eastwind-outdoor", iss="https://evil.test"),
        token("/roles/agent", "/stores/eastwind-outdoor", key_id="unknown"),
        jwt.encode({"sub": "x", "aud": AUDIENCE, "iss": ISSUER}, "s" * 32, algorithm="HS256"),
        "not-a-token",
    ],
    ids=["expired", "forged", "wrong-audience", "wrong-issuer", "unknown-key", "hs256", "garbage"],
)
async def test_an_invalid_token_is_refused(client: httpx2.AsyncClient, bearer: str) -> None:
    response = await client.get("/console/me", headers=_as(bearer))

    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"


async def test_the_signed_in_user_and_their_stores(client: httpx2.AsyncClient) -> None:
    missing = await client.get("/console/me")
    no_role = await client.get("/console/me", headers=_as(NO_ROLE))
    admin = await client.get("/console/me", headers=_as(ADMIN_BOTH))
    agent = await client.get("/console/me", headers=_as(AGENT_OUTDOOR))

    assert missing.status_code == 401
    assert no_role.status_code == 403
    assert admin.json()["role"] == "admin"
    assert [s["id"] for s in admin.json()["stores"]] == [HOME, OUTDOOR]
    assert agent.json() == {
        "username": "olivia",
        "name": "Olivia Park",
        "role": "agent",
        "stores": [{"id": OUTDOOR, "name": TENANTS[OUTDOOR].name}],
    }


# Every console endpoint and the role it needs. A new endpoint fails the matrix test until
# it is listed here, so none goes out without its check.
CONVERSATION = "/console/stores/{tenant}/conversations/{conversation_id}"
ENDPOINT_ROLES = {
    ("get", "/console/me"): "agent",
    ("get", "/console/stores/{tenant}/conversations"): "agent",
    ("get", CONVERSATION): "agent",
    ("get", "/console/stores/{tenant}/escalations"): "agent",
    ("post", f"{CONVERSATION}/takeover"): "agent",
    ("post", f"{CONVERSATION}/messages"): "agent",
    ("post", f"{CONVERSATION}/release"): "agent",
}
BODIES = {f"{CONVERSATION}/messages": {"text": "Hello"}}
USERS = {  # token, role, stores
    "agent-outdoor": (AGENT_OUTDOOR, "agent", {OUTDOOR}),
    "agent-home": (AGENT_HOME, "agent", {HOME}),
    "supervisor-outdoor": (SUPERVISOR_OUTDOOR, "supervisor", {OUTDOOR}),
    "admin-both": (ADMIN_BOTH, "admin", {OUTDOOR, HOME}),
    "no-role": (NO_ROLE, None, {OUTDOOR}),
}
RANK = {None: -1, "agent": 0, "supervisor": 1, "admin": 2}


def test_every_console_endpoint_is_in_the_matrix() -> None:
    paths = create_app(Settings(_env_file=None)).openapi()["paths"]  # type: ignore[call-arg]
    console = {
        (method, path) for path in paths if path.startswith("/console") for method in paths[path]
    }
    assert console == set(ENDPOINT_ROLES)


@pytest.mark.parametrize("user", USERS)
@pytest.mark.parametrize("endpoint", ENDPOINT_ROLES, ids=lambda e: f"{e[0]} {e[1]}")
async def test_each_endpoint_checks_the_role_and_the_store(
    client: httpx2.AsyncClient, endpoint: tuple[str, str], user: str
) -> None:
    bearer, role, stores = USERS[user]
    needed = ENDPOINT_ROLES[endpoint]
    method, template = endpoint
    for tenant in (OUTDOOR, HOME):
        path = template.format(tenant=tenant, conversation_id=uuid.uuid4())
        body = BODIES.get(template)

        anonymous = await client.request(method, path, json=body)
        response = await client.request(method, path, json=body, headers=_as(bearer))

        allowed = RANK[role] >= RANK[needed] and ("{tenant}" not in template or tenant in stores)
        assert anonymous.status_code == 401
        if allowed:
            assert response.status_code in (200, 404), (path, response.text)
        else:
            assert response.status_code == 403, (path, response.text)


async def test_a_store_lists_only_its_conversations_latest_activity_first(
    client: httpx2.AsyncClient, engine: AsyncEngine
) -> None:
    store = AgentStore(sessions(engine))
    first = await _conversation(store, OUTDOOR, "Where is my order?")
    second = await _conversation(store, OUTDOOR, "Hello")
    home = await _conversation(store, HOME, "Hi from home")
    with tenant_scope(OUTDOOR):
        await store.escalate(second, "system", "asked for a person", "summary")
        await store.add_message(first, "assistant", "x" * 500)  # first is now the latest

    listed = await client.get(f"/console/stores/{OUTDOOR}/conversations", headers=_as(ADMIN_BOTH))
    escalated = await client.get(
        f"/console/stores/{OUTDOOR}/conversations",
        params={"status": "escalated"},
        headers=_as(ADMIN_BOTH),
    )

    rows = listed.json()["conversations"]
    ids = [row["id"] for row in rows]
    assert str(home.id) not in ids
    assert ids.index(str(first.id)) < ids.index(str(second.id))
    latest = rows[ids.index(str(first.id))]["last_message"]
    assert latest["role"] == "assistant" and len(latest["text"]) == 200
    assert {row["status"] for row in escalated.json()["conversations"]} == {"escalated"}
    assert str(second.id) in [row["id"] for row in escalated.json()["conversations"]]


async def test_a_conversation_shows_its_messages_and_audit_trail_in_its_store_only(
    client: httpx2.AsyncClient, engine: AsyncEngine
) -> None:
    store = AgentStore(sessions(engine))
    conversation = await _conversation(store, OUTDOOR, "Where is my order?")
    with tenant_scope(OUTDOOR):
        await store.escalate(conversation, "system", "asked for a person", "summary")

    path = f"/conversations/{conversation.id}"
    own = await client.get(f"/console/stores/{OUTDOOR}{path}", headers=_as(ADMIN_BOTH))
    other = await client.get(f"/console/stores/{HOME}{path}", headers=_as(ADMIN_BOTH))

    body = own.json()
    assert other.status_code == 404  # another store's conversation, asked for by its id
    assert body["status"] == "escalated"
    assert [m["role"] for m in body["messages"]] == ["customer", "system"]
    assert body["messages"][1]["text"].startswith("Handed to the support team")
    assert "test.event" in [e["event"] for e in body["audit"]]


async def test_the_issuers_keys_are_fetched_again_for_a_new_key() -> None:
    fetched: list[str] = []
    jwks = {"keys": [_jwk(KEY)]}

    def issuer(request: httpx2.Request) -> httpx2.Response:
        fetched.append(request.url.path)
        if request.url.path.endswith("openid-configuration"):
            return httpx2.Response(200, json={"jwks_uri": f"{ISSUER}/certs"})
        return httpx2.Response(200, json=jwks)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(issuer)) as http:
        keys = IssuerKeys(http, ISSUER)
        verifier = TokenVerifier(keys, ISSUER, AUDIENCE)
        user = await verifier.user(AGENT_OUTDOOR)
        await verifier.user(SUPERVISOR_OUTDOOR)  # the same key: not fetched again
        with pytest.raises(InvalidToken):
            await keys.get("rotated")  # fetched within the minute: not fetched again

    assert user.role == "agent" and user.stores == {OUTDOOR}
    assert fetched == [
        "/realms/solvestar/.well-known/openid-configuration",
        "/realms/solvestar/certs",
    ]


async def _escalated(
    store: AgentStore, tenant_id: str, ticket: str | None = "5001"
) -> Conversation:
    conversation = await _conversation(store, tenant_id, "I need a person")
    with tenant_scope(tenant_id):
        await store.escalate(conversation, "system", "asked for a person", "summary")
        if ticket:
            await store.set_ticket(conversation, ticket)
        return await store.get(conversation.id)


def _path(conversation: Conversation, action: str = "") -> str:
    path = f"/console/stores/{conversation.tenant_id}/conversations/{conversation.id}"
    return f"{path}/{action}" if action else path


async def test_the_escalation_queue_is_longest_waiting_first_with_its_deadline(
    client: httpx2.AsyncClient, engine: AsyncEngine
) -> None:
    store = AgentStore(sessions(engine))
    first = await _escalated(store, OUTDOOR)
    second = await _escalated(store, OUTDOOR)
    active = await _conversation(store, OUTDOOR, "Hi")
    home = await _escalated(store, HOME)

    rows = (
        await client.get(f"/console/stores/{OUTDOOR}/escalations", headers=_as(AGENT_OUTDOOR))
    ).json()["escalations"]

    ids = [row["id"] for row in rows]
    assert str(active.id) not in ids and str(home.id) not in ids
    assert ids.index(str(first.id)) < ids.index(str(second.id))
    row = rows[ids.index(str(first.id))]
    assert row["reason"] == "asked for a person" and row["ticket"] == "5001"
    assert row["due_at"] > row["escalated_at"]  # Outdoor's support hours give a deadline
    assert row["assigned_to"] is None


async def test_the_first_to_take_over_gets_the_conversation(
    client: httpx2.AsyncClient, engine: AsyncEngine
) -> None:
    conversation = await _escalated(AgentStore(sessions(engine)), OUTDOOR)

    olivia, noah = await asyncio.gather(
        client.post(_path(conversation, "takeover"), headers=_as(AGENT_OUTDOOR)),
        client.post(_path(conversation, "takeover"), headers=_as(OTHER_AGENT_OUTDOOR)),
    )
    again = await client.post(_path(conversation, "takeover"), headers=_as(AGENT_OUTDOOR))
    detail = (await client.get(_path(conversation), headers=_as(AGENT_OUTDOOR))).json()

    winner = "olivia" if olivia.status_code == 200 else "noah"
    assert sorted([olivia.status_code, noah.status_code]) == [200, 409]
    loser = noah if winner == "olivia" else olivia
    assert loser.json()["detail"] == f"{winner} has this conversation"
    assert detail["assigned_to"] == winner
    assert [(e["event"], e["actor"]) for e in detail["audit"]][-1] == (
        "conversation.taken_over",
        winner,
    )
    if winner == "olivia":
        assert again.status_code == 200  # taking over your own again is fine


async def test_only_an_escalated_conversation_can_be_taken_over(
    client: httpx2.AsyncClient, engine: AsyncEngine
) -> None:
    conversation = await _conversation(AgentStore(sessions(engine)), OUTDOOR, "Hi")

    response = await client.post(_path(conversation, "takeover"), headers=_as(AGENT_OUTDOOR))

    assert response.status_code == 409
    assert response.json()["detail"] == "This conversation isn't with the support team"


async def test_a_reply_reaches_the_conversation_and_the_ticket(
    client: httpx2.AsyncClient, engine: AsyncEngine, helpdesk: Helpdesk
) -> None:
    conversation = await _escalated(AgentStore(sessions(engine)), OUTDOOR)
    reply = {"text": "Hi, I'm Olivia. Let me look at your order."}

    before = await client.post(
        _path(conversation, "messages"), json=reply, headers=_as(AGENT_OUTDOOR)
    )
    await client.post(_path(conversation, "takeover"), headers=_as(AGENT_OUTDOOR))
    other = await client.post(
        _path(conversation, "messages"), json=reply, headers=_as(OTHER_AGENT_OUTDOOR)
    )
    sent = await client.post(
        _path(conversation, "messages"), json=reply, headers=_as(AGENT_OUTDOOR)
    )
    detail = (await client.get(_path(conversation), headers=_as(AGENT_OUTDOOR))).json()

    assert before.status_code == other.status_code == 409  # only the person who has it
    assert sent.status_code == 200
    assert detail["messages"][-1]["role"] == "agent"
    assert detail["messages"][-1]["text"] == reply["text"]
    assert helpdesk.comments == [("5001", reply["text"], "olivia")]


async def test_a_reply_is_kept_when_the_helpdesk_is_down(
    client: httpx2.AsyncClient, engine: AsyncEngine, helpdesk: Helpdesk
) -> None:
    conversation = await _escalated(AgentStore(sessions(engine)), OUTDOOR)
    await client.post(_path(conversation, "takeover"), headers=_as(AGENT_OUTDOOR))
    helpdesk.down = True

    sent = await client.post(
        _path(conversation, "messages"), json={"text": "Still here"}, headers=_as(AGENT_OUTDOOR)
    )
    detail = (await client.get(_path(conversation), headers=_as(AGENT_OUTDOOR))).json()

    assert sent.status_code == 200
    assert detail["messages"][-1]["text"] == "Still here"
    assert detail["audit"][-1]["event"] == "ticket.failed"


async def test_releasing_puts_it_back_in_the_queue_and_supervisors_can_release_any(
    client: httpx2.AsyncClient, engine: AsyncEngine
) -> None:
    conversation = await _escalated(AgentStore(sessions(engine)), OUTDOOR)
    await client.post(_path(conversation, "takeover"), headers=_as(AGENT_OUTDOOR))

    by_another_agent = await client.post(
        _path(conversation, "release"), headers=_as(OTHER_AGENT_OUTDOOR)
    )
    by_supervisor = await client.post(
        _path(conversation, "release"), headers=_as(SUPERVISOR_OUTDOOR)
    )
    reply = await client.post(
        _path(conversation, "messages"), json={"text": "Hello?"}, headers=_as(AGENT_OUTDOOR)
    )
    taken_again = await client.post(
        _path(conversation, "takeover"), headers=_as(OTHER_AGENT_OUTDOOR)
    )
    detail = (await client.get(_path(conversation), headers=_as(AGENT_OUTDOOR))).json()

    assert by_another_agent.status_code == 403
    assert by_supervisor.status_code == 200 and by_supervisor.json()["assigned_to"] is None
    assert by_supervisor.json()["status"] == "escalated"  # with the team, not back to the AI
    assert reply.status_code == 409
    assert taken_again.status_code == 200
    released = [e for e in detail["audit"] if e["event"] == "conversation.released"]
    assert [(e["actor"], e["details"]) for e in released] == [("sam", {"had": "olivia"})]
