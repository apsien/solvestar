"""The console's business dashboard (Project Plan §6.3), for a store over its last days (UTC),
in total and per day, from SolveStar's database:

- conversations started, by channel and by intent ("unknown" before triage);
- the automated resolution rate (Project Plan §3.1): of the conversations started in the
  period that reached an outcome (resolved, or handed to a person), the share the AI
  resolved, never handed to a person and never reopened. A conversation still with the AI
  has no outcome yet and isn't counted;
- escalations (handovers to a person) by reason: customer_asked, abusive, and high_risk from
  triage; model, the model handed over; system, a rule (an action's policy), a limit, or a
  failure;
- resolutions, by the AI (quiet after its answer) or by the team (its ticket solved);
- the model cost (the gateway's metering, every call for the store) and the cost per
  resolution. Infrastructure and people's time aren't known to SolveStar.

CSAT isn't here: there's no satisfaction survey yet.
"""

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import String, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from solvestar_api.agent.lifecycle import TEAM_SOLVED
from solvestar_api.agent.triage import ABUSIVE, HIGH_RISK, PERSON_REQUESTED
from solvestar_db.models import AuditEvent, Conversation, Metering
from solvestar_db.scope import tenant_scope

REASONS = ("customer_asked", "abusive", "high_risk", "model", "system")
_TRIAGE_REASONS = {PERSON_REQUESTED: "customer_asked", ABUSIVE: "abusive", HIGH_RISK: "high_risk"}
_EVENTS = ("conversation.escalated", "conversation.resolved", "conversation.reopened")


@dataclass
class _Day:
    conversations: int = 0
    escalations: int = 0
    resolved_by_ai: int = 0
    resolved_by_team: int = 0
    model_cost: Decimal = Decimal(0)


def reason_kind(actor: str, reason: str | None) -> str:
    """An escalation's reason, as a category, from its audit record."""
    if reason in _TRIAGE_REASONS:
        return _TRIAGE_REASONS[reason]
    return "model" if actor == "ai" else "system"


async def dashboard(
    sessions: async_sessionmaker[AsyncSession], tenant_id: str, days: int, today: date
) -> dict[str, Any]:
    first = today - timedelta(days=days - 1)
    since = datetime.combine(first, time(), UTC)
    day = func.date(func.timezone("UTC", Metering.created_at))
    with tenant_scope(tenant_id):  # every query below is this store's
        async with sessions() as session:
            conversations = (
                await session.execute(
                    select(
                        cast(Conversation.id, String),
                        Conversation.channel,
                        Conversation.intent,
                        Conversation.started_at,
                    ).where(Conversation.started_at >= since, Conversation.shadow_of.is_(None))
                )
            ).all()
            events = (
                await session.execute(
                    select(
                        AuditEvent.subject,
                        AuditEvent.event,
                        AuditEvent.actor,
                        AuditEvent.details,
                        AuditEvent.created_at,
                    ).where(
                        AuditEvent.event.in_(_EVENTS),
                        AuditEvent.created_at >= since,
                        # Not what the AI would have done in shadow mode's hidden twins.
                        AuditEvent.subject.not_in(
                            select(cast(Conversation.id, String)).where(
                                Conversation.shadow_of.is_not(None)
                            )
                        ),
                    )
                )
            ).all()
            costs = (
                await session.execute(
                    select(day, func.sum(Metering.cost_usd))
                    .where(Metering.created_at >= since)
                    .group_by(day)
                )
            ).all()

    daily = {first + timedelta(days=i): _Day() for i in range(days)}
    by_channel: Counter[str] = Counter()
    by_intent: Counter[str] = Counter()
    nowhere = _Day()  # for a time past `today` (another clock's), counted only in totals
    for _, channel, intent, started_at in conversations:
        daily.get(_utc_day(started_at), nowhere).conversations += 1
        by_channel[channel] += 1
        by_intent[intent or "unknown"] += 1

    reasons: Counter[str] = Counter()
    seen: defaultdict[str, set[str]] = defaultdict(set)  # conversation -> its kinds of event
    for subject, event, actor, details, created_at in events:
        seen[subject or ""].add(event)
        at = daily.get(_utc_day(created_at), nowhere)
        if event == "conversation.escalated":
            at.escalations += 1
            reasons[reason_kind(actor, (details or {}).get("reason"))] += 1
        elif event == "conversation.resolved":
            if (details or {}).get("reason") == TEAM_SOLVED:
                at.resolved_by_team += 1
            else:
                at.resolved_by_ai += 1
    for when, cost in costs:
        if when in daily:
            daily[when].model_cost += Decimal(cost)

    automated = decided = 0
    for conversation_id, *_ in conversations:
        kinds = seen.get(conversation_id, set())
        if kinds & {"conversation.escalated", "conversation.resolved"}:
            decided += 1
            if kinds == {"conversation.resolved"}:  # never handed over, never reopened
                automated += 1
    days_and_after = [*daily.values(), nowhere]
    resolved = sum(d.resolved_by_ai + d.resolved_by_team for d in days_and_after)
    cost = sum((d.model_cost for d in daily.values()), Decimal(0))
    return {
        "from": first,
        "to": today,
        "totals": {
            "conversations": len(conversations),
            "by_channel": dict(by_channel.most_common()),
            "by_intent": dict(by_intent.most_common()),
            "outcomes": decided,
            "automated": automated,
            "automated_resolution_rate": automated / decided if decided else None,
            "escalations": sum(reasons.values()),
            "escalations_by_reason": {reason: reasons[reason] for reason in REASONS},
            "resolved_by_ai": sum(d.resolved_by_ai for d in days_and_after),
            "resolved_by_team": sum(d.resolved_by_team for d in days_and_after),
            "model_cost_usd": _usd(cost),
            "cost_per_resolution_usd": _usd(cost / resolved) if resolved else None,
        },
        "daily": [
            {
                "date": when,
                "conversations": d.conversations,
                "escalations": d.escalations,
                "resolved_by_ai": d.resolved_by_ai,
                "resolved_by_team": d.resolved_by_team,
                "model_cost_usd": _usd(d.model_cost),
            }
            for when, d in daily.items()
        ],
    }


def _utc_day(at: datetime) -> date:
    return at.astimezone(UTC).date()


def _usd(amount: Decimal) -> str:
    return str(amount.quantize(Decimal("0.0001")))
