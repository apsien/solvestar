"""Runs the worker: the workflows (approvals, conversations and their email replies,
knowledge-base ingestion) and their activities on the task queue (DESIGN.md §11). Needs
Temporal (`make up`), the database, the store's API, the gateway, and SMTP (Mailpit).

uv run python -m solvestar_worker
"""

import asyncio
import logging
import os
import signal
from datetime import timedelta

from temporalio.client import Client
from temporalio.contrib.opentelemetry import TracingInterceptor
from temporalio.runtime import OpenTelemetryConfig, Runtime, TelemetryConfig
from temporalio.worker import Worker

import solvestar_telemetry as telemetry
from solvestar_api.agent.agent import Agent
from solvestar_api.agent.approvals import ApprovalSteps
from solvestar_api.agent.lifecycle import LifecycleSteps
from solvestar_api.agent.store import AgentStore
from solvestar_api.email.replies import EmailSteps
from solvestar_api.retrieval.ingest import IngestSteps
from solvestar_api.services import build_services
from solvestar_db.scope import current_tenant, sessions
from solvestar_pii import logs
from solvestar_worker.activities import (
    ApprovalActivities,
    EmailActivities,
    IngestionActivities,
    LifecycleActivities,
    ShadowActivities,
)
from solvestar_worker.workflows import (
    ApprovalWorkflow,
    ConversationWorkflow,
    KbIngestionWorkflow,
    ShadowWorkflow,
)


def stop_on_signals() -> asyncio.Event:
    """Set on SIGTERM (a container being stopped) or SIGINT (Ctrl-C)."""
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, stop.set)
    return stop


def _runtime() -> Runtime | None:
    """With telemetry on, the SDK's own metrics (workflow and activity failures, task
    latency; DESIGN.md §16.2) go to the collector too."""
    endpoint = os.environ.get(telemetry.ENDPOINT)
    if not endpoint:
        return None  # the default runtime
    metrics = OpenTelemetryConfig(
        url=f"{endpoint}/v1/metrics", http=True, metric_periodicity=timedelta(seconds=15)
    )
    return Runtime(telemetry=TelemetryConfig(metrics=metrics))


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logs.install()  # prohibited data removed, emails and phones masked (DESIGN.md §15)
    telemetry.setup("solvestar-worker", current_tenant)
    async with build_services() as services:
        settings = services.settings
        agent = Agent(
            services.engine,
            services.gateway,
            services.retriever,
            services,
            services.tenants,
            settings,
            services.workflows,  # a handoff here starts its conversation's workflow too
        )
        store = AgentStore(sessions(services.engine))
        approvals = ApprovalActivities(
            ApprovalSteps(store, services, agent.execute_approved, agent.hand_over), store
        )
        lifecycle = LifecycleActivities(
            LifecycleSteps(
                store, services, services.tenants, agent.ensure_ticket, agent.file_resolved
            ),
            store,
        )
        email = EmailActivities(
            EmailSteps(
                store,
                services.tenants,
                services.email_sender,
                agent.handle_message,
                agent.hand_over,
            ),
            store,
        )
        shadow = ShadowActivities(agent, store)
        ingestion = IngestionActivities(
            IngestSteps(services.engine, services.gateway, services.help_center)
        )
        client = await Client.connect(
            settings.temporal_address,
            namespace=settings.temporal_namespace,
            interceptors=[TracingInterceptor()],  # its workers' workflows and activities too
            runtime=_runtime(),
        )
        worker = Worker(
            client,
            task_queue=settings.temporal_task_queue,
            workflows=[ApprovalWorkflow, ConversationWorkflow, KbIngestionWorkflow, ShadowWorkflow],
            activities=[
                *approvals.all(),
                *lifecycle.all(),
                *email.all(),
                *shadow.all(),
                *ingestion.all(),
            ],
            # Stopped (SIGTERM, as when a container is stopped): running activities get this
            # long to finish before they're cancelled; Temporal retries them elsewhere.
            graceful_shutdown_timeout=timedelta(seconds=20),
        )
        stop = stop_on_signals()
        logging.info("Worker running on task queue %s", settings.temporal_task_queue)
        async with worker:  # on leaving: stops polling, lets running activities finish
            await stop.wait()
        logging.info("Worker stopped")


if __name__ == "__main__":
    asyncio.run(main())
