"""Ingestion into versioned knowledge bases: activation, reuse on re-ingest, failures, and
retention; and each step retried on its own, as the worker's KbIngestionWorkflow does (the
workflow is tested in apps/worker). Uses the fake gateway and the repository's help-center
articles."""

from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from kb_fakes import FakeGateway, StaticHelpCenter, load_articles
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from solvestar_api.gateway import GatewayCallError
from solvestar_api.retrieval.ingest import IngestError, IngestSteps, ingest
from solvestar_db.models import KBChunk, KBDocument, KBVersion
from solvestar_db.scope import tenant_scope
from solvestar_domain.errors import UpstreamError
from solvestar_domain.models import Article

pytestmark = pytest.mark.anyio

ALEMBIC_INI = Path(__file__).parents[1] / "alembic.ini"
TENANT = "eastwind-outdoor"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def scope() -> Iterator[None]:
    """Each test works in the store's tenant scope, as a request or command for it does."""
    with tenant_scope(TENANT):
        yield


@pytest.fixture
async def engine(make_database: Callable[[str], str]) -> AsyncIterator[AsyncEngine]:
    url = make_database("solvestar_ingest_test")
    config = Config(ALEMBIC_INI)
    config.attributes["database_url"] = url
    command.upgrade(config, "head")
    sync_engine = create_engine(url)
    with sync_engine.begin() as conn:
        conn.execute(
            text(f"INSERT INTO tenants (id, name, config_version) VALUES ('{TENANT}', 'EO', 1)")
        )
    sync_engine.dispose()
    engine = create_async_engine(url)
    yield engine
    await engine.dispose()


async def _versions(engine: AsyncEngine) -> list[tuple[int, str]]:
    async with engine.connect() as conn:
        rows = await conn.execute(
            select(KBVersion.version, KBVersion.status).order_by(KBVersion.version)
        )
        return [(version, status) for version, status in rows]


async def test_ingest_activates_a_version(engine: AsyncEngine) -> None:
    gateway = FakeGateway()

    result = await ingest(
        engine, gateway.client(), StaticHelpCenter(load_articles("outdoor")), TENANT
    )

    assert (result.version, result.documents) == (1, 14)
    assert result.contexts_reused == 0
    assert len(gateway.calls_to("/v1/generate")) == result.chunks
    assert await _versions(engine) == [(1, "active")]
    async with engine.connect() as conn:
        version = (await conn.execute(select(KBVersion))).one()
        chunks = (await conn.execute(select(KBChunk.context, KBChunk.tsv))).all()
    assert (version.embedding_model, version.chunk_count) == ("fake-embed", result.chunks)
    assert len(chunks) == result.chunks
    assert all(context.startswith("This section") and tsv for context, tsv in chunks)


async def test_reingest_reuses_contexts(engine: AsyncEngine) -> None:
    help_center = StaticHelpCenter(load_articles("outdoor"))
    await ingest(engine, FakeGateway().client(), help_center, TENANT)
    gateway = FakeGateway()

    result = await ingest(engine, gateway.client(), help_center, TENANT)

    assert result.version == 2
    assert result.contexts_reused == result.chunks
    assert gateway.calls_to("/v1/generate") == []
    assert await _versions(engine) == [(1, "retired"), (2, "active")]


async def test_changed_article_gets_new_contexts(engine: AsyncEngine) -> None:
    articles = load_articles("outdoor")
    await ingest(engine, FakeGateway().client(), StaticHelpCenter(articles), TENANT)
    edited = [
        a.model_copy(update={"body": a.body.replace("30 days", "45 days")})
        if a.id == "return-policy"
        else a
        for a in articles
    ]
    gateway = FakeGateway()

    result = await ingest(engine, gateway.client(), StaticHelpCenter(edited), TENANT)

    regenerated = gateway.calls_to("/v1/generate")
    assert 0 < len(regenerated) < result.chunks
    assert all("45 days" in call["request"]["messages"][0]["content"] for call in regenerated)


