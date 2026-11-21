"""SolveStar API service. Endpoints so far: health, the chat channel (chat/routes.py), the
console (console/routes.py), helpdesk webhooks (webhooks.py), and inbound email
(email/routes.py)."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx2
import redis.asyncio as redis
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

import solvestar_telemetry as telemetry
from solvestar_api.agent.agent import Agent
from solvestar_api.agent.store import AgentStore
from solvestar_api.chat.guard import ChatGuard
from solvestar_api.chat.routes import WIDGET_KEY_HEADER, ChatService
from solvestar_api.chat.routes import router as chat_router
from solvestar_api.console.auth import IssuerKeys, TokenVerifier
from solvestar_api.console.routes import ConsoleService
from solvestar_api.console.routes import router as console_router
from solvestar_api.email.queue import EmailQueue
from solvestar_api.email.routes import EmailService
from solvestar_api.email.routes import router as email_router
from solvestar_api.policies import Policies
from solvestar_api.services import build_services
from solvestar_api.settings import Settings
from solvestar_api.webhooks import WebhookService
from solvestar_api.webhooks import router as webhooks_router
from solvestar_db.scope import current_tenant, sessions
from solvestar_pii import logs


def create_app(
    settings: Settings | None = None,
    chat: ChatService | None = None,
    console: ConsoleService | None = None,
    webhooks: WebhookService | None = None,
    email: EmailService | None = None,
) -> FastAPI:
    """Pass `chat`, `console`, `webhooks` and `email` to use ready-made services (tests);
    otherwise they are built at startup."""
    logs.install()  # prohibited data removed, emails and phones masked (DESIGN.md §15)
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if any(service is not None for service in (chat, console, webhooks, email)):
            yield
            return
        async with build_services(settings) as services:
            redis_client = redis.Redis.from_url(settings.redis_url)
            issuer_http = httpx2.AsyncClient(timeout=10)
            agent = Agent(
                services.engine,
                services.gateway,
                services.retriever,
                services,
                services.tenants,
                settings,
                services.workflows,
            )
            app.state.chat = ChatService(
                agent,
                AgentStore(sessions(services.engine)),
                ChatGuard(redis_client),
                services.tenants,
                settings,
            )
            app.state.console = ConsoleService(
                sessions(services.engine),
                services.tenants,
                TokenVerifier(
                    IssuerKeys(issuer_http, settings.console_issuer),
                    settings.console_issuer,
                    settings.console_audience,
                ),
                services.helpdesk,
                Policies(sessions(services.engine), services.tenants, settings.tenants_dir),
                services.workflows,
                services.workflows,
            )
            app.state.webhooks = WebhookService(
                sessions(services.engine),
                {t: s.get_secret_value() for t, s in settings.helpdesk_webhook_secrets.items()},
                services.workflows,
            )
            secret = settings.email_webhook_secret
            app.state.email = EmailService(
                sessions(services.engine),
                services.tenants,
                secret.get_secret_value() if secret else None,
                services.workflows,
            )
            email_queue = EmailQueue(sessions(services.engine))  # for its metrics
            reading = asyncio.create_task(email_queue.run())
            try:
                yield
            finally:
                reading.cancel()
                email_queue.stop()
                await app.state.chat.finish_turns()
                await redis_client.aclose()
                await issuer_http.aclose()

    app = FastAPI(title="SolveStar API", lifespan=lifespan)
    if chat is not None:
        app.state.chat = chat
    if console is not None:
        app.state.console = console
    if webhooks is not None:
        app.state.webhooks = webhooks
    if email is not None:
        app.state.email = email
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.chat_allowed_origins,
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type", WIDGET_KEY_HEADER],
    )
    telemetry.instrument_app(app)
    app.include_router(chat_router)
    app.include_router(console_router)
    app.include_router(webhooks_router)
    app.include_router(email_router)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok", "version": telemetry.VERSION}

    return app


telemetry.setup("solvestar-api", current_tenant)
app = create_app()
