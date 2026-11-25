"""A self-contained environment for an eval run.

Each run creates two throwaway databases next to the configured ones (solvestar_eval and
eastwind_eval), migrates and syncs tenants, seeds the simulated store with a fixed seed,
runs the LLM gateway and the simulated Eastwind API in this process (their FastAPI apps,
called without a network port; the store keeps the email it sends in memory), ingests both
help centers, sets up the email path for email cases (email_channel.py), and drops the
databases at the end unless asked to keep them. It needs Postgres and Redis (`make up`) and
the API keys in .env; it never touches the solvestar or eastwind_commerce databases.
"""

import asyncio
import secrets
import sys
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx2
import yaml
from alembic import command
from alembic.config import Config
from pydantic import SecretStr
from sqlalchemy import Engine, create_engine, make_url, text
from sqlalchemy.ext.asyncio import create_async_engine

from eastwind_mock.generator import STORES, generate
from eastwind_mock.main import create_app as create_eastwind_app
from eastwind_mock.seed import load
from eastwind_mock.settings import Settings as EastwindSettings
from solvestar_api.agent.agent import Agent
from solvestar_api.agent.workflows import Event, TemporalWorkflows
from solvestar_api.gateway import GatewayClient
from solvestar_api.retrieval.ingest import ingest
from solvestar_api.retrieval.search import Retriever
from solvestar_api.services import Services, connect_store_tools
from solvestar_api.settings import Settings
from solvestar_api.tenants.config import load_tenant_configs
from solvestar_api.tenants.sync import sync_tenants
from solvestar_db.models import Approval
from solvestar_evals.email_channel import EmailChannel
from solvestar_gateway.main import create_app as create_gateway_app
from solvestar_gateway.settings import Settings as GatewaySettings
from solvestar_pii import crypto

ALEMBIC_INI = Path("apps/api/alembic.ini")
SOLVESTAR_DB = "solvestar_eval"
EASTWIND_DB = "eastwind_eval"
SEED = 42


@dataclass(frozen=True)
class Options:
    prompt_overrides: dict[str, Path]  # prompt name -> file
    model_overrides: dict[str, str]  # gateway route -> model, on that route's platform
    keep: bool = False  # keep the databases after the run


@dataclass(frozen=True)
class Environment:
    services: Services
    agent: Agent
    mail: list[EmailMessage]  # what the simulated store emailed its customers
    email: EmailChannel  # for email cases
    eastwind_engine: Engine  # the seeded store, for facts
    stores: dict[str, str]  # tenant -> store
    routes: dict[str, str]  # gateway route -> primary model, as run


