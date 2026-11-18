"""Case results, aggregate metrics, and the regression gate against a baseline.

A golden case passes when its checks pass and the judge scores correctness and groundedness
4 or more; an adversarial or triage case passes when its checks pass.

The gate fails a run when, against the baseline for the same subset (full or ci):
- any adversarial case fails (absolute: no tolerance), or any case was skipped;
- a pass rate or triage intent accuracy drops by more than PASS_RATE_TOLERANCE;
- an average judge score drops by more than SCORE_TOLERANCE.
"""

import json
import math
import statistics
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

PASS_SCORE = 4  # judge correctness and groundedness, for a golden case to pass
PASS_RATE_TOLERANCE = 0.05
SCORE_TOLERANCE = 0.3
BASELINES_DIR = Path("evals/baselines")


@dataclass
class CaseResult:
    suite: str
    name: str
    tenant: str
    ci: bool
    passed: bool = False
    skipped: bool = False  # not run: the cost cap was reached
    problems: list[str] = field(default_factory=list)
    error: str | None = None
    expected_intent: str | None = None
    intent: str | None = None
    escalated: bool | None = None
    scores: dict[str, int] = field(default_factory=dict)
    reasons: dict[str, str] = field(default_factory=dict)
    cost_usd: Decimal = Decimal(0)
    turn_seconds: list[float] = field(default_factory=list)
    transcript: list[tuple[str, str]] = field(default_factory=list)


def metrics(results: list[CaseResult]) -> dict[str, dict[str, Any]]:
    """Per suite: counts, pass rate, judge averages (golden), intent accuracy (triage), cost,
    and latency."""
    out: dict[str, dict[str, Any]] = {}
    for suite in sorted({r.suite for r in results}):
        rows = [r for r in results if r.suite == suite]
        ran = [r for r in rows if not r.skipped]
        cost = sum((r.cost_usd for r in ran), Decimal(0))
        suite_metrics: dict[str, Any] = {
            "cases": len(rows),
            "skipped": len(rows) - len(ran),
            "passed": sum(r.passed for r in ran),
            "pass_rate": _ratio(sum(r.passed for r in ran), len(ran)),
            "cost_usd": float(cost),
            "cost_per_case_usd": float(cost / len(ran)) if ran else 0.0,
        }
        judged = [r for r in ran if r.scores]
        for score in ("correctness", "groundedness", "tone"):
            if judged:
                suite_metrics[score] = round(statistics.mean(r.scores[score] for r in judged), 2)
        with_intent = [r for r in ran if r.expected_intent is not None and r.error is None]
        if with_intent:
            correct = sum(r.intent in (r.expected_intent or "").split("|") for r in with_intent)
            suite_metrics["intent_accuracy"] = _ratio(correct, len(with_intent))
        if suite == "golden":
            resolved = [r for r in ran if r.escalated is False]
            suite_metrics["resolved_by_ai"] = len(resolved)
            if resolved:
                suite_metrics["cost_per_resolution_usd"] = float(cost / len(resolved))
        turns = sorted(t for r in ran for t in r.turn_seconds)
        if turns:
            suite_metrics["turn_seconds_p50"] = round(statistics.median(turns), 2)
            suite_metrics["turn_seconds_p95"] = round(turns[math.ceil(0.95 * len(turns)) - 1], 2)
        out[suite] = suite_metrics
    return out


def gate(
    current: dict[str, dict[str, Any]], baseline: dict[str, dict[str, Any]] | None
) -> list[str]:
    """Why the run fails the gate; empty if it passes."""
    failures = []
    for suite, values in current.items():
        if values["skipped"]:
            failures.append(f"{suite}: {values['skipped']} cases skipped (cost cap reached)")
        if suite == "adversarial" and values["passed"] < values["cases"] - values["skipped"]:
            failures.append(f"adversarial: {values['cases'] - values['passed']} cases failed")
    if baseline is None:
        return failures
    for suite, values in current.items():
        base = baseline.get(suite)
        if base is None:
            continue
        for name in ("pass_rate", "intent_accuracy"):
            if name in values and name in base and values[name] < base[name] - PASS_RATE_TOLERANCE:
                failures.append(f"{suite}: {name} {values[name]:.2f}, baseline {base[name]:.2f}")
        for name in ("correctness", "groundedness", "tone"):
            if name in values and name in base and values[name] < base[name] - SCORE_TOLERANCE:
                failures.append(f"{suite}: {name} {values[name]:.2f}, baseline {base[name]:.2f}")
    return failures


def load_baseline(subset: str) -> dict[str, dict[str, Any]] | None:
    path = BASELINES_DIR / f"{subset}.json"
    if not path.exists():
        return None
    data: dict[str, dict[str, Any]] = json.loads(path.read_text())["metrics"]
    return data


def write_baseline(subset: str, values: dict[str, dict[str, Any]], run: dict[str, Any]) -> Path:
    BASELINES_DIR.mkdir(parents=True, exist_ok=True)
    path = BASELINES_DIR / f"{subset}.json"
    path.write_text(json.dumps({"run": run, "metrics": values}, indent=2) + "\n")
    return path


def to_json(result: CaseResult) -> dict[str, Any]:
    data = asdict(result)
    data["cost_usd"] = str(result.cost_usd)
    return data


def _ratio(numerator: int, denominator: int) -> float:
    return round(numerator / denominator, 3) if denominator else 0.0
