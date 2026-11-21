"""Knowledge-base search (DESIGN.md §7.3): hybrid vector and keyword search over the
tenant's active KB version, reciprocal rank fusion, then reranking.

When a step fails, the search degrades rather than failing: without query embeddings it
uses keyword search alone; without the reranker it keeps the fused order. The result
lists what was degraded, so callers and traces can tell.
"""

import logging
import uuid
from dataclasses import dataclass, field, replace

from sqlalchemy import Text, cast, func, literal_column, select, text
from sqlalchemy.dialects.postgresql import TSQUERY
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from solvestar_api.gateway import GatewayCallError, GatewayClient
from solvestar_api.retrieval.ingest import EMBED_ROUTE, embedding_text
from solvestar_db.models import ContentGap, KBChunk, KBDocument, KBVersion
from solvestar_db.scope import require_tenant, sessions
from solvestar_pii.personal import mask
from solvestar_telemetry import TRACER

logger = logging.getLogger(__name__)

RERANK_ROUTE = "rerank"
CANDIDATES = 30  # per search method, and how many fused results are reranked
RRF_K = 60


@dataclass(frozen=True)
class SearchHit:
    chunk_id: uuid.UUID
    article_id: str
    title: str
    url: str
    heading_path: str
    text: str
    score: float  # reranker relevance (0 to 1), or the fusion score when not reranked


@dataclass(frozen=True)
class SearchResult:
    hits: list[SearchHit]
    kb_version: int | None
    degraded: list[str] = field(default_factory=list)  # "embedding", "rerank"
    best_score: float | None = None


class Retriever:
    def __init__(self, engine: AsyncEngine, gateway: GatewayClient, min_relevance: float):
        self._sessions = sessions(engine)
        self._gateway = gateway
        self._min_relevance = min_relevance

    async def search(
        self,
        tenant_id: str,
        query: str,
        *,
        top_k: int = 5,
        rerank: bool = True,
        log_gap: bool = True,
        conversation_id: uuid.UUID | None = None,
    ) -> SearchResult:
        """Up to `top_k` relevant chunks. An empty result means nothing relevant was found;
        it is logged as a content gap unless `log_gap` is false (evals). In a
        retrieval.search span (DESIGN.md §16.1)."""
        with TRACER.start_as_current_span(
            "retrieval.search", attributes={"tenant": tenant_id, "top_k": top_k}
        ) as span:
            result = await self._search(tenant_id, query, top_k, rerank, log_gap, conversation_id)
            span.set_attributes({"hit_count": len(result.hits), "degraded": result.degraded})
            return result

    async def _search(
        self,
        tenant_id: str,
        query: str,
        top_k: int,
        rerank: bool,
        log_gap: bool,
        conversation_id: uuid.UUID | None,
    ) -> SearchResult:
        require_tenant(tenant_id)
        async with self._sessions() as session:
            version = await session.scalar(
                select(KBVersion).where(
                    KBVersion.tenant_id == tenant_id, KBVersion.status == "active"
                )
            )
        if version is None:
            logger.warning("No active knowledge base for %s", tenant_id)
            return SearchResult(hits=[], kb_version=None)

        degraded = []
        vector: list[float] | None = None
        try:
            embedded = await self._gateway.embed(EMBED_ROUTE, tenant_id, [query], "query")
            vector = embedded.vectors[0]
        except GatewayCallError as exc:
            logger.warning("Query embedding failed, using keyword search only: %s", exc)
            degraded.append("embedding")

        async with self._sessions() as session, session.begin():
            vector_ids = await _vector_search(session, version.id, vector) if vector else []
            keyword_ids = await _keyword_search(session, version.id, query)
            fused = _fuse([vector_ids, keyword_ids])[:CANDIDATES]
            candidates = await _load(session, [chunk_id for chunk_id, _ in fused])

        hits = [_hit(candidates[chunk_id], score) for chunk_id, score in fused]
        best_score = None
        if hits and rerank:
            try:
                ranking = await self._gateway.rerank(
                    RERANK_ROUTE,
                    tenant_id,
                    query,
                    [_rerank_text(candidates[hit.chunk_id]) for hit in hits],
                    top_k,
                )
            except GatewayCallError as exc:
                logger.warning("Reranking failed, using fused order: %s", exc)
                degraded.append("rerank")
            else:
                best_score = ranking[0][1] if ranking else None
                hits = [
                    replace(hits[index], score=score)
                    for index, score in ranking
                    if score >= self._min_relevance
                ]
        hits = hits[:top_k]

        if not hits and log_gap:
            async with self._sessions.begin() as session:
                session.add(
                    ContentGap(
                        tenant_id=tenant_id,
                        query=mask(query),  # the topic, without the customer's email or phone
                        kb_version_id=version.id,
                        best_score=best_score,
                        conversation_id=conversation_id,
                    )
                )
        return SearchResult(
            hits=hits, kb_version=version.version, degraded=degraded, best_score=best_score
        )


