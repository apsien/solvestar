"""Test helpers for the knowledge base: a fake gateway and the real help-center articles.

The fake gateway's embeddings are word-count vectors and its reranker scores word overlap,
so similar texts get similar vectors and searches behave sensibly without a model.
"""

import json
import re
import zlib
from dataclasses import dataclass, field
from typing import Any

import httpx2

from eastwind_mock.main import HELP_CENTER_DIR, _article
from solvestar_api.gateway import GatewayClient
from solvestar_db.models import EMBEDDING_DIMENSIONS
from solvestar_domain.models import Article

STOPWORDS = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "be",
        "can",
        "do",
        "for",
        "from",
        "how",
        "i",
        "in",
        "is",
        "it",
        "my",
        "of",
        "on",
        "or",
        "the",
        "to",
        "was",
        "what",
        "when",
        "where",
        "which",
        "with",
        "you",
        "your",
    ]
)


def words(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in STOPWORDS]


def bag_of_words(text: str) -> list[float]:
    vector = [0.0] * EMBEDDING_DIMENSIONS
    for word in words(text):
        vector[zlib.crc32(word.encode()) % EMBEDDING_DIMENSIONS] += 1.0
    if not any(vector):
        vector[0] = 1.0  # pgvector cannot compute cosine distance for a zero vector
    return vector


@dataclass
class FakeGateway:
    """Answers /v1/generate, /v1/embed, and /v1/rerank. Set `failing` to a path to make it
    answer 503 there."""

    failing: set[str] = field(default_factory=set)
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    def calls_to(self, path: str) -> list[dict[str, Any]]:
        return [body for called, body in self.calls if called == path]

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        body = json.loads(request.content)
        self.calls.append((path, body))
        if path in self.failing:
            error = {"type": "unavailable", "message": "All targets failed"}
            return httpx2.Response(503, json={"error": error})
        if path == "/v1/generate":
            section = body["request"]["messages"][0]["content"].split("<section>\n")[1]
            heading = section.splitlines()[0]
            text = f"This section of the help center covers {heading}."
            return httpx2.Response(
                200,
                json={"message": {"content": [{"type": "text", "text": text}]}, "outcome": "ok"},
            )
        if path == "/v1/embed":
            vectors = [bag_of_words(text) for text in body["texts"]]
            return httpx2.Response(
                200, json={"embeddings": vectors, "model": "fake-embed", "cache_hits": 0}
            )
        if path == "/v1/rerank":
            query = set(words(body["query"]))
            scores = [
                len(query & set(words(document))) / max(len(query), 1)
                for document in body["documents"]
            ]
            order = sorted(range(len(scores)), key=lambda i: -scores[i])[: body["top_k"]]
            results = [{"index": i, "relevance_score": scores[i]} for i in order]
            return httpx2.Response(200, json={"results": results})
        return httpx2.Response(404, json={"detail": "Not Found"})

    def client(self) -> GatewayClient:
        transport = httpx2.MockTransport(self.handle)
        return GatewayClient(httpx2.AsyncClient(transport=transport, base_url="http://gw.test"))


def load_articles(store: str) -> list[Article]:
    """The repository's help-center articles, as the Eastwind adapter would return them."""
    return [
        Article(
            id=data["id"],
            title=data["title"],
            url=data["html_url"],
            category=data["category"],
            updated=data["updated_at"],
            body=data["body_markdown"],
        )
        for data in (
            _article(store, path) for path in sorted(HELP_CENTER_DIR.glob(f"{store}/*.md"))
        )
    ]


@dataclass
class StaticHelpCenter:
    articles: list[Article]

    async def list_articles(self) -> list[Article]:
        return self.articles
