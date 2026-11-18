"""Knowledge-base ingestion: help-center articles into a new KB version (DESIGN.md §7.1).

articles → chunks by heading → a context sentence per chunk (gateway `contextualize`
route) → embeddings (gateway `embed` route) → a new version, built as `building` and
switched to `active` in one transaction. Searches keep using the previous version until
the switch, and a failed build is marked `failed` and never served.

Re-ingesting is cheap: chunks whose document is unchanged reuse their context sentence,
and the gateway's embedding cache serves their vectors.
"""

import asyncio
import hashlib
import logging
import uuid
from dataclasses import dataclass

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from solvestar_api.gateway import GatewayClient
from solvestar_api.retrieval.chunking import Chunk, chunk_markdown
from solvestar_db.models import KBChunk, KBDocument, KBVersion, Tenant
from solvestar_domain.models import Article
from solvestar_domain.ports import HelpCenter

logger = logging.getLogger(__name__)

CONTEXTUALIZE_ROUTE = "contextualize"
EMBED_ROUTE = "embed"
EMBED_BATCH = 64
CONCURRENT_CONTEXT_CALLS = 8
RETIRED_VERSIONS_KEPT = 2

CONTEXT_SYSTEM = (
    "You help a search engine index a store's help-center articles. Given an article and "
    "one section of it, write one short sentence that situates the section within the "
    "article, naming the store's policy or topic it covers. Reply with the sentence only."
)


class IngestError(Exception):
    pass


@dataclass(frozen=True)
class IngestResult:
    version: int
    documents: int
    chunks: int
    contexts_reused: int
    embeddings_cached: int


@dataclass
class _Document:
    article: Article
    content_hash: str
    chunks: list[Chunk]
    contexts: list[str | None]


def embedding_text(heading_path: str, context: str, text: str) -> str:
    """What is embedded (and reranked) for a chunk: where it sits, its context, its text."""
    return f"{heading_path}\n\n{context}\n\n{text}".strip()


async def ingest(
    engine: AsyncEngine, gateway: GatewayClient, help_center: HelpCenter, tenant_id: str
) -> IngestResult:
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    version = await _create_version(sessions, tenant_id)
    try:
        result = await _build(sessions, gateway, help_center, tenant_id, version)
    except BaseException as exc:
        async with sessions.begin() as session:
            await session.execute(
                update(KBVersion)
                .where(KBVersion.id == version.id)
                .values(status="failed", error=repr(exc)[:2000])
            )
        raise
    await _activate(sessions, tenant_id, version.id)
    logger.info("Activated KB version %s for %s", version.version, tenant_id)
    return result


async def _create_version(sessions: async_sessionmaker[AsyncSession], tenant_id: str) -> KBVersion:
    async with sessions.begin() as session:
        # Serializes builds per tenant, so version numbers don't collide.
        await session.execute(select(Tenant.id).where(Tenant.id == tenant_id).with_for_update())
        latest = await session.scalar(
            select(func.max(KBVersion.version)).where(KBVersion.tenant_id == tenant_id)
        )
        version = KBVersion(tenant_id=tenant_id, version=(latest or 0) + 1, status="building")
        session.add(version)
    return version


async def _build(
    sessions: async_sessionmaker[AsyncSession],
    gateway: GatewayClient,
    help_center: HelpCenter,
    tenant_id: str,
    version: KBVersion,
) -> IngestResult:
    articles = await help_center.list_articles()
    if not articles:
        raise IngestError(f"The help center returned no articles for {tenant_id}")

    previous = await _previous_contexts(sessions, tenant_id)
    documents = []
    reused = 0
    for article in articles:
        content_hash = _hash(article)
        chunks = chunk_markdown(article.body)
        known = previous.get((article.id, content_hash), {})
        contexts = [known.get((chunk.heading_path, chunk.text)) for chunk in chunks]
        reused += sum(context is not None for context in contexts)
        documents.append(_Document(article, content_hash, chunks, contexts))

    await _write_missing_contexts(gateway, tenant_id, documents)

    texts = [
        embedding_text(chunk.heading_path, context or "", chunk.text)
        for document in documents
        for chunk, context in zip(document.chunks, document.contexts, strict=True)
    ]
    vectors: list[list[float]] = []
    cached = 0
    models = set()
    for start in range(0, len(texts), EMBED_BATCH):
        embedded = await gateway.embed(
            EMBED_ROUTE, tenant_id, texts[start : start + EMBED_BATCH], "document"
        )
        vectors.extend(embedded.vectors)
        cached += embedded.cache_hits
        models.add(embedded.model)
    if len(models) != 1:
        raise IngestError(f"Chunks were embedded with different models: {sorted(models)}")

    async with sessions.begin() as session:
        rows = [
            KBDocument(
                id=uuid.uuid4(),
                tenant_id=tenant_id,
                kb_version_id=version.id,
                external_ref=document.article.id,
                title=document.article.title,
                url=document.article.url,
                category=document.article.category,
                source_updated=document.article.updated,
                content_hash=document.content_hash,
            )
            for document in documents
        ]
        session.add_all(rows)
        await session.flush()  # chunks reference documents, and no ORM relationship orders them
        vector_iter = iter(vectors)
        session.add_all(
            KBChunk(
                tenant_id=tenant_id,
                kb_version_id=version.id,
                document_id=row.id,
                ordinal=ordinal,
                heading_path=chunk.heading_path,
                text=chunk.text,
                context=context or "",
                token_count=chunk.token_count,
                embedding=next(vector_iter),
            )
            for row, document in zip(rows, documents, strict=True)
            for ordinal, (chunk, context) in enumerate(
                zip(document.chunks, document.contexts, strict=True)
            )
        )
        await session.execute(
            update(KBVersion)
            .where(KBVersion.id == version.id)
            .values(
                document_count=len(documents),
                chunk_count=len(texts),
                embedding_model=models.pop(),
            )
        )

    return IngestResult(
        version=version.version,
        documents=len(documents),
        chunks=len(texts),
        contexts_reused=reused,
        embeddings_cached=cached,
    )


