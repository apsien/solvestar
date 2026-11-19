"""SolveStar API service. Endpoints so far: health, and the chat channel (chat/routes.py)."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import redis.asyncio as redis
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.ext.asyncio import async_sessionmaker

from solvestar_api.agent.agent import Agent
from solvestar_api.agent.store import AgentStore
from solvestar_api.chat.guard import ChatGuard
from solvestar_api.chat.routes import WIDGET_KEY_HEADER, ChatService
from solvestar_api.chat.routes import router as chat_router
from solvestar_api.services import build_services
from solvestar_api.settings import Settings


def create_app(settings: Settings | None = None, chat: ChatService | None = None) -> FastAPI:
    """Pass `chat` to use a ready-made chat service (tests); otherwise it is built at
    startup."""
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if chat is not None:
            yield
            return
        async with build_services(settings) as services:
            redis_client = redis.Redis.from_url(settings.redis_url)
            agent = Agent(
                services.engine,
                services.gateway,
                services.retriever,
                services,
                services.tenants,
                settings,
                services.approvals,
            )
            app.state.chat = ChatService(
                agent,
                AgentStore(async_sessionmaker(services.engine, expire_on_commit=False)),
                ChatGuard(redis_client),
                services.tenants,
                settings,
            )
            try:
                yield
            finally:
                await app.state.chat.finish_turns()
                await redis_client.aclose()

    app = FastAPI(title="SolveStar API", lifespan=lifespan)
    if chat is not None:
        app.state.chat = chat
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.chat_allowed_origins,
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type", WIDGET_KEY_HEADER],
    )
    app.include_router(chat_router)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return app


app = create_app()
