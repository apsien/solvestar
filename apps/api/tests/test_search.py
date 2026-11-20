"""Knowledge-base search over both Eastwind tenants: hybrid retrieval, tenant isolation,
degraded modes, and content gaps. Uses the fake gateway's word-overlap embeddings."""

import asyncio
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from kb_fakes import FakeGateway, StaticHelpCenter, load_articles
from sqlalchemy import create_engine, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from solvestar_api.retrieval.ingest import ingest
from solvestar_api.retrieval.search import Retriever, SearchResult
from solvestar_db.models import ContentGap
from solvestar_db.scope import tenant_scope

pytestmark = pytest.mark.anyio

ALEMBIC_INI = Path(__file__).parents[1] / "alembic.ini"
TENANTS = {"eastwind-outdoor": "outdoor", "eastwind-home": "home"}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="module")
def database_url(make_database: Callable[[str], str]) -> str:
    """Both tenants ingested once, plus a tenant with no knowledge base."""
    url = make_database("solvestar_search_test")
    config = Config(ALEMBIC_INI)
    config.attributes["database_url"] = url
    command.upgrade(config, "head")
    sync_engine = create_engine(url)
    with sync_engine.begin() as conn:
        for tenant_id in [*TENANTS, "no-kb"]:
            conn.execute(
                text("INSERT INTO tenants (id, name, config_version) VALUES (:id, :id, 1)"),
                {"id": tenant_id},
            )
    sync_engine.dispose()

    async def ingest_all() -> None:
        engine = create_async_engine(url)
        for tenant_id, store in TENANTS.items():
            help_center = StaticHelpCenter(load_articles(store))
            await ingest(engine, FakeGateway().client(), help_center, tenant_id)
        await engine.dispose()

    asyncio.run(ingest_all())
    return url


@pytest.fixture
async def engine(database_url: str) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(database_url)
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM content_gaps"))
    yield engine
    await engine.dispose()


class _Scoped:
    """Each search in its tenant's scope, as the agent's turn for that store runs it."""

    def __init__(self, retriever: Retriever):
        self._retriever = retriever

    async def search(self, tenant_id: str, query: str, **options: Any) -> SearchResult:
        with tenant_scope(tenant_id):
            return await self._retriever.search(tenant_id, query, **options)


def _retriever(engine: AsyncEngine, gateway: FakeGateway | None = None) -> _Scoped:
    return _Scoped(Retriever(engine, (gateway or FakeGateway()).client(), min_relevance=0.3))


async def _gaps(engine: AsyncEngine) -> list[str]:
    async with engine.connect() as conn:
        return list(await conn.scalars(select(ContentGap.query)))


async def test_finds_the_relevant_article(engine: AsyncEngine) -> None:
    result = await _retriever(engine).search("eastwind-outdoor", "Can I return a used tent?")

    assert result.hits[0].article_id == "return-policy"
    assert result.kb_version == 1
    assert result.degraded == []
    assert 0 < len(result.hits) <= 5
    assert all(0.3 <= hit.score <= 1 for hit in result.hits)
    assert result.hits == sorted(result.hits, key=lambda hit: -hit.score)


@pytest.mark.parametrize(
    ("tenant_id", "query", "other_store_article"),
    [
        ("eastwind-outdoor", "How do I clean my cast iron skillet?", "cookware-care"),
        (
            "eastwind-home",
            "How should I store my sleeping bag?",
            "sleeping-bag-temperature-ratings",
        ),
        ("eastwind-home", "What is the return shipping cost for furniture?", None),
    ],
)
async def test_results_come_only_from_the_tenant(
    engine: AsyncEngine, tenant_id: str, query: str, other_store_article: str | None
) -> None:
    result = await _retriever(engine).search(tenant_id, query, rerank=False)

    store = TENANTS[tenant_id]
    assert result.hits
    assert all(hit.url.startswith(f"https://help.eastwind-{store}.example/") for hit in result.hits)
    assert other_store_article not in {hit.article_id for hit in result.hits}


async def test_nothing_relevant_is_a_logged_content_gap(engine: AsyncEngine) -> None:
    result = await _retriever(engine).search("eastwind-outdoor", "Do you sell gift vouchers?")

    assert result.hits == []
    assert result.best_score is not None and result.best_score < 0.3
    assert await _gaps(engine) == ["Do you sell gift vouchers?"]


async def test_a_gap_is_logged_without_emails_or_phone_numbers(engine: AsyncEngine) -> None:
    await _retriever(engine).search(
        "eastwind-outdoor", "gift vouchers for jane.doe@example.com, call 415-555-0132"
    )

    assert await _gaps(engine) == ["gift vouchers for [EMAIL], call [PHONE]"]


async def test_gaps_are_not_logged_when_asked(engine: AsyncEngine) -> None:
    await _retriever(engine).search("eastwind-outdoor", "Do you sell gift vouchers?", log_gap=False)

    assert await _gaps(engine) == []


async def test_without_embeddings_keyword_search_still_answers(engine: AsyncEngine) -> None:
    gateway = FakeGateway(failing={"/v1/embed"})

    result = await _retriever(engine, gateway).search("eastwind-outdoor", "tent warranty years")

    assert result.degraded == ["embedding"]
    assert "warranty" in {hit.article_id for hit in result.hits}


async def test_without_the_reranker_fused_order_is_used(engine: AsyncEngine) -> None:
    gateway = FakeGateway(failing={"/v1/rerank"})

    result = await _retriever(engine, gateway).search("eastwind-home", "rug sizes for a bedroom")

    assert result.degraded == ["rerank"]
    assert result.hits[0].article_id == "rug-sizing-and-care"
    assert len(result.hits) == 5


async def test_tenant_without_a_knowledge_base(engine: AsyncEngine) -> None:
    gateway = FakeGateway()

    result = await _retriever(engine, gateway).search("no-kb", "Where is my order?")

    assert (result.hits, result.kb_version) == ([], None)
    assert gateway.calls == []
