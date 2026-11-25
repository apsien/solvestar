"""Rollout stages (DESIGN.md §10, item 5.1): for each store, a stage per intent, set by its
admins in the console.

- `off`: the AI doesn't answer; the conversation goes to the support team.
- `shadow`: the support team answers, and the AI works the conversation in the background
  without delivering anything (agent.py, `shadow_turn`), for the shadow report.
- `production`: the AI answers.

The stage that applies is the intent's, else the store's default (intent `*`), else
`production`. Read for each turn, so a change applies to the next message; every change is
audited.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, get_args

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from solvestar_db.models import AuditEvent, RolloutStage

Stage = Literal["off", "shadow", "production"]
STAGES: tuple[str, ...] = get_args(Stage)
DEFAULT = "*"  # the store's default, for intents without a stage of their own
PRODUCTION: Stage = "production"


@dataclass(frozen=True)
class StageSetting:
    intent: str
    stage: str
    updated_by: str
    updated_at: datetime


class Stages:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]):
        self._sessions = sessions

    async def stage(self, tenant_id: str, intent: str | None) -> str:
        """The stage for a conversation with this intent (None: not known yet)."""
        settings = {s.intent: s.stage for s in await self.settings(tenant_id)}
        if intent is not None and intent in settings:
            return settings[intent]
        return settings.get(DEFAULT, PRODUCTION)

    async def default(self, tenant_id: str) -> str:
        """The store's default stage."""
        return await self.stage(tenant_id, None)

    async def ai_answers(self, tenant_id: str) -> bool:
        """Whether the AI answers any of the store's conversations: its default or an
        intent's stage is production."""
        settings = {s.intent: s.stage for s in await self.settings(tenant_id)}
        return settings.get(DEFAULT, PRODUCTION) == PRODUCTION or PRODUCTION in settings.values()

    async def settings(self, tenant_id: str) -> list[StageSetting]:
        """The store's stages as set: its default (if set) and each intent's."""
        query = select(RolloutStage).where(RolloutStage.tenant_id == tenant_id)
        async with self._sessions() as session:
            return [
                StageSetting(row.intent, row.stage, row.updated_by, row.updated_at)
                for row in await session.scalars(query)
            ]

    async def set(self, tenant_id: str, intent: str, stage: str | None, by: str) -> None:
        """Sets the stage for an intent, or the default (`*`); None removes an intent's own
        stage, so the default applies to it again. Raises ValueError for an unknown stage."""
        if stage is not None and stage not in STAGES:
            raise ValueError(f"Unknown stage {stage!r}: expected one of {', '.join(STAGES)}")
        async with self._sessions.begin() as session:
            previous = await session.scalar(
                select(RolloutStage.stage).where(
                    RolloutStage.tenant_id == tenant_id, RolloutStage.intent == intent
                )
            )
            if stage is None:
                await session.execute(
                    delete(RolloutStage).where(
                        RolloutStage.tenant_id == tenant_id, RolloutStage.intent == intent
                    )
                )
            else:
                values = {"stage": stage, "updated_by": by}
                await session.execute(
                    insert(RolloutStage)
                    .values(tenant_id=tenant_id, intent=intent, **values)
                    .on_conflict_do_update(
                        index_elements=["tenant_id", "intent"],
                        set_={**values, "updated_at": func.now()},
                    )
                )
            session.add(
                AuditEvent(
                    tenant_id=tenant_id,
                    actor=by,
                    event="rollout.stage_changed",
                    subject="rollout",
                    details={"intent": intent, "from": previous, "to": stage},
                )
            )
