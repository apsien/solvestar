"""The console endpoints (DESIGN.md §14.1): sign-in tokens, roles and stores checked on
every endpoint, and the conversation list and transcript, each store seeing only its own.
Tokens are signed with a test key in place of Keycloak's."""

import asyncio
import time
import uuid
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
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

from solvestar_api.agent.approvals import Decision
from solvestar_api.agent.store import AgentStore
from solvestar_api.console.auth import InvalidToken, IssuerKeys, TokenVerifier
from solvestar_api.console.routes import ConsoleService
from solvestar_api.main import create_app
from solvestar_api.policies import Policies
from solvestar_api.settings import Settings
from solvestar_api.tenants.config import load_tenant_configs
from solvestar_db.models import Approval, Conversation
from solvestar_db.scope import sessions, tenant_scope
from solvestar_domain.errors import UpstreamError

pytestmark = pytest.mark.anyio

REPO_ROOT = Path(__file__).parents[3]
ALEMBIC_INI = Path(__file__).parents[1] / "alembic.ini"
TENANTS_DIR = REPO_ROOT / "config" / "tenants"
TENANTS = {c.id: c for c in load_tenant_configs(TENANTS_DIR)}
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
        self.statuses: list[tuple[str, str]] = []  # ticket, status
        self.down = False

    async def add_comment(self, ticket_id: str, body: str, author: str) -> None:
        if self.down:
            raise UpstreamError("The helpdesk is unavailable")
        self.comments.append((ticket_id, body, author))

    async def set_status(self, ticket_id: str, status: str) -> None:
        if self.down:
            raise UpstreamError("The helpdesk is unavailable")
        self.statuses.append((ticket_id, status))


@pytest.fixture
def helpdesk() -> Helpdesk:
    return Helpdesk()


