"""The worker's activities work in their record's tenant scope (DESIGN.md §13): an approval's
or a conversation's activity looks up its tenant, and an ingestion's comes from its input.
The steps are fakes that record the scope they ran in."""

import uuid
from typing import Any

import pytest

from solvestar_db.models import Approval, Conversation
from solvestar_db.scope import current_scope
from solvestar_worker.activities import (
    ApprovalActivities,
    IngestionActivities,
    LifecycleActivities,
)

pytestmark = pytest.mark.anyio

OUTDOOR_CONVERSATION, HOME_APPROVAL = uuid.uuid4(), uuid.uuid4()


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class Store:
    async def tenant_of(self, model: Any, record_id: uuid.UUID) -> str:
        records = {
            (Conversation, OUTDOOR_CONVERSATION): "eastwind-outdoor",
            (Approval, HOME_APPROVAL): "eastwind-home",
        }
        return records[(model, record_id)]


class Steps:
    """Every step records the scope it ran in."""

    def __init__(self) -> None:
        self.scopes: list[object] = []

    def __getattr__(self, name: str) -> Any:
        async def step(*args: Any) -> None:
            self.scopes.append(current_scope())

        return step


async def test_each_activity_works_in_its_records_tenant() -> None:
    lifecycle, approvals, ingestion = Steps(), Steps(), Steps()

    await LifecycleActivities(lifecycle, Store()).close(str(OUTDOOR_CONVERSATION))
    await ApprovalActivities(approvals, Store()).finish(str(HOME_APPROVAL), "done", None)
    await IngestionActivities(ingestion).fail("eastwind-home", str(uuid.uuid4()), "failed")

    assert lifecycle.scopes == ["eastwind-outdoor"]
    assert approvals.scopes == ["eastwind-home"]
    assert ingestion.scopes == ["eastwind-home"]


async def test_an_unknown_record_runs_nothing() -> None:
    steps = Steps()

    with pytest.raises(KeyError):
        await LifecycleActivities(steps, Store()).state(str(uuid.uuid4()))

    assert steps.scopes == []
