"""KbIngestionWorkflow in Temporal's time-skipping test environment, with activities that
record their calls. The steps themselves are tested against the database in
apps/api/tests/test_ingest.py."""

import asyncio
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

import pytest
from temporalio import activity
from temporalio.client import Client, WorkflowFailureError
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from solvestar_api.retrieval.__main__ import _worker_running
from solvestar_api.retrieval.ingest import DocumentBuilt, IngestionInput, IngestResult, NewVersion
from solvestar_worker.workflows import KbIngestionWorkflow

# "thread": a hang inside the Temporal SDK's native code is stopped too, with every
# thread's stack printed.
pytestmark = [pytest.mark.anyio, pytest.mark.timeout(60, method="thread")]

QUEUE = "test-ingestion"
ARTICLES = ["return-policy", "shipping", "warranty"]


@pytest.fixture(scope="module")
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="module")
async def env() -> AsyncIterator[WorkflowEnvironment]:
    async with await WorkflowEnvironment.start_time_skipping() as env:
        yield env


@dataclass
class Build:
    """A build as the activities see it."""

    articles: list[str] = field(default_factory=lambda: list(ARTICLES))
    failures: dict[str, int] = field(default_factory=dict)  # article: failed attempts first
    no_articles: bool = False
    calls: list[str] = field(default_factory=list)
    failed_with: list[str] = field(default_factory=list)

    def activities(self) -> list[Callable[..., Any]]:
        @activity.defn(name="start")
        async def start(tenant_id: str) -> NewVersion:
            self.calls.append("start")
            if self.no_articles:
                raise ApplicationError(
                    "The help center returned no articles", type="IngestError", non_retryable=True
                )
            return NewVersion(str(uuid.uuid4()), 7, [{"id": a} for a in self.articles])

        @activity.defn(name="build_document")
        async def build_document(
            tenant_id: str, version_id: str, article: dict[str, Any]
        ) -> DocumentBuilt:
            self.calls.append(f"build:{article['id']}")
            if self.failures.get(article["id"], 0):
                self.failures[article["id"]] -= 1
                raise RuntimeError("the gateway didn't answer")
            return DocumentBuilt(chunks=2, contexts_reused=1, embeddings_cached=0, model="m")

        @activity.defn(name="activate")
        async def activate(
            tenant_id: str, version_id: str, built: list[DocumentBuilt]
        ) -> IngestResult:
            self.calls.append("activate")
            chunks = sum(document.chunks for document in built)
            return IngestResult(7, len(built), chunks, len(built), 0)

        @activity.defn(name="fail")
        async def fail(tenant_id: str, version_id: str, error: str) -> None:
            self.calls.append("fail")
            self.failed_with.append(error)

        return [start, build_document, activate, fail]


async def _run(client: Client, build: Build) -> IngestResult:
    async with Worker(
        client,
        task_queue=QUEUE,
        workflows=[KbIngestionWorkflow],
        activities=build.activities(),
    ):
        return await client.execute_workflow(
            KbIngestionWorkflow.run,
            IngestionInput("eastwind-outdoor"),
            id=f"kb-ingestion-{uuid.uuid4()}",
            task_queue=QUEUE,
        )


async def test_a_document_that_fails_once_is_retried_on_its_own(env: WorkflowEnvironment) -> None:
    build = Build(failures={"shipping": 1})

    result = await _run(env.client, build)

    assert result == IngestResult(7, 3, 6, 3, 0)
    builds = Counter(call for call in build.calls if call.startswith("build:"))
    assert builds == {"build:return-policy": 1, "build:shipping": 2, "build:warranty": 1}
    assert build.calls[0] == "start" and build.calls[-1] == "activate"
    assert "fail" not in build.calls


async def test_a_document_that_keeps_failing_fails_the_version(env: WorkflowEnvironment) -> None:
    build = Build(failures={"warranty": 99})

    with pytest.raises(WorkflowFailureError) as failure:
        await _run(env.client, build)

    assert build.calls.count("build:warranty") == 3  # every attempt
    assert "activate" not in build.calls and build.calls[-1] == "fail"
    assert build.failed_with == ["1 of 3 documents failed: warranty: the gateway didn't answer"]
    assert isinstance(failure.value.cause, ApplicationError)
    assert failure.value.cause.message == f"Version 7 failed: {build.failed_with[0]}"


async def test_no_articles_is_not_retried(env: WorkflowEnvironment) -> None:
    build = Build(no_articles=True)

    with pytest.raises(WorkflowFailureError):
        await _run(env.client, build)

    assert build.calls == ["start"]


async def test_many_failed_documents_are_counted(env: WorkflowEnvironment) -> None:
    articles = [*ARTICLES, "returns", "sizing"]
    build = Build(articles=articles, failures=dict.fromkeys(articles, 99))

    with pytest.raises(WorkflowFailureError):
        await _run(env.client, build)

    (error,) = build.failed_with
    assert error.startswith("5 of 5 documents failed: return-policy: ")
    assert error.endswith("; and 2 more") and "sizing" not in error


async def test_make_kb_ingest_sees_whether_a_worker_is_running() -> None:
    # Temporal's dev server, which reports a task queue's workers as the real one does.
    async with await WorkflowEnvironment.start_local() as local:
        assert not await _worker_running(local.client, QUEUE)
        async with Worker(
            local.client, task_queue=QUEUE, workflows=[KbIngestionWorkflow], activities=[]
        ):
            await asyncio.sleep(1)  # its first poll
            assert await _worker_running(local.client, QUEUE)
