"""Decide approvals from the terminal (the console's Approvals page does the same, 2.6).

uv run python -m solvestar_worker.approvals list
uv run python -m solvestar_worker.approvals approve ID --by NAME [--note TEXT]
uv run python -m solvestar_worker.approvals reject ID --by NAME --note TEXT

A decision is a signal to the approval's workflow, which records it and acts on it.
"""

import argparse
import asyncio
import json
import sys
import uuid

from temporalio.client import Client
from temporalio.service import RPCError

from solvestar_api.agent.approvals import DECIDE_SIGNAL, Decision
from solvestar_api.agent.store import AgentStore
from solvestar_api.services import build_services
from solvestar_db.models import Approval
from solvestar_db.scope import sessions, tenant_scope


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m solvestar_worker.approvals")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="pending approvals")
    for name in ("approve", "reject"):
        command = commands.add_parser(name)
        command.add_argument("id", type=uuid.UUID, help="the approval's id, from list")
        command.add_argument("--by", required=True, help="who decides")
        command.add_argument("--note", required=name == "reject", help="for the customer")
    return parser.parse_args()


async def main() -> int:
    args = parse_args()
    async with build_services() as services:
        store = AgentStore(sessions(services.engine))
        if args.command == "list":
            pending = await store.pending_approvals()
            for approval, action in pending:
                print(
                    f"{approval.id}  {approval.tenant_id}  {action.tool}  "
                    f"{json.dumps(action.args)}  rules {', '.join(action.rule_ids)}  "
                    f"due {approval.due_at:%Y-%m-%d %H:%M %Z}"
                )
            print(f"{len(pending)} pending")
            return 0
        try:
            tenant_id = await store.tenant_of(Approval, args.id)
        except LookupError:
            print(f"No approval {args.id}; `make approvals` lists them.", file=sys.stderr)
            return 1
        with tenant_scope(tenant_id):
            approval, _, _ = await store.approval(args.id)
        if approval.status != "pending":
            print(f"Approval {args.id} is already {approval.status}.", file=sys.stderr)
            return 1
        settings = services.settings
        client = await Client.connect(
            settings.temporal_address, namespace=settings.temporal_namespace
        )
        decision = Decision(approved=args.command == "approve", by=args.by, note=args.note)
        try:
            await client.get_workflow_handle(approval.workflow_id).signal(DECIDE_SIGNAL, decision)
        except RPCError as exc:
            print(f"Couldn't reach the approval's workflow: {exc}", file=sys.stderr)
            return 1
        print(f"Sent: {args.command} {args.id}. The worker records it and tells the customer.")
        return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
