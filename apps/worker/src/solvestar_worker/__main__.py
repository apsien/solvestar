"""Runs the worker: the workflows (approvals, conversations) and their activities on the
task queue (DESIGN.md §11). Needs Temporal (`make up`), the database, and the store's API.

uv run python -m solvestar_worker
"""

import asyncio
import logging

from sqlalchemy.ext.asyncio import async_sessionmaker
from temporalio.client import Client
from temporalio.worker import Worker

from solvestar_api.agent.agent import Agent
from solvestar_api.agent.approvals import ApprovalSteps
from solvestar_api.agent.lifecycle import LifecycleSteps
from solvestar_api.agent.store import AgentStore
from solvestar_api.services import build_services
from solvestar_worker.activities import ApprovalActivities, LifecycleActivities
from solvestar_worker.workflows import ApprovalWorkflow, ConversationWorkflow


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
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
        store = AgentStore(async_sessionmaker(services.engine, expire_on_commit=False))
        approvals = ApprovalActivities(
            ApprovalSteps(store, services, agent.execute_approved, agent.hand_over)
        )
        lifecycle = LifecycleActivities(
            LifecycleSteps(
                store, services, services.tenants, agent.ensure_ticket, agent.file_resolved
            )
        )
        client = await Client.connect(
            settings.temporal_address, namespace=settings.temporal_namespace
        )
        worker = Worker(
            client,
            task_queue=settings.temporal_task_queue,
            workflows=[ApprovalWorkflow, ConversationWorkflow],
            activities=[approvals.decide, approvals.execute, approvals.finish, *lifecycle.all()],
        )
        logging.info("Worker running on task queue %s", settings.temporal_task_queue)
        await worker.run()


if __name__ == "__main__":
    asyncio.run(main())