async def _previous_contexts(
    sessions: async_sessionmaker[AsyncSession], tenant_id: str
) -> dict[tuple[str, str], dict[tuple[str, str], str]]:
    """Context sentences of the active version, by (article id, content hash) and then by
    (heading path, chunk text)."""
    query = (
        select(KBDocument.external_ref, KBDocument.content_hash, KBChunk)
        .join(KBChunk, KBChunk.document_id == KBDocument.id)
        .join(KBVersion, KBVersion.id == KBDocument.kb_version_id)
        .where(KBVersion.tenant_id == tenant_id, KBVersion.status == "active")
    )
    contexts: dict[tuple[str, str], dict[tuple[str, str], str]] = {}
    async with sessions() as session:
        for external_ref, content_hash, chunk in await session.execute(query):
            key = (chunk.heading_path, chunk.text)
            contexts.setdefault((external_ref, content_hash), {})[key] = chunk.context
    return contexts


async def _write_missing_contexts(
    gateway: GatewayClient, tenant_id: str, documents: list[_Document]
) -> None:
    limit = asyncio.Semaphore(CONCURRENT_CONTEXT_CALLS)

    async def fill(document: _Document, index: int) -> None:
        async with limit:
            document.contexts[index] = await _context(
                gateway, tenant_id, document.article, document.chunks[index]
            )

    async with asyncio.TaskGroup() as group:
        for document in documents:
            for index, context in enumerate(document.contexts):
                if context is None:
                    group.create_task(fill(document, index))


async def _context(gateway: GatewayClient, tenant_id: str, article: Article, chunk: Chunk) -> str:
    response = await gateway.generate(
        CONTEXTUALIZE_ROUTE,
        tenant_id,
        {
            "max_tokens": 150,
            "system": CONTEXT_SYSTEM,
            "messages": [
                {
                    "role": "user",
                    "content": (
                        f"<article>\n# {article.title}\n\n{article.body}\n</article>\n\n"
                        f"<section>\n{chunk.heading_path}\n\n{chunk.text}\n</section>"
                    ),
                }
            ],
        },
    )
    if response["outcome"] == "refused":
        logger.warning("Context refused for %s / %s", article.id, chunk.heading_path)
        return ""
    return "".join(
        block["text"] for block in response["message"]["content"] if block["type"] == "text"
    ).strip()


async def _activate(
    sessions: async_sessionmaker[AsyncSession], tenant_id: str, version_id: uuid.UUID
) -> None:
    async with sessions.begin() as session:
        await session.execute(select(Tenant.id).where(Tenant.id == tenant_id).with_for_update())
        await session.execute(
            update(KBVersion)
            .where(KBVersion.tenant_id == tenant_id, KBVersion.status == "active")
            .values(status="retired")
        )
        await session.execute(
            update(KBVersion)
            .where(KBVersion.id == version_id)
            .values(status="active", activated_at=func.now())
        )
        kept = (
            select(KBVersion.id)
            .where(KBVersion.tenant_id == tenant_id, KBVersion.status == "retired")
            .order_by(KBVersion.version.desc())
            .limit(RETIRED_VERSIONS_KEPT)
        )
        await session.execute(
            delete(KBVersion).where(
                KBVersion.tenant_id == tenant_id,
                KBVersion.status.in_(["retired", "failed"]),
                KBVersion.id.not_in(kept),
            )
        )


def _hash(article: Article) -> str:
    content = "\0".join([article.title, article.url, article.body])
    return hashlib.sha256(content.encode()).hexdigest()