async def _vector_search(
    session: AsyncSession, version_id: uuid.UUID, vector: list[float]
) -> list[uuid.UUID]:
    # Without iterative scans, an HNSW index scan stops after ef_search candidates and the
    # version filter can leave fewer than CANDIDATES results.
    await session.execute(text("SET LOCAL hnsw.iterative_scan = strict_order"))
    query = (
        select(KBChunk.id)
        .where(KBChunk.kb_version_id == version_id)
        .order_by(KBChunk.embedding.cosine_distance(vector))
        .limit(CANDIDATES)
    )
    return list(await session.scalars(query))


async def _keyword_search(
    session: AsyncSession, version_id: uuid.UUID, query: str
) -> list[uuid.UUID]:
    # Any query word may match (OR), unlike plainto_tsquery's AND: customers' questions
    # rarely use every word an article does.
    words = func.plainto_tsquery(literal_column("'english'::regconfig"), query)
    tsquery = cast(func.replace(cast(words, Text), "&", "|"), TSQUERY)
    statement = (
        select(KBChunk.id)
        .where(KBChunk.kb_version_id == version_id, KBChunk.tsv.op("@@")(tsquery))
        .order_by(func.ts_rank_cd(KBChunk.tsv, tsquery).desc())
        .limit(CANDIDATES)
    )
    return list(await session.scalars(statement))


def _fuse(rankings: list[list[uuid.UUID]]) -> list[tuple[uuid.UUID, float]]:
    """Reciprocal rank fusion: each list adds 1 / (RRF_K + rank) to an item's score."""
    scores: dict[uuid.UUID, float] = {}
    for ranking in rankings:
        for rank, chunk_id in enumerate(ranking, start=1):
            scores[chunk_id] = scores.get(chunk_id, 0.0) + 1 / (RRF_K + rank)
    return sorted(scores.items(), key=lambda item: item[1], reverse=True)


@dataclass(frozen=True)
class _Candidate:
    chunk: KBChunk
    document: KBDocument


async def _load(session: AsyncSession, chunk_ids: list[uuid.UUID]) -> dict[uuid.UUID, _Candidate]:
    rows = await session.execute(
        select(KBChunk, KBDocument)
        .join(KBDocument, KBDocument.id == KBChunk.document_id)
        .where(KBChunk.id.in_(chunk_ids))
    )
    return {chunk.id: _Candidate(chunk, document) for chunk, document in rows}


def _hit(candidate: _Candidate, score: float) -> SearchHit:
    chunk, document = candidate.chunk, candidate.document
    return SearchHit(
        chunk_id=chunk.id,
        article_id=document.external_ref,
        title=document.title,
        url=document.url,
        heading_path=chunk.heading_path,
        text=chunk.text,
        score=score,
    )


def _rerank_text(candidate: _Candidate) -> str:
    chunk = candidate.chunk
    return embedding_text(chunk.heading_path, chunk.context, chunk.text)
