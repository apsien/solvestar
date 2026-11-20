"""The console endpoints (DESIGN.md §14.1): sign-in tokens, roles and stores checked on
every endpoint, and the conversation list and transcript, each store seeing only its own.
Tokens are signed with a test key in place of Keycloak's."""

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
AGENT_HOME = token("/roles/agent", "/stores/eastwind-home")
SUPERVISOR_OUTDOOR = token("/roles/supervisor", "/stores/eastwind-outdoor")
ADMIN_BOTH = token("/roles/admin", "/stores/eastwind-outdoor", "/stores/eastwind-home")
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


@pytest.fixture
async def client(engine: AsyncEngine) -> AsyncIterator[httpx2.AsyncClient]:
    console = ConsoleService(sessions(engine), TENANTS, TokenVerifier(TestKeys(), ISSUER, AUDIENCE))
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
ENDPOINT_ROLES = {
    "/console/me": "agent",
    "/console/stores/{tenant}/conversations": "agent",
    "/console/stores/{tenant}/conversations/{conversation_id}": "agent",
}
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
    console = {path for path in paths if path.startswith("/console")}
    assert console == set(ENDPOINT_ROLES)
    assert all(set(paths[path]) == {"get"} for path in console)  # the matrix makes GETs


@pytest.mark.parametrize("user", USERS)
@pytest.mark.parametrize("endpoint", ENDPOINT_ROLES)
async def test_each_endpoint_checks_the_role_and_the_store(
    client: httpx2.AsyncClient, endpoint: str, user: str
) -> None:
    bearer, role, stores = USERS[user]
    needed = ENDPOINT_ROLES[endpoint]
    for tenant in (OUTDOOR, HOME):
        path = endpoint.format(tenant=tenant, conversation_id=uuid.uuid4())

        anonymous = await client.get(path)
        response = await client.get(path, headers=_as(bearer))

        allowed = RANK[role] >= RANK[needed] and ("{tenant}" not in endpoint or tenant in stores)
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
