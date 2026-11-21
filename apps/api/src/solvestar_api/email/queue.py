"""The email queue's metrics (DESIGN.md §16.2): per tenant, inbound emails not answered yet
(`to_answer`) and replies not sent yet (`to_send`), how many and how old the oldest is.
The api reads them from email_messages every 30 seconds; the gauges report the last read.
"""

import asyncio
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime

from opentelemetry.metrics import CallbackOptions, Observation
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from solvestar_db.models import Email
from solvestar_db.scope import system_scope
from solvestar_telemetry import METER

logger = logging.getLogger(__name__)
INTERVAL_S = 30.0


@dataclass(frozen=True)
class Waiting:
    tenant_id: str
    queue: str  # to_answer, to_send
    count: int
    oldest: datetime


class EmailQueue:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]):
        self._sessions = sessions
        self._waiting: list[Waiting] = []
        _queues.append(self)

    async def read(self) -> list[Waiting]:
        """Reads the queue, for the gauges."""
        to_answer = (
            select(Email.tenant_id, func.count(), func.min(Email.received_at))
            .where(Email.direction == "inbound", Email.answered_at.is_(None))
            .group_by(Email.tenant_id)
        )
        to_send = (
            select(Email.tenant_id, func.count(), func.min(Email.received_at))
            .where(Email.status == "pending")
            .group_by(Email.tenant_id)
        )
        waiting = []
        with system_scope():  # every tenant's queue
            async with self._sessions() as session:
                for queue, query in (("to_answer", to_answer), ("to_send", to_send)):
                    for tenant_id, count, oldest in await session.execute(query):
                        waiting.append(Waiting(tenant_id, queue, count, oldest))
        self._waiting = waiting
        return waiting

    async def run(self) -> None:
        """Reads the queue every INTERVAL_S, until cancelled."""
        while True:
            try:
                await self.read()
            except Exception:
                logger.warning("Reading the email queue failed", exc_info=True)
            await asyncio.sleep(INTERVAL_S)

    def stop(self) -> None:
        _queues.remove(self)


_queues: list[EmailQueue] = []


def _depth(options: CallbackOptions) -> Iterable[Observation]:
    for queue in _queues:
        for waiting in queue._waiting:
            yield Observation(waiting.count, {"tenant": waiting.tenant_id, "queue": waiting.queue})


def _oldest_age(options: CallbackOptions) -> Iterable[Observation]:
    now = datetime.now(UTC)
    for queue in _queues:
        for waiting in queue._waiting:
            age = (now - waiting.oldest).total_seconds()
            yield Observation(round(age), {"tenant": waiting.tenant_id, "queue": waiting.queue})


METER.create_observable_gauge("email.queue.depth", [_depth], description="Emails waiting")
METER.create_observable_gauge(
    "email.queue.oldest_age", [_oldest_age], unit="s", description="The oldest one's age"
)
