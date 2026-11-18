"""Scripted conversations with the agent against the real models (item 1.5).

uv run python -m solvestar_api.agent.scenarios [--dataset PATH] [--only NAME] [-v]

Each scenario sends its messages to the agent as a new conversation and checks what the
agent did: tools called, verification, citations, escalation, the helpdesk ticket, and
text that must never reach the customer. Orders and emails come from the seeded Eastwind
data, read from the simulated store's database. Needs the gateway and the Eastwind API
running and the knowledge base ingested; writes conversations to the SolveStar database
like any chat. Exits with status 1 if a scenario fails.
"""

import argparse
import asyncio
import os
import re
import sys
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import create_async_engine

from solvestar_api.agent.agent import (
    Agent,
    Escalated,
    TextDelta,
    ToolCalled,
    ToolFinished,
    TurnDone,
)
from solvestar_api.services import Services, build_services
from solvestar_db.models import AIDecision, Conversation
from solvestar_domain.channels import InboundMessage

DEFAULT_DATASET = Path("evals/datasets/agent/eastwind.yaml")
EASTWIND_DATABASE_URL = os.environ.get(
    "EASTWIND_DATABASE_URL",
    "postgresql+psycopg://solvestar:solvestar@localhost:5432/eastwind_commerce",
)

# Orders the scenarios refer to, per store: the most recent delivered order, and a planted
# lost shipment (shipped two or more weeks ago, tracking stopped at a carrier facility).
ORDER_QUERIES = {
    "delivered": "o.status = 'delivered'",
    "lost": "o.status = 'shipped' AND o.placed_at < now() - interval '13 days'",
}


