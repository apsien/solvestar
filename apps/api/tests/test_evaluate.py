"""The retrieval test set and its scoring."""

import uuid
from pathlib import Path

import yaml
from kb_fakes import load_articles

from solvestar_api.retrieval.evaluate import Dataset, Question, Scores, TenantSet, score
from solvestar_api.retrieval.search import SearchHit, SearchResult

DATASET = Path(__file__).parents[3] / "evals" / "datasets" / "retrieval" / "eastwind.yaml"
TENANT = TenantSet(url_prefix="https://help.a.example/", questions=[])


def test_dataset_refers_to_real_articles() -> None:
    dataset = Dataset.model_validate(yaml.safe_load(DATASET.read_text()))

    stores = {"eastwind-outdoor": "outdoor", "eastwind-home": "home"}
    for tenant_id, tenant in dataset.tenants.items():
        known = {article.id for article in load_articles(stores[tenant_id])}
        expected = {article for question in tenant.questions for article in question.expect}
        assert expected <= known, expected - known
        assert sum(not question.expect for question in tenant.questions) >= 5


def _result(*article_ids: str, url: str = "https://help.a.example/x") -> SearchResult:
    hits = [
        SearchHit(uuid.uuid4(), article_id, "T", url, "T", "text", 0.9)
        for article_id in article_ids
    ]
    return SearchResult(hits=hits, kb_version=1, best_score=0.9 if hits else 0.1)


def test_scoring() -> None:
    scores = Scores()

    score(scores, TENANT, Question(q="a", expect=["b"]), _result("x", "b"), rerank=True)
    score(scores, TENANT, Question(q="c", expect=["d"]), _result("x"), rerank=True)
    score(scores, TENANT, Question(q="e", expect=[]), _result(), rerank=True)
    score(scores, TENANT, Question(q="f", expect=[]), _result("x"), rerank=True)
    score(
        scores, TENANT, Question(q="g", expect=["x"]), _result("x", url="https://b/"), rerank=True
    )

    assert (scores.recall, scores.mrr) == (2 / 3, (0.5 + 0 + 1) / 3)
    assert scores.no_answer_accuracy == 0.5
    assert scores.leaks == 1
    assert len(scores.misses) == 2
