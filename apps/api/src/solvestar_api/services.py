"""Builds what the api's commands need from settings and tenant configuration: the
database, the gateway client, the retriever, and adapters for each tenant's systems."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

import httpx2
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

import solvestar_telemetry as telemetry
from solvestar_adapters.eastwind import EastwindAdapter
from solvestar_adapters.smtp import SmtpSender
from solvestar_api.agent.workflows import TemporalWorkflows
from solvestar_api.gateway import GatewayClient
from solvestar_api.retrieval.search import Retriever
from solvestar_api.settings import Settings
from solvestar_api.tenants.config import TenantConfig, load_tenant_configs
from solvestar_pii import crypto


@dataclass(frozen=True)
class Services:
    settings: Settings
    tenants: dict[str, TenantConfig]
    engine: AsyncEngine
    gateway: GatewayClient
    retriever: Retriever
    eastwind: httpx2.AsyncClient
    workflows: TemporalWorkflows

    @property
    def email_sender(self) -> SmtpSender:
        return SmtpSender(self.settings.smtp_host, self.settings.smtp_port)

    def help_center(self, tenant_id: str) -> EastwindAdapter:
        source = self.tenants[tenant_id].help_center
        if source is None:
            raise ValueError(f"Tenant {tenant_id} has no help_center in its configuration")
        return self._eastwind(source.adapter, source.store)

    def commerce(self, tenant_id: str) -> EastwindAdapter:
        source = self.tenants[tenant_id].commerce
        return self._eastwind(source.adapter, source.store)

    def order_actions(self, tenant_id: str) -> EastwindAdapter:
        return self.commerce(tenant_id)

    def helpdesk(self, tenant_id: str) -> EastwindAdapter | None:
        source = self.tenants[tenant_id].helpdesk
        return self._eastwind(source.adapter, source.store) if source else None

    def notifications(self, tenant_id: str) -> EastwindAdapter | None:
        source = self.tenants[tenant_id].notifications
        return self._eastwind(source.adapter, source.store) if source else None

    def _eastwind(self, adapter: str, store: str) -> EastwindAdapter:
        if adapter != "eastwind":
            raise ValueError(f"Unknown adapter {adapter!r}")
        return EastwindAdapter(self.eastwind, store=store)


@asynccontextmanager
async def build_services(settings: Settings | None = None) -> AsyncIterator[Services]:
    settings = settings or Settings()
    tenants = {config.id: config for config in load_tenant_configs(settings.tenants_dir)}
    # Ten kept open: with SQLAlchemy's five, the busier moments of a load test opened and
    # closed the overflow connections over and over (4.7).
    engine = create_async_engine(settings.database_url, pool_size=10, max_overflow=10)
    telemetry.instrument_engine(engine)
    # Ingestion embeds up to 64 chunks per call; allow for retries inside the gateway.
    if settings.gateway_api_key is None:
        raise RuntimeError("GATEWAY_API_KEY is not set: add it to .env (README, Getting started)")
    if settings.pii_encryption_key is None:
        raise RuntimeError(
            "PII_ENCRYPTION_KEY is not set: add it to .env (.env.example says how to make one)"
        )
    crypto.use_key(settings.pii_encryption_key.get_secret_value())
    gateway_http = httpx2.AsyncClient(
        base_url=settings.gateway_url,
        headers={"Authorization": f"Bearer {settings.gateway_api_key.get_secret_value()}"},
        timeout=120,
        event_hooks=telemetry.HTTP_HOOKS,
    )
    eastwind = httpx2.AsyncClient(
        base_url=settings.eastwind_api_url, timeout=10, event_hooks=telemetry.HTTP_HOOKS
    )
    gateway = GatewayClient(gateway_http)
    try:
        yield Services(
            settings=settings,
            tenants=tenants,
            engine=engine,
            gateway=gateway,
            retriever=Retriever(engine, gateway, settings.kb_min_relevance),
            eastwind=eastwind,
            workflows=TemporalWorkflows(
                settings.temporal_address, settings.temporal_namespace, settings.temporal_task_queue
            ),
        )
    finally:
        await gateway_http.aclose()
        await eastwind.aclose()
        await engine.dispose()
