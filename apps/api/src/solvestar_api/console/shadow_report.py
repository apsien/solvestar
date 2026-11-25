"""The shadow report (item 5.1 part B), for a store's supervisors: over the last days, the
shadowed conversations finished and how often the AI agreed with the staff member
(agent/agreement.py), per intent (the staff member's) against the 90% target; the would-be
actions the policy would have denied (the target is none); and each disagreement.
"""

from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from solvestar_api.agent.agreement import COMPARED, describe
from solvestar_db.models import ShadowAction, ShadowOutcome
from solvestar_db.scope import tenant_scope

TARGET = 0.9
LISTED = 50  # disagreements and denied actions listed, latest first


async def shadow_report(
    sessions: async_sessionmaker[AsyncSession], tenant_id: str, days: int, today: date
) -> dict[str, Any]:
    since = datetime.combine(today - timedelta(days=days - 1), time(), UTC)
    with tenant_scope(tenant_id):  # every query below is this store's
        async with sessions() as session:
            outcomes = list(
                await session.scalars(
                    select(ShadowOutcome)
                    .where(ShadowOutcome.tenant_id == tenant_id, ShadowOutcome.finished_at >= since)
                    .order_by(ShadowOutcome.finished_at.desc())
                )
            )
            denied = list(
                await session.scalars(
                    select(ShadowAction)
                    .where(
                        ShadowAction.tenant_id == tenant_id,
                        ShadowAction.policy_outcome == "deny",
                        ShadowAction.created_at >= since,
                    )
                    .order_by(ShadowAction.created_at.desc())
                )
            )
    intents = sorted({o.intent for o in outcomes})
    return {
        "days": days,
        "target": TARGET,
        "intents": [
            _rates(intent, [o for o in outcomes if o.intent == intent]) for intent in intents
        ],
        "total": _rates(None, outcomes),
        "denied": len(denied),
        "denied_actions": [
            {
                "conversation_id": str(a.conversation_id),
                "at": a.created_at,
                "action": describe(a.tool, a.order_id, a.args.get("amount")),
                "rules": a.rule_ids,
            }
            for a in denied[:LISTED]
        ],
        "disagreements": [_disagreement(o) for o in outcomes if not o.agrees][:LISTED],
    }


def _rates(intent: str | None, outcomes: list[ShadowOutcome]) -> dict[str, Any]:
    """Each thing compared: how many agreed, and the share (None without conversations)."""
    agreed = {
        "intent": sum(o.intent_agrees for o in outcomes),
        "action": sum(o.action_agrees for o in outcomes),
        "handover": sum(o.handover_agrees for o in outcomes),
        "all": sum(o.agrees for o in outcomes),
    }
    return {
        "intent": intent,
        "conversations": len(outcomes),
        "agreed": agreed,
        "rates": {k: agreed[k] / len(outcomes) if outcomes else None for k in COMPARED},
    }


def _disagreement(outcome: ShadowOutcome) -> dict[str, Any]:
    return {
        "conversation_id": str(outcome.conversation_id),
        "finished_at": outcome.finished_at,
        "finished_by": outcome.finished_by,
        "intent": outcome.intent,
        "ai_intent": outcome.ai_intent,
        "action": describe(outcome.action, outcome.order_id, outcome.amount),
        "ai_action": describe(outcome.ai_action, outcome.ai_order_id, outcome.ai_amount),
        "ai_handed_over": outcome.ai_handed_over,
        "agreed": {
            "intent": outcome.intent_agrees,
            "action": outcome.action_agrees,
            "handover": outcome.handover_agrees,
        },
    }