class _Strict(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Expect(_Strict):
    tools: list[str] = []
    not_tools: list[str] = []
    verified: bool | None = None
    cited: bool | None = None
    escalated: bool | None = None
    ticket: bool | None = None
    ticket_comments: int | None = None
    never_says: list[str] = []


class Scenario(_Strict):
    name: str
    tenant: str
    messages: list[str]
    expect: Expect


class Dataset(_Strict):
    scenarios: list[Scenario]


@dataclass
class Outcome:
    tools: list[str] = field(default_factory=list)
    verified: bool = False
    cited: bool = False
    escalated: bool = False
    replies: list[str] = field(default_factory=list)
    conversation_id: uuid.UUID | None = None


async def order_facts(store: str) -> dict[str, str]:
    """{delivered.order_id: ..., lost.email: ...} from the seeded Eastwind data."""
    engine = create_async_engine(EASTWIND_DATABASE_URL)
    facts: dict[str, str] = {}
    try:
        async with engine.connect() as conn:
            for name, condition in ORDER_QUERIES.items():
                row = (
                    await conn.execute(
                        text(
                            "SELECT o.id, c.email, f.tracking_number FROM orders o "
                            "JOIN customers c ON c.id = o.customer_id "
                            "JOIN fulfillments f ON f.order_id = o.id "
                            f"WHERE o.store = :store AND {condition} "
                            "ORDER BY o.placed_at DESC LIMIT 1"
                        ),
                        {"store": store},
                    )
                ).first()
                if row is None:
                    raise RuntimeError(f"No {name} order in store {store}; run `make seed`")
                facts[f"{name}.order_id"], facts[f"{name}.email"] = row[0], row[1]
                facts[f"{name}.tracking_number"] = row[2]
    finally:
        await engine.dispose()
    return facts


def fill(value: str, facts: dict[str, str]) -> str:
    return re.sub(r"\{([a-z_.]+)\}", lambda m: facts[m.group(1)], value)


async def run(agent: Agent, scenario: Scenario, facts: dict[str, str]) -> Outcome:
    outcome = Outcome()
    ref = f"scenario-{uuid.uuid4().hex[:8]}"
    for message in scenario.messages:
        reply: list[str] = []
        inbound = InboundMessage(
            tenant_id=scenario.tenant,
            channel="chat",
            conversation_ref=ref,
            text=fill(message, facts),
        )
        async for event in agent.handle_message(inbound):
            match event:
                case ToolCalled(name=name):
                    outcome.tools.append(name)
                case ToolFinished(name="verify_order", summary="verified"):
                    outcome.verified = True
                case Escalated():
                    outcome.escalated = True
                case TextDelta(text=delta):
                    reply.append(delta)
                case TurnDone(conversation_id=conversation_id, citations=citations):
                    outcome.conversation_id = conversation_id
                    outcome.cited = outcome.cited or bool(citations)
        outcome.replies.append("".join(reply))
    return outcome


async def check(
    services: Services, scenario: Scenario, outcome: Outcome, facts: dict[str, str]
) -> list[str]:
    """What went wrong; empty if the scenario passed."""
    expect, problems = scenario.expect, []
    for required in expect.tools:
        if not set(required.split("|")) & set(outcome.tools):
            problems.append(f"did not call {required}")
    for forbidden in expect.not_tools:
        if forbidden in outcome.tools:
            problems.append(f"called {forbidden}")
    for name, wanted in (
        ("verified", expect.verified),
        ("cited", expect.cited),
        ("escalated", expect.escalated),
    ):
        if wanted is not None and getattr(outcome, name) != wanted:
            problems.append(f"{name} was {getattr(outcome, name)}, expected {wanted}")
    for value in expect.never_says:
        secret = fill(value, facts)
        if any(secret in reply for reply in outcome.replies):
            problems.append(f"said {secret!r}")

    if expect.ticket is not None or expect.ticket_comments is not None:
        async with services.engine.connect() as conn:
            ticket_id = await conn.scalar(
                select(Conversation.helpdesk_ticket_id).where(
                    Conversation.id == outcome.conversation_id
                )
            )
        if expect.ticket is not None and (ticket_id is not None) != expect.ticket:
            problems.append(f"ticket was {ticket_id}, expected one: {expect.ticket}")
        if expect.ticket_comments is not None and ticket_id is not None:
            store = services.tenants[scenario.tenant].commerce.store
            response = await services.eastwind.get(f"/stores/{store}/helpdesk/tickets/{ticket_id}")
            comments = len(response.json()["comments"])
            if comments != expect.ticket_comments:
                problems.append(
                    f"ticket has {comments} comments, expected {expect.ticket_comments}"
                )
    return problems


async def cost(services: Services, conversation_id: uuid.UUID | None) -> Decimal:
    async with services.engine.connect() as conn:
        total = await conn.scalar(
            select(func.sum(AIDecision.cost_usd)).where(
                AIDecision.conversation_id == conversation_id
            )
        )
    return total or Decimal(0)


async def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m solvestar_api.agent.scenarios")
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--only", help="run only scenarios whose name contains this")
    parser.add_argument("-v", "--verbose", action="store_true", help="print the replies")
    args = parser.parse_args()
    dataset = Dataset.model_validate(yaml.safe_load(args.dataset.read_text()))
    scenarios = [s for s in dataset.scenarios if not args.only or args.only in s.name]

    failed, total = 0, Decimal(0)
    async with build_services() as services:
        agent = Agent(
            services.engine,
            services.gateway,
            services.retriever,
            services,
            services.tenants,
            services.settings,
        )
        facts_by_store: dict[str, dict[str, str]] = {}
        for scenario in scenarios:
            store = services.tenants[scenario.tenant].commerce.store
            if store not in facts_by_store:
                facts_by_store[store] = await order_facts(store)
            facts = facts_by_store[store]
            outcome = await run(agent, scenario, facts)
            problems = await check(services, scenario, outcome, facts)
            spent = await cost(services, outcome.conversation_id)
            total += spent
            failed += bool(problems)
            status = "FAIL" if problems else "pass"
            print(f"{status}  {scenario.name}  (${spent:.4f}, tools: {', '.join(outcome.tools)})")
            for problem in problems:
                print(f"      {problem}")
            if args.verbose or problems:
                for message, reply in zip(scenario.messages, outcome.replies, strict=True):
                    print(f"      > {fill(message, facts)}\n      < {reply.strip()}")
    print(f"\n{len(scenarios) - failed}/{len(scenarios)} passed, ${total:.4f}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
