"""Knowledge-base ingestion: help-center articles into a new KB version (DESIGN.md §7.1).

articles → chunks by heading → a context sentence per chunk (gateway `contextualize`
route) → embeddings (gateway `embed` route) → a new version, built as `building` and
switched to `active` in one transaction. Searches keep using the previous version until
the switch, and a failed build is marked `failed` and never served.

The build is three steps (IngestSteps): start a version and list the articles, build each
document (its own transaction, so it can be retried on its own), and activate. The worker's
KbIngestionWorkflow runs them as activities, several documents at a time (`make kb-ingest`);
`ingest` runs them one after another in this process (`make kb-ingest DIRECT=1`, tests,
evals).

Re-ingesting is cheap: chunks whose document is unchanged reuse their context sentence,
and the gateway's embedding cache serves their vectors.
"""

import asyncio
import hashlib
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from solvestar_api.gateway import GatewayClient
from solvestar_api.retrieval.chunking import Chunk, chunk_markdown
from solvestar_db.models import KBChunk, KBDocument, KBVersion, Tenant
from solvestar_db.scope import require_tenant, sessions, tenant_scope
from solvestar_domain.models import Article
from solvestar_domain.ports import HelpCenter

logger = logging.getLogger(__name__)

CONTEXTUALIZE_ROUTE = "contextualize"
EMBED_ROUTE = "embed"
EMBED_BATCH = 64
CONCURRENT_CONTEXT_CALLS = 8
RETIRED_VERSIONS_KEPT = 2

INGESTION_WORKFLOW = "KbIngestionWorkflow"

CONTEXT_SYSTEM = (
    "You help a search engine index a store's help-center articles. Given an article and "
    "one section of it, write one short sentence that situates the section within the "
    "article, naming the store's policy or topic it covers. Reply with the sentence only."
)


class IngestError(Exception):
    """A build that can't succeed by retrying (no articles; mixed embedding models)."""


@dataclass(frozen=True)
class IngestResult:
    version: int
    documents: int
    chunks: int
    contexts_reused: int
    embeddings_cached: int


@dataclass
class IngestionInput:
    tenant_id: str


def ingestion_workflow_id(tenant_id: str) -> str:
    """One build per tenant at a time."""
    return f"kb-ingestion-{tenant_id}"


@dataclass
class NewVersion:
    version_id: str
    version: int
    articles: list[dict[str, Any]]  # Article, as JSON


@dataclass
class DocumentBuilt:
    chunks: int
    contexts_reused: int
    embeddings_cached: int
    model: str


def embedding_text(heading_path: str, context: str, text: str) -> str:
    """What is embedded (and reranked) for a chunk: where it sits, its context, its text."""
    return f"{heading_path}\n\n{context}\n\n{text}".strip()


async def ingest(
    engine: AsyncEngine, gateway: GatewayClient, help_center: HelpCenter, tenant_id: str
) -> IngestResult:
    """Builds and activates a version here, one document after another, in the tenant's
    scope."""
    steps = IngestSteps(engine, gateway, lambda _: help_center)
    with tenant_scope(tenant_id):
        new = await steps.start(tenant_id)
        try:
            built = [
                await steps.build_document(tenant_id, new.version_id, article)
                for article in new.articles
            ]
            result = await steps.activate(tenant_id, new.version_id, built)
        except BaseException as exc:
            await steps.fail(tenant_id, new.version_id, repr(exc))
            raise
    return result


