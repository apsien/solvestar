"""Knowledge-base commands. Need the gateway (`make run-gateway`) and, for ingestion, the
Eastwind mock (`make run-eastwind`) running.

uv run python -m solvestar_api.retrieval ingest [--tenant ID] [--direct]
uv run python -m solvestar_api.retrieval search --tenant ID "question" [--top-k N] [--no-rerank]
"""

import argparse
import asyncio
import logging
import textwrap
import time
from datetime import UTC, datetime, timedelta

from temporalio.api.enums.v1 import TaskQueueType
from temporalio.api.taskqueue.v1 import TaskQueue
from temporalio.api.workflowservice.v1 import DescribeTaskQueueRequest
from temporalio.client import Client, WorkflowFailureError
from temporalio.exceptions import WorkflowAlreadyStartedError

from solvestar_api.retrieval.ingest import (
    INGESTION_WORKFLOW,
    IngestionInput,
    IngestResult,
    ingest,
    ingestion_workflow_id,
)
from solvestar_api.services import Services, build_services
from solvestar_db.scope import tenant_scope

CONNECT_TIMEOUT = 3  # seconds
# A running worker polls its task queue at least every minute or so; one that stopped is
# still listed for a few minutes, with an older last poll.
WORKER_SEEN_WITHIN = timedelta(seconds=90)


async def _ingest(services: Services, tenant_ids: list[str]) -> int:
    """In the worker's KbIngestionWorkflow, one tenant after another; waits for each."""
    settings = services.settings
    try:
        client = await asyncio.wait_for(
            Client.connect(settings.temporal_address, namespace=settings.temporal_namespace),
            CONNECT_TIMEOUT,
        )
    except Exception:
        print(
            f"Couldn't reach Temporal at {settings.temporal_address}: start it (`make up`), "
            "or ingest without the worker: `make kb-ingest DIRECT=1`."
        )
        return 1
    failed = 0
    for tenant_id in tenant_ids:
        started = time.monotonic()
        workflow_id = ingestion_workflow_id(tenant_id)
        try:
            handle = await client.start_workflow(
                INGESTION_WORKFLOW,
                IngestionInput(tenant_id),
                id=workflow_id,
                task_queue=settings.temporal_task_queue,
                result_type=IngestResult,
            )
        except WorkflowAlreadyStartedError:
            print(f"{tenant_id}: a build is already running ({workflow_id}); not started.")
            failed += 1
            continue
        print(f"{tenant_id}: started {workflow_id}; waiting for the worker (`make run-worker`)")
        if not await _worker_running(client, settings.temporal_task_queue):
            print(
                "No worker is running: the build runs when `make run-worker` starts. Ctrl-C "
                "stops waiting (the build stays queued); `make kb-ingest DIRECT=1` builds "
                "without the worker."
            )
        try:
            result = await handle.result()
        except WorkflowFailureError as exc:
            reason = getattr(exc.cause, "message", None) or str(exc.cause)
            print(f"{tenant_id}: {reason}. The active version is unchanged.")
            failed += 1
            continue
        _print(tenant_id, result, started)
    return 1 if failed else 0


async def _worker_running(client: Client, task_queue: str) -> bool:
    """Whether a worker polled the task queue recently; True if Temporal can't tell."""
    try:
        response = await client.workflow_service.describe_task_queue(
            DescribeTaskQueueRequest(
                namespace=client.namespace,
                task_queue=TaskQueue(name=task_queue),
                task_queue_type=TaskQueueType.TASK_QUEUE_TYPE_WORKFLOW,
            )
        )
    except Exception:
        return True
    now = datetime.now(UTC)
    return any(
        now - poller.last_access_time.ToDatetime(UTC) < WORKER_SEEN_WITHIN
        for poller in response.pollers
    )


async def _ingest_direct(services: Services, tenant_ids: list[str]) -> int:
    """Here, without the worker."""
    for tenant_id in tenant_ids:
        started = time.monotonic()
        result = await ingest(
            services.engine, services.gateway, services.help_center(tenant_id), tenant_id
        )
        _print(tenant_id, result, started)
    return 0


def _print(tenant_id: str, result: IngestResult, started: float) -> None:
    print(
        f"{tenant_id}: version {result.version} active, {result.documents} documents, "
        f"{result.chunks} chunks ({result.contexts_reused} contexts reused, "
        f"{result.embeddings_cached} embeddings cached) in {time.monotonic() - started:.1f}s"
    )


async def _search(services: Services, tenant_id: str, query: str, top_k: int, rerank: bool) -> None:
    with tenant_scope(tenant_id):
        result = await services.retriever.search(
            tenant_id, query, top_k=top_k, rerank=rerank, log_gap=False
        )
    degraded = f", degraded: {', '.join(result.degraded)}" if result.degraded else ""
    print(f"KB version {result.kb_version}, {len(result.hits)} results{degraded}")
    if not result.hits:
        best = f" (best score {result.best_score:.2f})" if result.best_score is not None else ""
        print(f"Nothing relevant found{best}.")
    for rank, hit in enumerate(result.hits, start=1):
        print(f"\n{rank}. [{hit.score:.3f}] {hit.heading_path}\n   {hit.url}")
        print(textwrap.indent(textwrap.shorten(hit.text, 300), "   "))


async def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m solvestar_api.retrieval")
    commands = parser.add_subparsers(dest="command", required=True)
    ingest_cmd = commands.add_parser("ingest", help="build a new KB version and activate it")
    ingest_cmd.add_argument("--tenant", help="one tenant id (default: every tenant)")
    ingest_cmd.add_argument(
        "--direct", action="store_true", help="build here, without the worker and Temporal"
    )
    search_cmd = commands.add_parser("search", help="search a tenant's active KB")
    search_cmd.add_argument("--tenant", required=True)
    search_cmd.add_argument("query")
    search_cmd.add_argument("--top-k", type=int, default=5)
    search_cmd.add_argument("--no-rerank", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    async with build_services() as services:
        if args.command == "ingest":
            tenant_ids = [args.tenant] if args.tenant else sorted(services.tenants)
            if args.direct:
                return await _ingest_direct(services, tenant_ids)
            return await _ingest(services, tenant_ids)
        await _search(services, args.tenant, args.query, args.top_k, not args.no_rerank)
        return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