class Decisions:
    """Records the decisions sent to approvals' workflows; fails while `down`."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, Decision]] = []
        self.down = False
        self.woken: list[uuid.UUID] = []  # conversations woken to send an email reply

    async def decide(self, workflow_id: str, decision: Decision) -> None:
        if self.down:
            raise ConnectionError("Temporal is down")
        self.sent.append((workflow_id, decision))

    async def email_arrived(self, conversation_id: uuid.UUID) -> None:
        self.woken.append(conversation_id)


@pytest.fixture
def decisions() -> Decisions:
    return Decisions()


@pytest.fixture
async def client(
    engine: AsyncEngine, helpdesk: Helpdesk, decisions: Decisions
) -> AsyncIterator[httpx2.AsyncClient]:
    console = ConsoleService(
        sessions(engine),
        TENANTS,
        TokenVerifier(TestKeys(), ISSUER, AUDIENCE),
        lambda tenant_id: helpdesk,  # type: ignore[arg-type,return-value]
        Policies(sessions(engine), TENANTS, TENANTS_DIR),
        decisions,
        decisions,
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
    ("post", f"{CONVERSATION}/finish"): "agent",
    ("get", "/console/stores/{tenant}/shadow"): "supervisor",
    ("get", "/console/stores/{tenant}/dashboard"): "supervisor",
    ("get", "/console/stores/{tenant}/approvals"): "supervisor",
    ("post", "/console/stores/{tenant}/approvals/{approval_id}/decision"): "supervisor",
    ("get", "/console/stores/{tenant}/policy"): "admin",
    ("put", "/console/stores/{tenant}/policy"): "admin",
    ("get", "/console/stores/{tenant}/theme"): "admin",
    ("put", "/console/stores/{tenant}/theme"): "admin",
    ("get", "/console/stores/{tenant}/rollout"): "admin",
    ("put", "/console/stores/{tenant}/rollout"): "admin",
}
BODIES = {
    f"{CONVERSATION}/messages": {"text": "Hello"},
    f"{CONVERSATION}/finish": {"intent": "order_status", "action": "none"},
    "/console/stores/{tenant}/approvals/{approval_id}/decision": {"approved": True},
    "/console/stores/{tenant}/policy": {"source": "rules: []", "based_on": 0},  # refused: 409
    "/console/stores/{tenant}/theme": {"color": None, "logo_url": None},
    "/console/stores/{tenant}/rollout": {"intent": "*", "stage": "production"},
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
        path = template.format(
            tenant=tenant, conversation_id=uuid.uuid4(), approval_id=uuid.uuid4()
        )
        body = BODIES.get(template) if method != "get" else None

        anonymous = await client.request(method, path, json=body)
        response = await client.request(method, path, json=body, headers=_as(bearer))

        allowed = RANK[role] >= RANK[needed] and ("{tenant}" not in template or tenant in stores)
        assert anonymous.status_code == 401
        if allowed:  # 404, 409: an id made up for the test, or a save based on no version
            assert response.status_code in (200, 404, 409), (path, response.text)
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


async def _pending_approval(engine: AsyncEngine, tenant_id: str = OUTDOOR) -> Approval:
    store = AgentStore(sessions(engine))
    conversation = await _conversation(store, tenant_id, "Refund my tent please")
    key = f"key-{uuid.uuid4().hex}"
    with tenant_scope(tenant_id):
        await store.record_action(
            conversation,
            key,
            tool="issue_refund",
            order_id="EO-200002",
            args={"amount": "120.00", "reason": "damaged", "skus": ["TENT-1"]},
            status="pending_approval",
            mode="live",
            policy_outcome="require_approval",
            rule_ids=["refund-approval-amount"],
            policy_version=2,
        )
        due = datetime.now(UTC) + timedelta(hours=24)
        return await store.request_approval(conversation, key, due, "refund")


async def test_a_supervisor_sees_the_stores_pending_approvals_with_their_rules(
    client: httpx2.AsyncClient, engine: AsyncEngine
) -> None:
    approval = await _pending_approval(engine)
    home = await _pending_approval(engine, HOME)

    rows = (
        await client.get(f"/console/stores/{OUTDOOR}/approvals", headers=_as(SUPERVISOR_OUTDOOR))
    ).json()["approvals"]

    ids = [row["id"] for row in rows]
    assert str(approval.id) in ids and str(home.id) not in ids
    row = rows[ids.index(str(approval.id))]
    assert row["change"] == "refund $120.00 on order EO-200002"
    assert row["rules"] == [
        {
            "id": "refund-approval-amount",
            "reason": "Refunds over $100 are reviewed by the support team first. Earlier "
            "refunds on the order count toward the $100.",
        }
    ]


async def test_a_decision_is_sent_to_the_approvals_workflow_as_the_signed_in_user(
    client: httpx2.AsyncClient, engine: AsyncEngine, decisions: Decisions
) -> None:
    approval = await _pending_approval(engine)
    path = f"/console/stores/{OUTDOOR}/approvals/{approval.id}/decision"

    no_note = await client.post(path, json={"approved": False}, headers=_as(SUPERVISOR_OUTDOOR))
    other_store = await client.post(
        f"/console/stores/{HOME}/approvals/{approval.id}/decision",
        json={"approved": True},
        headers=_as(ADMIN_BOTH),
    )
    sent = await client.post(
        path,
        json={"approved": False, "note": "Please send a photo"},
        headers=_as(SUPERVISOR_OUTDOOR),
    )
    with tenant_scope(OUTDOOR):  # the workflow records it
        await AgentStore(sessions(engine)).decide_approval(
            approval.id, "rejected", "sam", "Please send a photo"
        )
    again = await client.post(path, json={"approved": True}, headers=_as(SUPERVISOR_OUTDOOR))

    assert no_note.status_code == 422
    assert other_store.status_code == 404
    assert sent.status_code == 200
    assert decisions.sent == [
        (approval.workflow_id, Decision(approved=False, by="sam", note="Please send a photo"))
    ]
    assert (
        again.status_code == 409 and again.json()["detail"] == "This approval is already rejected"
    )


async def test_a_decision_when_temporal_is_down_says_to_try_again(
    client: httpx2.AsyncClient, engine: AsyncEngine, decisions: Decisions
) -> None:
    approval = await _pending_approval(engine)
    decisions.down = True

    response = await client.post(
        f"/console/stores/{OUTDOOR}/approvals/{approval.id}/decision",
        json={"approved": True},
        headers=_as(SUPERVISOR_OUTDOOR),
    )

    assert response.status_code == 503


async def test_an_admin_saves_a_new_policy_version_based_on_the_one_they_opened(
    client: httpx2.AsyncClient, engine: AsyncEngine
) -> None:
    path = f"/console/stores/{HOME}/policy"
    opened = (await client.get(path, headers=_as(ADMIN_BOTH))).json()
    edited = opened["source"].replace("version: 2", "version: 99")  # the server numbers it

    saved = await client.put(
        path, json={"source": edited, "based_on": opened["version"]}, headers=_as(ADMIN_BOTH)
    )
    stale = await client.put(
        path, json={"source": edited, "based_on": opened["version"]}, headers=_as(ADMIN_BOTH)
    )
    invalid = await client.put(
        path,
        json={"source": "rules: []\ndefaults: {}", "based_on": opened["version"] + 1},
        headers=_as(ADMIN_BOTH),
    )
    now = (await client.get(path, headers=_as(ADMIN_BOTH))).json()
    outdoor = (
        await client.get(f"/console/stores/{OUTDOOR}/policy", headers=_as(ADMIN_BOTH))
    ).json()

    assert opened["version"] == TENANTS[HOME].policy.version and opened["saved_by"] is None
    assert saved.json() == {"version": opened["version"] + 1}
    assert stale.status_code == 409
    assert (
        stale.json()["detail"]
        == f"The policy changed since you opened it: it's now version {opened['version'] + 1}"
    )
    assert invalid.status_code == 422 and "no default for" in invalid.json()["detail"]
    assert now["version"] == opened["version"] + 1 and now["saved_by"] == "ada"
    assert f"version: {opened['version'] + 1}" in now["source"]
    assert [v["version"] for v in now["history"]] == [opened["version"] + 1]
    assert outdoor["version"] == TENANTS[OUTDOOR].policy.version  # the other store's is its own


async def test_a_saved_policy_keeps_the_files_line_endings(
    client: httpx2.AsyncClient, engine: AsyncEngine
) -> None:
    path = f"/console/stores/{HOME}/policy"
    opened = (await client.get(path, headers=_as(ADMIN_BOTH))).json()
    from_a_browser = opened["source"].replace("\n", "\r\n")

    await client.put(
        path,
        json={"source": from_a_browser, "based_on": opened["version"]},
        headers=_as(ADMIN_BOTH),
    )
    saved = (await client.get(path, headers=_as(ADMIN_BOTH))).json()["source"]

    assert "\r" not in saved

    def unversioned(source: str) -> list[str]:
        return [line for line in source.split("\n") if not line.startswith("version:")]

    assert unversioned(saved) == unversioned(opened["source"])


async def test_the_higher_version_of_the_file_and_the_saved_one_is_in_use(
    engine: AsyncEngine,
) -> None:
    policies = Policies(sessions(engine), TENANTS, TENANTS_DIR)
    file = TENANTS[OUTDOOR].policy
    try:
        with tenant_scope(OUTDOOR):
            source = (await policies.source(OUTDOOR)).source
            await policies.save(OUTDOOR, source, file.version, "ada")
            saved = await policies.current(OUTDOOR)
            newer_file = {
                OUTDOOR: TENANTS[OUTDOOR].model_copy(
                    update={"policy": file.model_copy(update={"version": file.version + 5})}
                )
            }
            bumped = await Policies(sessions(engine), newer_file, TENANTS_DIR).current(OUTDOOR)
    finally:
        async with engine.begin() as conn:  # the other tests use Outdoor's policy file
            await conn.execute(text("DELETE FROM policies WHERE tenant_id = :t"), {"t": OUTDOOR})

    assert saved.version == file.version + 1
    assert bumped.version == file.version + 5  # a newer policy.yaml takes over again


async def test_an_admin_sets_the_widgets_theme(client: httpx2.AsyncClient) -> None:
    path = f"/console/stores/{OUTDOOR}/theme"
    theme = {"color": "#2f5d50", "logo_url": "https://cdn.example/logo.png"}

    bad = await client.put(path, json={"color": "green", "logo_url": None}, headers=_as(ADMIN_BOTH))
    script = await client.put(
        path, json={"color": None, "logo_url": "javascript:alert(1)"}, headers=_as(ADMIN_BOTH)
    )
    saved = await client.put(path, json=theme, headers=_as(ADMIN_BOTH))
    read = await client.get(path, headers=_as(ADMIN_BOTH))
    home = await client.get(f"/console/stores/{HOME}/theme", headers=_as(ADMIN_BOTH))

    assert bad.status_code == script.status_code == 422
    assert saved.json() == read.json() == theme
    assert home.json() == {"color": None, "logo_url": None}


async def test_an_admin_sets_the_rollout_stages(
    client: httpx2.AsyncClient, engine: AsyncEngine
) -> None:
    path = f"/console/stores/{OUTDOOR}/rollout"
    async with engine.begin() as conn:  # as no admin has set any yet
        await conn.execute(text("DELETE FROM rollout_stages"))
    try:
        before = await client.get(path, headers=_as(ADMIN_BOTH))
        unknown = await client.put(
            path, json={"intent": "smalltalk", "stage": "shadow"}, headers=_as(ADMIN_BOTH)
        )
        canary = await client.put(
            path, json={"intent": "*", "stage": "canary"}, headers=_as(ADMIN_BOTH)
        )
        await client.put(path, json={"intent": "*", "stage": "shadow"}, headers=_as(ADMIN_BOTH))
        after = await client.put(
            path,
            json={"intent": "order_status", "stage": "production"},
            headers=_as(ADMIN_BOTH),
        )
        home = await client.get(f"/console/stores/{HOME}/rollout", headers=_as(ADMIN_BOTH))
    finally:
        async with engine.begin() as conn:  # the other tests run in production
            await conn.execute(text("DELETE FROM rollout_stages"))

    assert before.json()["default"] == {"stage": "production", "updated_by": None, "at": None}
    assert before.json()["stages"] == ["off", "shadow", "production"]
    assert set(before.json()["intents"]) == {
        "order_status",
        "shipping_delivery",
        "returns_refunds",
        "damaged_defective",
        "warranty",
        "order_change_cancel",
        "product_question",
        "account",
    }
    assert unknown.status_code == canary.status_code == 422
    body = after.json()
    assert (body["default"]["stage"], body["default"]["updated_by"]) == ("shadow", "ada")
    assert body["intents"]["order_status"]["stage"] == "production"
    assert body["intents"]["returns_refunds"] is None  # takes the default
    assert home.json()["default"]["stage"] == "production"  # each store its own


async def test_shadow_modes_twins_are_never_listed(
    client: httpx2.AsyncClient, engine: AsyncEngine
) -> None:
    store = AgentStore(sessions(engine))
    real = await _conversation(store, OUTDOOR, "Where is my order?")
    with tenant_scope(OUTDOOR):
        await store.escalate(real, "system", "shadow", "summary")
        twin = await store.twin(real)
        await store.escalate(twin, "system", "the AI would hand over", "summary")

    listed = await client.get(f"/console/stores/{OUTDOOR}/conversations", headers=_as(ADMIN_BOTH))
    queue = await client.get(f"/console/stores/{OUTDOOR}/escalations", headers=_as(ADMIN_BOTH))
    opened = await client.get(
        f"/console/stores/{OUTDOOR}/conversations/{twin.id}", headers=_as(ADMIN_BOTH)
    )

    listed_ids = [row["id"] for row in listed.json()["conversations"]]
    queued_ids = [row["id"] for row in queue.json()["escalations"]]
    assert str(real.id) in listed_ids and str(real.id) in queued_ids
    assert str(twin.id) not in listed_ids + queued_ids
    assert opened.status_code == 404


async def test_a_card_number_in_a_reply_is_removed(
    client: httpx2.AsyncClient, engine: AsyncEngine, helpdesk: Helpdesk
) -> None:
    conversation = await _escalated(AgentStore(sessions(engine)), OUTDOOR)
    await client.post(_path(conversation, "takeover"), headers=_as(AGENT_OUTDOOR))

    await client.post(
        _path(conversation, "messages"),
        json={"text": "Is your card 4111 1111 1111 1111?"},
        headers=_as(AGENT_OUTDOOR),
    )
    detail = (await client.get(_path(conversation), headers=_as(AGENT_OUTDOOR))).json()

    assert detail["messages"][-1]["text"] == "Is your card [REDACTED_CARD]?"
    assert helpdesk.comments[-1][1] == "Is your card [REDACTED_CARD]?"


async def test_messages_show_emails_and_phone_numbers_as_written(
    client: httpx2.AsyncClient, engine: AsyncEngine
) -> None:
    store = AgentStore(sessions(engine))
    conversation = await _escalated(store, OUTDOOR)
    with tenant_scope(OUTDOOR):
        await store.add_message(conversation, "customer", "Call 415-555-0132 or jane@example.com")

    detail = (await client.get(_path(conversation), headers=_as(AGENT_OUTDOOR))).json()
    listed = (
        await client.get(f"/console/stores/{OUTDOOR}/conversations", headers=_as(AGENT_OUTDOOR))
    ).json()

    assert detail["messages"][-1]["text"] == "Call 415-555-0132 or jane@example.com"
    (preview,) = [
        c["last_message"] for c in listed["conversations"] if c["id"] == str(conversation.id)
    ]
    assert preview["text"] == "Call 415-555-0132 or jane@example.com"


async def test_a_reply_in_an_email_conversation_is_emailed_to_the_customer(
    client: httpx2.AsyncClient, engine: AsyncEngine, decisions: Decisions
) -> None:
    store = AgentStore(sessions(engine))
    thread = f"<{uuid.uuid4().hex}@example.com>"
    with tenant_scope(OUTDOOR):
        conversation = await store.conversation(OUTDOOR, "email", thread)
        await store.add_email(
            conversation,
            {
                "message_id": thread,
                "thread_id": thread,
                "in_reply_to": None,
                "references": [],
                "subject": "My order",
                "sender": {"address": "pat.lee@example.com", "name": "Pat Lee"},
                "body": "I need a person",
            },
            "I need a person",
            [],
        )
        await store.escalate(conversation, "system", "asked for a person", "summary")
    await client.post(_path(conversation, "takeover"), headers=_as(AGENT_OUTDOOR))

    await client.post(
        _path(conversation, "messages"),
        json={"text": "Hi Pat, I'm on it."},
        headers=_as(AGENT_OUTDOOR),
    )

    with tenant_scope(OUTDOOR):
        work = await store.email_work(conversation.id)
        assert work is not None and work[0] == "send"
        reply = await store.email(work[1])
    assert (reply.direction, reply.status, reply.body) == (
        "outbound",
        "pending",
        "Hi Pat, I'm on it.",
    )
    assert (reply.in_reply_to, reply.subject) == (thread, "Re: My order")
    assert reply.recipient == {"address": "pat.lee@example.com", "name": "Pat Lee"}
    assert decisions.woken == [conversation.id]


# --- Shadow mode (item 5.1 part B) -------------------------------------------------------


async def _shadowed(
    engine: AsyncEngine,
    tenant_id: str = OUTDOOR,
    *,
    ai_intent: str = "returns_refunds",
    handed_over: bool = False,
    actions: tuple[tuple[str, str, dict[str, Any], str], ...] = (),
) -> Conversation:
    """A conversation in shadow mode, with the team, and the AI's would-be reply to its
    message: its intent, whether it handed over, and its actions (tool, order, args, the
    policy's outcome)."""
    store = AgentStore(sessions(engine))
    conversation = await _conversation(store, tenant_id, "I'd like a refund for EO-1043")
    with tenant_scope(tenant_id):
        await store.to_shadow(conversation, "shadow")
        await store.escalate(conversation, "system", "shadow", "summary")
        await store.set_ticket(conversation, "5001")
        twin = await store.twin(conversation)
        for tool, order_id, args, outcome in actions:
            await store.record_shadow_action(twin, tool, order_id, args, outcome, ["r1"], 1)
        message_id = await store.next_shadowed(conversation.id)
        assert message_id is not None
        await store.record_shadow_reply(
            conversation, message_id, "I've refunded $42 on EO-1043.", handed_over, None
        )
    async with engine.begin() as conn:  # what its triage found
        await conn.execute(
            text("UPDATE conversations SET intent = :intent WHERE id = :id"),
            {"intent": ai_intent, "id": twin.id},
        )
    with tenant_scope(tenant_id):
        return await store.get(conversation.id)


REFUND = ("issue_refund", "EO-1043", {"amount": 42.0}, "allow")
DENIED = ("issue_refund", "EO-1043", {"amount": 900.0}, "deny")
REFUNDED = {"intent": "returns_refunds", "action": "issue_refund", "order_id": "eo-1043"}


async def test_the_ais_side_is_hidden_from_whoever_may_answer_until_finished(
    client: httpx2.AsyncClient, engine: AsyncEngine
) -> None:
    conversation = await _shadowed(engine, actions=(REFUND, DENIED))
    store = AgentStore(sessions(engine))

    queued = (await client.get(_path(conversation), headers=_as(AGENT_OUTDOOR))).json()
    supervisor = (await client.get(_path(conversation), headers=_as(SUPERVISOR_OUTDOOR))).json()
    await client.post(_path(conversation, "takeover"), headers=_as(AGENT_OUTDOOR))
    with tenant_scope(OUTDOOR):
        await store.add_message(conversation, "customer", "Any news?")
    olivia = (await client.get(_path(conversation), headers=_as(AGENT_OUTDOOR))).json()
    noah = (await client.get(_path(conversation), headers=_as(OTHER_AGENT_OUTDOOR))).json()
    production = (
        await client.get(_path(await _escalated(store, OUTDOOR)), headers=_as(SUPERVISOR_OUTDOOR))
    ).json()

    assert queued["shadow"]["hidden"] and queued["shadow"]["replies"] == {}  # any agent may take it
    assert olivia["shadow"]["hidden"]  # she has it
    assert not supervisor["shadow"]["hidden"] and not noah["shadow"]["hidden"]
    first = supervisor["messages"][0]
    assert supervisor["shadow"]["ai_intent"] == "returns_refunds"
    assert supervisor["shadow"]["replies"][first["id"]] == {
        "text": "I've refunded $42 on EO-1043.",
        "at": supervisor["shadow"]["replies"][first["id"]]["at"],
        "handed_over": False,
        "handover_reason": None,
        "actions": [
            {"action": "refund $42.00 on order EO-1043", "policy": "allow", "rules": ["r1"]},
            {"action": "refund $900.00 on order EO-1043", "policy": "deny", "rules": ["r1"]},
        ],
    }
    assert not supervisor["shadow"]["working"] and noah["shadow"]["working"]  # "Any news?"
    assert production["shadow"] is None


async def test_finishing_compares_resolves_and_solves_the_ticket(
    client: httpx2.AsyncClient, engine: AsyncEngine, helpdesk: Helpdesk
) -> None:
    conversation = await _shadowed(engine, actions=(REFUND,))
    await client.post(_path(conversation, "takeover"), headers=_as(AGENT_OUTDOOR))

    finished = await client.post(
        _path(conversation, "finish"),
        json={**REFUNDED, "amount": "41.00"},
        headers=_as(AGENT_OUTDOOR),
    )
    detail = (await client.get(_path(conversation), headers=_as(AGENT_OUTDOOR))).json()

    assert finished.status_code == 200, finished.text
    assert finished.json()["status"] == "resolved"
    assert finished.json()["agreed"] == {
        "intent": True,
        "action": True,  # $41 is within 5% of $42
        "handover": True,
        "all": True,
    }
    assert detail["status"] == "resolved"
    outcome = detail["shadow"]["outcome"]  # no longer hidden from her
    assert (outcome["finished_by"], outcome["action"], outcome["ai_action"]) == (
        "olivia",
        "refund $41.00 on order eo-1043",
        "refund $42.00 on order EO-1043",
    )
    events = [(e["event"], e["actor"]) for e in detail["audit"]]
    assert ("shadow.finished", "olivia") in events and ("conversation.resolved", "olivia") in events
    assert helpdesk.comments[-1] == (
        "5001",
        "Finished in SolveStar's console: refund $41.00 on order eo-1043.",
        "olivia",
    )
    assert helpdesk.statuses == [("5001", "solved")]


async def test_only_the_staff_member_who_has_a_shadowed_conversation_finishes_it(
    client: httpx2.AsyncClient, engine: AsyncEngine
) -> None:
    conversation = await _shadowed(engine)
    production = await _escalated(AgentStore(sessions(engine)), OUTDOOR)
    none = {"intent": "returns_refunds", "action": "none"}

    not_taken = await client.post(
        _path(conversation, "finish"), json=none, headers=_as(AGENT_OUTDOOR)
    )
    await client.post(_path(conversation, "takeover"), headers=_as(AGENT_OUTDOOR))
    noah = await client.post(
        _path(conversation, "finish"), json=none, headers=_as(OTHER_AGENT_OUTDOOR)
    )
    await client.post(_path(production, "takeover"), headers=_as(AGENT_OUTDOOR))
    not_shadowed = await client.post(
        _path(production, "finish"), json=none, headers=_as(AGENT_OUTDOOR)
    )
    incomplete = [
        await client.post(_path(conversation, "finish"), json=body, headers=_as(AGENT_OUTDOOR))
        for body in (
            REFUNDED,  # no amount
            {**none, "order_id": "EO-1043"},  # an order without a change
            {"intent": "returns_refunds", "action": "cancel_order"},  # no order
            {**none, "amount": "5.00"},
            {"intent": "smalltalk", "action": "none"},
        )
    ]

    assert not_taken.status_code == noah.status_code == 409
    assert not_taken.json()["detail"] == "Take over the conversation to finish it"
    assert not_shadowed.status_code == 409
    assert not_shadowed.json()["detail"] == "Only a shadowed conversation is finished here"
    assert [r.status_code for r in incomplete] == [422] * 5


async def test_finishing_again_replaces_the_outcome(
    client: httpx2.AsyncClient, engine: AsyncEngine
) -> None:
    store = AgentStore(sessions(engine))
    conversation = await _shadowed(engine, actions=(REFUND,))
    await client.post(_path(conversation, "takeover"), headers=_as(AGENT_OUTDOOR))
    await client.post(
        _path(conversation, "finish"),
        json={**REFUNDED, "amount": "42.00"},
        headers=_as(AGENT_OUTDOOR),
    )
    with tenant_scope(OUTDOOR):  # the customer writes again, and it's with the team again
        assert await store.reopen(conversation)
        await store.escalate(conversation, "system", "shadow", "summary")
    await client.post(_path(conversation, "takeover"), headers=_as(AGENT_OUTDOOR))  # still hers

    again = await client.post(
        _path(conversation, "finish"),
        json={"intent": "returns_refunds", "action": "handed_on"},
        headers=_as(AGENT_OUTDOOR),
    )

    assert again.json()["agreed"]["all"] is False
    async with engine.connect() as conn:
        rows = (
            await conn.execute(
                text("SELECT finished_by, action FROM shadow_outcomes WHERE conversation_id = :id"),
                {"id": conversation.id},
            )
        ).all()
    assert rows == [("olivia", "handed_on")]


async def test_the_shadow_report_per_intent_with_its_disagreements_and_denied_actions(
    client: httpx2.AsyncClient, engine: AsyncEngine
) -> None:
    agreeing = await _shadowed(engine, HOME, actions=(REFUND,))
    disagreeing = await _shadowed(engine, HOME, ai_intent="damaged_defective", actions=(DENIED,))
    for conversation, body in (
        (agreeing, {**REFUNDED, "amount": "42.00"}),
        (disagreeing, {"intent": "returns_refunds", "action": "handed_on"}),
    ):
        await client.post(_path(conversation, "takeover"), headers=_as(ADMIN_BOTH))
        await client.post(_path(conversation, "finish"), json=body, headers=_as(ADMIN_BOTH))

    report = (
        await client.get(f"/console/stores/{HOME}/shadow?days=7", headers=_as(ADMIN_BOTH))
    ).json()
    outdoor = (
        await client.get(f"/console/stores/{OUTDOOR}/shadow", headers=_as(SUPERVISOR_OUTDOOR))
    ).json()

    assert (report["days"], report["target"]) == (7, 0.9)
    (refunds,) = report["intents"]
    assert refunds["intent"] == "returns_refunds" and refunds["conversations"] == 2
    assert refunds["agreed"] == {"intent": 1, "action": 2, "handover": 1, "all": 1}
    assert refunds["rates"]["all"] == 0.5 and report["total"]["conversations"] == 2
    (disagreement,) = report["disagreements"]
    assert disagreement["conversation_id"] == str(disagreeing.id)
    assert (disagreement["ai_intent"], disagreement["action"], disagreement["ai_action"]) == (
        "damaged_defective",
        "handed on",
        "no change",  # its refund would have been denied
    )
    assert disagreement["agreed"] == {"intent": False, "action": True, "handover": False}
    assert report["denied"] == 1
    assert report["denied_actions"][0]["action"] == "refund $900.00 on order EO-1043"
    assert str(disagreeing.id) not in str(outdoor)  # each store its own