class IngestSteps:
    """Each step is safe to retry, and runs in the tenant's scope."""

    def __init__(
        self,
        engine: AsyncEngine,
        gateway: GatewayClient,
        help_center: Callable[[str], HelpCenter],
    ):
        self._sessions = sessions(engine)
        self._gateway = gateway
        self._help_center = help_center

    async def start(self, tenant_id: str) -> NewVersion:
        """Lists the articles, then creates a `building` version (a retry after a failed
        listing creates nothing). Raises IngestError, with the version marked `failed`, when
        there are none."""
        require_tenant(tenant_id)
        articles = await self._help_center(tenant_id).list_articles()
        async with self._sessions.begin() as session:
            # Serializes builds per tenant, so version numbers don't collide.
            await session.execute(select(Tenant.id).where(Tenant.id == tenant_id).with_for_update())
            latest = await session.scalar(
                select(func.max(KBVersion.version)).where(KBVersion.tenant_id == tenant_id)
            )
            version = KBVersion(tenant_id=tenant_id, version=(latest or 0) + 1, status="building")
            session.add(version)
        if not articles:
            error = IngestError(f"The help center returned no articles for {tenant_id}")
            await self.fail(tenant_id, str(version.id), repr(error))
            raise error
        return NewVersion(
            str(version.id), version.version, [a.model_dump(mode="json") for a in articles]
        )

    async def build_document(
        self, tenant_id: str, version_id: str, article_json: dict[str, Any]
    ) -> DocumentBuilt:
        """One article into the version: its chunks, their context sentences (reused from
        the active version when the article is unchanged), and embeddings. Written in one
        transaction, replacing what an earlier attempt wrote."""
        require_tenant(tenant_id)
        article = Article.model_validate(article_json)
        content_hash = _hash(article)
        chunks = chunk_markdown(article.body)
        known = await self._previous_contexts(tenant_id, article.id, content_hash)
        contexts = [known.get((chunk.heading_path, chunk.text)) for chunk in chunks]
        reused = sum(context is not None for context in contexts)
        await self._write_missing_contexts(tenant_id, article, chunks, contexts)

        texts = [
            embedding_text(chunk.heading_path, context or "", chunk.text)
            for chunk, context in zip(chunks, contexts, strict=True)
        ]
        vectors: list[list[float]] = []
        cached = 0
        models = set()
        for start in range(0, len(texts), EMBED_BATCH):
            embedded = await self._gateway.embed(
                EMBED_ROUTE, tenant_id, texts[start : start + EMBED_BATCH], "document"
            )
            vectors.extend(embedded.vectors)
            cached += embedded.cache_hits
            models.add(embedded.model)
        if len(models) != 1:
            raise IngestError(f"Chunks were embedded with different models: {sorted(models)}")

        version = uuid.UUID(version_id)
        async with self._sessions.begin() as session:
            await session.execute(
                delete(KBDocument).where(
                    KBDocument.kb_version_id == version, KBDocument.external_ref == article.id
                )
            )
            document = KBDocument(
                id=uuid.uuid4(),
                tenant_id=tenant_id,
                kb_version_id=version,
                external_ref=article.id,
                title=article.title,
                url=article.url,
                category=article.category,
                source_updated=article.updated,
                content_hash=content_hash,
            )
            session.add(document)
            await session.flush()  # chunks reference the document, and no ORM relationship
            session.add_all(
                KBChunk(
                    tenant_id=tenant_id,
                    kb_version_id=version,
                    document_id=document.id,
                    ordinal=ordinal,
                    heading_path=chunk.heading_path,
                    text=chunk.text,
                    context=context or "",
                    token_count=chunk.token_count,
                    embedding=vector,
                )
                for ordinal, (chunk, context, vector) in enumerate(
                    zip(chunks, contexts, vectors, strict=True)
                )
            )
        return DocumentBuilt(len(chunks), reused, cached, models.pop())

    async def activate(
        self, tenant_id: str, version_id: str, built: list[DocumentBuilt]
    ) -> IngestResult:
        """Checks the version is complete and embedded with one model, then makes it the
        active one, in one transaction. Raises IngestError when it isn't."""
        require_tenant(tenant_id)
        models = {document.model for document in built}
        if len(models) != 1:
            raise IngestError(f"Chunks were embedded with different models: {sorted(models)}")
        version = uuid.UUID(version_id)
        chunks = sum(document.chunks for document in built)
        async with self._sessions.begin() as session:
            await session.execute(select(Tenant.id).where(Tenant.id == tenant_id).with_for_update())
            row = await session.get_one(KBVersion, version)
            if row.status == "active":  # a retry after the switch
                return _result(row.version, built)
            documents = await session.scalar(
                select(func.count())
                .select_from(KBDocument)
                .where(KBDocument.kb_version_id == version)
            )
            if documents != len(built):
                raise IngestError(
                    f"Version {row.version} has {documents} documents, expected {len(built)}"
                )
            await session.execute(
                update(KBVersion)
                .where(KBVersion.tenant_id == tenant_id, KBVersion.status == "active")
                .values(status="retired")
            )
            await session.execute(
                update(KBVersion)
                .where(KBVersion.id == version)
                .values(
                    status="active",
                    activated_at=func.now(),
                    document_count=len(built),
                    chunk_count=chunks,
                    embedding_model=models.pop(),
                )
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
        logger.info("Activated KB version %s for %s", row.version, tenant_id)
        return _result(row.version, built)

    async def fail(self, tenant_id: str, version_id: str, error: str) -> None:
        """Marks a build `failed`, and removes the documents it wrote; never served."""
        require_tenant(tenant_id)
        version = uuid.UUID(version_id)
        async with self._sessions.begin() as session:
            await session.execute(delete(KBDocument).where(KBDocument.kb_version_id == version))
            await session.execute(
                update(KBVersion)
                .where(KBVersion.id == version, KBVersion.status == "building")
                .values(status="failed", error=error[:2000])
            )

    async def _previous_contexts(
        self, tenant_id: str, article_id: str, content_hash: str
    ) -> dict[tuple[str, str], str]:
        """The article's context sentences in the active version, by (heading path, chunk
        text), if it hasn't changed since."""
        query = (
            select(KBChunk.heading_path, KBChunk.text, KBChunk.context)
            .join(KBDocument, KBChunk.document_id == KBDocument.id)
            .join(KBVersion, KBVersion.id == KBDocument.kb_version_id)
            .where(
                KBVersion.tenant_id == tenant_id,
                KBVersion.status == "active",
                KBDocument.external_ref == article_id,
                KBDocument.content_hash == content_hash,
            )
        )
        async with self._sessions() as session:
            rows = await session.execute(query)
            return {(heading, text): context for heading, text, context in rows}

    async def _write_missing_contexts(
        self, tenant_id: str, article: Article, chunks: list[Chunk], contexts: list[str | None]
    ) -> None:
        limit = asyncio.Semaphore(CONCURRENT_CONTEXT_CALLS)

        async def fill(index: int) -> None:
            async with limit:
                contexts[index] = await _context(self._gateway, tenant_id, article, chunks[index])

        async with asyncio.TaskGroup() as group:
            for index, context in enumerate(contexts):
                if context is None:
                    group.create_task(fill(index))


def _result(version: int, built: list[DocumentBuilt]) -> IngestResult:
    return IngestResult(
        version=version,
        documents=len(built),
        chunks=sum(document.chunks for document in built),
        contexts_reused=sum(document.contexts_reused for document in built),
        embeddings_cached=sum(document.embeddings_cached for document in built),
    )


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


def _hash(article: Article) -> str:
    content = "\0".join([article.title, article.url, article.body])
    return hashlib.sha256(content.encode()).hexdigest()
