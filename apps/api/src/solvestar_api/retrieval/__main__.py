"""Knowledge-base commands. Need the gateway (`make run-gateway`) and, for ingestion, the
Eastwind mock (`make run-eastwind`) running.

uv run python -m solvestar_api.retrieval ingest [--tenant ID]
uv run python -m solvestar_api.retrieval search --tenant ID "question" [--top-k N] [--no-rerank]
"""

import argparse
import asyncio
import logging
import textwrap
import time

from solvestar_api.retrieval.ingest import ingest
from solvestar_api.retrieval.services import KBServices, kb_services


async def _ingest(services: KBServices, tenant_ids: list[str]) -> None:
    for tenant_id in tenant_ids:
        started = time.monotonic()
        result = await ingest(
            services.engine, services.gateway, services.help_center(tenant_id), tenant_id
        )
        print(
            f"{tenant_id}: version {result.version} active, {result.documents} documents, "
            f"{result.chunks} chunks ({result.contexts_reused} contexts reused, "
            f"{result.embeddings_cached} embeddings cached) in {time.monotonic() - started:.1f}s"
        )


async def _search(
    services: KBServices, tenant_id: str, query: str, top_k: int, rerank: bool
) -> None:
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


async def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m solvestar_api.retrieval")
    commands = parser.add_subparsers(dest="command", required=True)
    ingest_cmd = commands.add_parser("ingest", help="build a new KB version and activate it")
    ingest_cmd.add_argument("--tenant", help="one tenant id (default: every tenant)")
    search_cmd = commands.add_parser("search", help="search a tenant's active KB")
    search_cmd.add_argument("--tenant", required=True)
    search_cmd.add_argument("query")
    search_cmd.add_argument("--top-k", type=int, default=5)
    search_cmd.add_argument("--no-rerank", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    async with kb_services() as services:
        if args.command == "ingest":
            tenant_ids = [args.tenant] if args.tenant else sorted(services.tenants)
            await _ingest(services, tenant_ids)
        else:
            await _search(services, args.tenant, args.query, args.top_k, not args.no_rerank)


if __name__ == "__main__":
    asyncio.run(main())