async def test_failed_build_keeps_the_active_version(engine: AsyncEngine) -> None:
    help_center = StaticHelpCenter(load_articles("outdoor"))
    await ingest(engine, FakeGateway().client(), help_center, TENANT)

    with pytest.raises(GatewayCallError):
        await ingest(engine, FakeGateway(failing={"/v1/embed"}).client(), help_center, TENANT)

    assert await _versions(engine) == [(1, "active"), (2, "failed")]
    async with engine.connect() as conn:
        error = await conn.scalar(select(KBVersion.error).where(KBVersion.version == 2))
        orphans = await conn.scalar(
            select(func.count()).select_from(KBChunk).join(KBVersion).where(KBVersion.version == 2)
        )
    assert "All targets failed" in (error or "")
    assert orphans == 0


async def test_no_articles_is_an_error(engine: AsyncEngine) -> None:
    with pytest.raises(IngestError, match="no articles"):
        await ingest(engine, FakeGateway().client(), StaticHelpCenter([]), TENANT)

    assert await _versions(engine) == [(1, "failed")]


async def test_old_versions_are_removed(engine: AsyncEngine) -> None:
    help_center = StaticHelpCenter(load_articles("outdoor"))
    with pytest.raises(IngestError):
        await ingest(engine, FakeGateway().client(), StaticHelpCenter([]), TENANT)
    for _ in range(4):
        await ingest(engine, FakeGateway().client(), help_center, TENANT)

    # The failed build (1) and the oldest retired version (2) are gone.
    assert await _versions(engine) == [(3, "retired"), (4, "retired"), (5, "active")]


class DownHelpCenter:
    async def list_articles(self) -> list[Article]:
        raise UpstreamError("the help center didn't answer")


async def _counts(engine: AsyncEngine, version: int) -> tuple[int, int]:
    """The version's documents and chunks."""
    async with engine.connect() as conn:
        documents = await conn.scalar(
            select(func.count())
            .select_from(KBDocument)
            .join(KBVersion)
            .where(KBVersion.version == version)
        )
        chunks = await conn.scalar(
            select(func.count())
            .select_from(KBChunk)
            .join(KBVersion)
            .where(KBVersion.version == version)
        )
    return documents or 0, chunks or 0


async def test_a_listing_that_fails_creates_no_version(engine: AsyncEngine) -> None:
    steps = IngestSteps(engine, FakeGateway().client(), lambda _: DownHelpCenter())

    with pytest.raises(UpstreamError):
        await steps.start(TENANT)

    assert await _versions(engine) == []


async def test_each_step_can_be_retried(engine: AsyncEngine) -> None:
    articles = load_articles("outdoor")
    steps = IngestSteps(engine, FakeGateway().client(), lambda _: StaticHelpCenter(articles))
    new = await steps.start(TENANT)
    built = [await steps.build_document(TENANT, new.version_id, a) for a in new.articles]
    counts = await _counts(engine, new.version)

    # A document built again (a retry after its transaction committed) replaces its rows.
    again = await steps.build_document(TENANT, new.version_id, new.articles[0])
    assert again == built[0]
    assert await _counts(engine, new.version) == counts

    result = await steps.activate(TENANT, new.version_id, built)
    assert await steps.activate(TENANT, new.version_id, built) == result  # after the switch
    assert (result.documents, result.chunks) == (len(articles), counts[1])
    assert await _versions(engine) == [(1, "active")]


async def test_a_version_missing_a_document_is_not_activated(engine: AsyncEngine) -> None:
    steps = IngestSteps(
        engine, FakeGateway().client(), lambda _: StaticHelpCenter(load_articles("outdoor"))
    )
    new = await steps.start(TENANT)
    built = [await steps.build_document(TENANT, new.version_id, a) for a in new.articles[1:]]

    with pytest.raises(IngestError, match="13 documents, expected 14"):
        await steps.activate(TENANT, new.version_id, [*built, built[0]])
    await steps.fail(TENANT, new.version_id, "a document was missing")

    assert await _versions(engine) == [(1, "failed")]
    assert await _counts(engine, 1) == (0, 0)  # its rows are removed