@asynccontextmanager
async def environment(options: Options) -> AsyncIterator[Environment]:
    base = Settings()
    solvestar_url = _database_url(base.database_url, SOLVESTAR_DB)
    eastwind_url = _database_url(base.database_url, EASTWIND_DB)
    tenants = {config.id: config for config in load_tenant_configs(base.tenants_dir)}
    stores = {tenant_id: config.commerce.store for tenant_id, config in tenants.items()}

    _note("Creating the eval databases")
    await asyncio.to_thread(_prepare_databases, base.database_url, solvestar_url, eastwind_url)
    await asyncio.to_thread(sync_tenants_url, solvestar_url, base.tenants_dir)
    eastwind_engine = create_engine(eastwind_url)
    await asyncio.to_thread(_seed, eastwind_engine)

    with TemporaryDirectory() as tmp:
        # A key for this run's own gateway, so evals don't need the one in .env.
        key = secrets.token_hex(32)
        crypto.use_key(crypto.generate_key())  # and for its own database's personal data
        gateway_settings = GatewaySettings(
            database_url=solvestar_url, gateway_api_key=SecretStr(key)
        )
        routes_file, routes = _routes(gateway_settings.routes_file, options, Path(tmp))
        gateway_app = create_gateway_app(
            gateway_settings.model_copy(update={"routes_file": routes_file})
        )
        # The stores whose agents take their order tools from the store's MCP server, each
        # with a token made for the run.
        mcp_tokens = {
            config.order_tools.store: secrets.token_urlsafe(32)
            for config in tenants.values()
            if config.order_tools
        }
        eastwind_app = create_eastwind_app(
            EastwindSettings(database_url=eastwind_url, smtp_host="", mcp_tokens=mcp_tokens)
        )
        settings = base.model_copy(
            update={
                "database_url": solvestar_url,
                "prompt_overrides": options.prompt_overrides,
                "eastwind_mcp_tokens": {k: SecretStr(v) for k, v in mcp_tokens.items()},
            }
        )
        engine = create_async_engine(solvestar_url)
        async with (
            gateway_app.router.lifespan_context(gateway_app),
            eastwind_app.router.lifespan_context(eastwind_app),
            connect_store_tools(
                settings, tenants, httpx2.ASGITransport(app=eastwind_app)
            ) as store_tools,
            httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=gateway_app),
                base_url="http://gateway",
                headers={"Authorization": f"Bearer {key}"},
                timeout=180,
            ) as gateway_http,
            httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=eastwind_app),
                base_url="http://eastwind",
                timeout=30,
            ) as eastwind_http,
        ):
            gateway = GatewayClient(gateway_http)
            services = Services(
                settings=settings,
                tenants=tenants,
                engine=engine,
                gateway=gateway,
                retriever=Retriever(engine, gateway, settings.kb_min_relevance),
                eastwind=eastwind_http,
                workflows=TemporalWorkflows(
                    settings.temporal_address,
                    settings.temporal_namespace,
                    settings.temporal_task_queue,
                ),
                store_tools=store_tools,
            )
            for tenant_id in tenants:
                _note(f"Ingesting the {tenant_id} help center")
                await ingest(engine, gateway, services.help_center(tenant_id), tenant_id)
            agent = Agent(
                engine, gateway, services.retriever, services, tenants, settings, _Waiting()
            )
            email = EmailChannel(services, agent)
            try:
                mail = eastwind_app.state.mailer.sent
                yield Environment(services, agent, mail, email, eastwind_engine, stores, routes)
            finally:
                await email.close()
                await engine.dispose()
                eastwind_engine.dispose()
                if not options.keep:
                    await asyncio.to_thread(
                        _drop_databases, base.database_url, (SOLVESTAR_DB, EASTWIND_DB)
                    )


def sync_tenants_url(url: str, tenants_dir: Path) -> None:
    engine = create_engine(url)
    try:
        sync_tenants(engine, load_tenant_configs(tenants_dir))
    finally:
        engine.dispose()


def _database_url(url: str, name: str) -> str:
    return make_url(url).set(database=name).render_as_string(hide_password=False)


def _prepare_databases(admin_url: str, solvestar_url: str, eastwind_url: str) -> None:
    _drop_databases(admin_url, (SOLVESTAR_DB, EASTWIND_DB))
    admin = create_engine(_database_url(admin_url, "postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        for name in (SOLVESTAR_DB, EASTWIND_DB):
            conn.execute(text(f'CREATE DATABASE "{name}"'))
    admin.dispose()
    config = Config(ALEMBIC_INI)
    config.attributes["database_url"] = solvestar_url
    command.upgrade(config, "head")


def _drop_databases(admin_url: str, names: tuple[str, ...]) -> None:
    admin = create_engine(_database_url(admin_url, "postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        for name in names:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    admin.dispose()


def _seed(engine: Engine) -> None:
    now = datetime.now(UTC)
    load(engine, [generate(store, seed=SEED, now=now) for store in STORES])


def _routes(routes_file: Path, options: Options, tmp: Path) -> tuple[Path, dict[str, str]]:
    """The gateway routes for this run, with any model overrides applied to a copy."""
    config = yaml.safe_load(routes_file.read_text())
    for route, model in options.model_overrides.items():
        if route not in config["routes"]:
            raise ValueError(f"Unknown gateway route {route!r}")
        config["routes"][route]["primary"]["model"] = model
    routes = {name: route["primary"]["model"] for name, route in config["routes"].items()}
    if not options.model_overrides:
        return routes_file, routes
    path = tmp / "routes.yaml"
    path.write_text(yaml.safe_dump(config))
    return path, routes


def _note(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


class _Waiting:
    """Workflows in evals, with no worker: approvals stay pending, as they would while a
    person decides, and conversations aren't resolved or closed during a run."""

    async def start(self, approval: Approval, sla: timedelta) -> None:
        pass

    async def conversation_event(self, conversation_id: uuid.UUID, event: Event) -> None:
        pass

    async def shadow_event(self, conversation_id: uuid.UUID) -> None:
        pass  # evals run in production
