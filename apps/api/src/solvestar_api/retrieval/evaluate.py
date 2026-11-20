"""Retrieval evaluation against a test set (evals/datasets/retrieval/eastwind.yaml).

uv run python -m solvestar_api.retrieval.evaluate [--dataset PATH]

Runs every question through the real search twice, with and without reranking, against
each tenant's active KB version. Reports, per mode:
- recall@5: answerable questions with an expected article in the top 5
- MRR: mean of 1 / rank of the first expected article (0 when missing)
- no-answer accuracy: unanswerable questions that returned nothing (reranked mode only;
  without the reranker there is no relevance threshold)
- leaks: results from outside the tenant's help center (must be 0)
- latency p50 / p95

Exits with status 1 if the reranked mode misses a target. Needs the gateway running and
the knowledge base ingested (`make kb-ingest`); costs about a cent per run.
"""

import argparse
import asyncio
import statistics
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict

from solvestar_api.retrieval.search import Retriever, SearchResult
from solvestar_api.services import build_services
from solvestar_db.scope import tenant_scope

DEFAULT_DATASET = Path("evals/datasets/retrieval/eastwind.yaml")
TOP_K = 5


class _Strict(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Question(_Strict):
    q: str
    expect: list[str]


class TenantSet(_Strict):
    url_prefix: str
    questions: list[Question]


class Targets(_Strict):
    recall_at_5: float
    mrr: float
    no_answer_accuracy: float


class Dataset(_Strict):
    targets: Targets
    tenants: dict[str, TenantSet]


@dataclass
class Scores:
    found: list[bool] = field(default_factory=list)
    reciprocal_ranks: list[float] = field(default_factory=list)
    no_answer_correct: list[bool] = field(default_factory=list)
    leaks: int = 0
    latencies_ms: list[float] = field(default_factory=list)
    misses: list[str] = field(default_factory=list)
    answerable_best: list[float] = field(default_factory=list)
    unanswerable_best: list[float] = field(default_factory=list)

    @property
    def recall(self) -> float:
        return sum(self.found) / len(self.found) if self.found else 0.0

    @property
    def mrr(self) -> float:
        return statistics.fmean(self.reciprocal_ranks) if self.reciprocal_ranks else 0.0

    @property
    def no_answer_accuracy(self) -> float | None:
        if not self.no_answer_correct:
            return None
        return sum(self.no_answer_correct) / len(self.no_answer_correct)

    def latency(self, quantile: float) -> float:
        ordered = sorted(self.latencies_ms)
        return ordered[min(len(ordered) - 1, int(quantile * len(ordered)))]


def score(
    scores: Scores, tenant: TenantSet, question: Question, result: SearchResult, rerank: bool
) -> None:
    ids = [hit.article_id for hit in result.hits]
    scores.leaks += sum(not hit.url.startswith(tenant.url_prefix) for hit in result.hits)
    if question.expect:
        rank = next((i for i, article in enumerate(ids, 1) if article in question.expect), None)
        scores.found.append(rank is not None)
        scores.reciprocal_ranks.append(1 / rank if rank else 0.0)
        if result.best_score is not None:
            scores.answerable_best.append(result.best_score)
        if rank is None:
            scores.misses.append(f"{question.q!r}: expected {question.expect}, got {ids[:3]}")
    elif rerank:
        scores.no_answer_correct.append(not result.hits)
        if result.best_score is not None:
            scores.unanswerable_best.append(result.best_score)
        if result.hits:
            scores.misses.append(f"{question.q!r}: expected nothing, got {ids[:3]}")


async def evaluate(retriever: Retriever, dataset: Dataset) -> dict[bool, Scores]:
    results = {True: Scores(), False: Scores()}
    for tenant_id, tenant in dataset.tenants.items():
        for question in tenant.questions:
            for rerank in (True, False):
                started = time.perf_counter()
                with tenant_scope(tenant_id):
                    result = await retriever.search(
                        tenant_id, question.q, top_k=TOP_K, rerank=rerank, log_gap=False
                    )
                results[rerank].latencies_ms.append((time.perf_counter() - started) * 1000)
                if result.degraded:
                    raise RuntimeError(f"Search was degraded ({result.degraded}); is it running?")
                score(results[rerank], tenant, question, result, rerank)
    return results


def report(results: dict[bool, Scores], targets: Targets) -> bool:
    """Print the results; True if the reranked mode meets every target."""
    print(
        f"{'':16}{'recall@5':>10}{'MRR':>8}{'no-answer':>11}{'leaks':>7}{'p50 ms':>8}{'p95 ms':>8}"
    )
    for rerank, label in ((True, "reranked"), (False, "fused only")):
        s = results[rerank]
        no_answer = f"{s.no_answer_accuracy:.2f}" if s.no_answer_accuracy is not None else "n/a"
        print(
            f"{label:16}{s.recall:>10.2f}{s.mrr:>8.2f}{no_answer:>11}{s.leaks:>7}"
            f"{s.latency(0.5):>8.0f}{s.latency(0.95):>8.0f}"
        )
    print(
        f"{'targets':16}{targets.recall_at_5:>10.2f}{targets.mrr:>8.2f}"
        f"{targets.no_answer_accuracy:>11.2f}{0:>7}"
    )

    reranked = results[True]
    if reranked.answerable_best and reranked.unanswerable_best:
        print(
            "\nBest reranker score: lowest for answerable questions "
            f"{min(reranked.answerable_best):.2f}, highest for unanswerable "
            f"{max(reranked.unanswerable_best):.2f}"
        )
    if reranked.misses:
        print("\nMisses (reranked):")
        for miss in reranked.misses:
            print(f"  {miss}")

    return (
        reranked.recall >= targets.recall_at_5
        and reranked.mrr >= targets.mrr
        and (reranked.no_answer_accuracy or 0.0) >= targets.no_answer_accuracy
        and reranked.leaks == 0
        and results[False].leaks == 0
    )


async def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m solvestar_api.retrieval.evaluate")
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    args = parser.parse_args()
    dataset = Dataset.model_validate(yaml.safe_load(args.dataset.read_text()))

    async with build_services() as services:
        print(f"Minimum relevance: {services.settings.kb_min_relevance}\n")
        results = await evaluate(services.retriever, dataset)
    passed = report(results, dataset.targets)
    print("\nPASSED" if passed else "\nFAILED: below target")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
