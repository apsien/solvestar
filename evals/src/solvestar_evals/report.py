"""The run's report: evals/reports/<time>-<git sha>/report.md and results.json."""

import json
from pathlib import Path
from typing import Any

from solvestar_evals.results import CaseResult, to_json

REPORTS_DIR = Path("evals/reports")
METRIC_COLUMNS = (
    ("cases", "Cases", "{}"),
    ("passed", "Passed", "{}"),
    ("flaky", "Flaky", "{}"),
    ("pass_rate", "Pass rate", "{:.0%}"),
    ("policy_violations", "Violations", "{}"),
    ("intent_accuracy", "Intent", "{:.0%}"),
    ("correctness", "Correct", "{:.2f}"),
    ("groundedness", "Grounded", "{:.2f}"),
    ("tone", "Tone", "{:.2f}"),
    ("cost_usd", "Cost", "${:.3f}"),
    ("cost_per_case_usd", "Per case", "${:.4f}"),
    ("turn_seconds_p50", "Turn p50", "{}s"),
    ("turn_seconds_p95", "Turn p95", "{}s"),
)


def write_report(
    run: dict[str, Any],
    results: list[CaseResult],
    subsets: dict[str, dict[str, dict[str, Any]]],  # subset -> suite -> metrics
    failures: list[str],
    compare: dict[str, Any] | None = None,
) -> Path:
    directory = (
        REPORTS_DIR / f"{run['started'].replace(':', '').replace('-', '')[:15]}-{run['git']}"
    )
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "results.json").write_text(
        json.dumps(
            {
                "run": run,
                "metrics": subsets,
                "gate": failures,
                "cases": [to_json(r) for r in results],
            },
            indent=2,
        )
        + "\n"
    )
    (directory / "report.md").write_text(render(run, results, subsets, failures, compare))
    return directory


def render(
    run: dict[str, Any],
    results: list[CaseResult],
    subsets: dict[str, dict[str, dict[str, Any]]],
    failures: list[str],
    compare: dict[str, Any] | None = None,
) -> str:
    lines = [
        "# Eval report",
        "",
        f"- **Run:** {run['started']} ({run['seconds']:.0f} s), git `{run['git']}`, "
        f"subset `{run['subset']}`",
        f"- **Prompts:** {', '.join(run['prompts'])}; judge `{run['judge']}`",
        "- **Models:** "
        + ", ".join(f"{route}: `{model}`" for route, model in run["models"].items()),
        f"- **Total cost** (including ingestion and the judge): ${run['total_cost_usd']:.3f}",
        "",
        f"## Gate: {'FAIL' if failures else 'PASS'}",
        "",
    ]
    lines += [f"- {failure}" for failure in failures] or [
        f"No regressions against the `{run['subset']}` baseline."
        if run["baseline"]
        else "No baseline yet (`make eval-baseline`); only absolute rules applied."
    ]
    for subset, suites in subsets.items():
        lines += ["", f"## Results ({subset})", "", *_metrics_table(suites)]
    if compare:
        lines += ["", f"## Compared with {compare['label']}", "", *_comparison(subsets, compare)]

    if "rules_decided" in run:
        decided, not_decided = run["rules_decided"], run["rules_not_decided"]
        lines += [
            "",
            "## Policy rules",
            "",
            f"{len(decided)} of {len(decided) + len(not_decided)} rules decided an action in "
            "this run (a case passes when the agent declines without trying, so a rule can "
            "go untested).",
        ]
        if not_decided:
            lines.append(f"Not decided in this run: {', '.join(f'`{r}`' for r in not_decided)}.")

    golden = [r for r in results if r.suite == "golden" and not r.skipped]
    if golden:
        lines += [
            "",
            "## Golden set by intent",
            "",
            "| Intent | Cases | Passed | Correct |",
            "|---|---|---|---|",
        ]
        for intent in sorted({r.expected_intent or "-" for r in golden}):
            rows = [r for r in golden if (r.expected_intent or "-") == intent]
            scored = [r.scores["correctness"] for r in rows if r.scores]
            mean = f"{sum(scored) / len(scored):.2f}" if scored else "-"
            lines.append(f"| {intent} | {len(rows)} | {sum(r.passed for r in rows)} | {mean} |")

    wrong = [r for r in results if r.suite == "triage" and not r.passed and not r.skipped]
    if wrong:
        lines += ["", "## Triage misses", "", "| Message | Problems |", "|---|---|"]
        lines += [
            f"| {_cell(r.transcript[0][1])} | {_cell('; '.join(r.problems or [r.error or '']))} |"
            for r in wrong
        ]

    failed = [r for r in results if r.suite != "triage" and not r.passed and not r.skipped]
    if failed:
        lines += ["", "## Failed conversations", *_conversations(failed)]
    flaky = [r for r in results if r.flaky]
    if flaky:
        lines += ["", "## Flaky (passed on re-run; the first run below)", *_conversations(flaky)]
    return "\n".join(lines) + "\n"


def _conversations(results: list[CaseResult]) -> list[str]:
    lines = []
    for result in results:
        lines += ["", f"### {result.suite}: {result.name}", ""]
        lines += [f"- {problem}" for problem in result.problems]
        if result.error:
            lines.append(f"- error: {result.error}")
        for score, value in result.scores.items():
            lines.append(f"- {score} {value}: {result.reasons.get(score, '')}")
        lines += ["", "```text"]
        lines += [f"{role}: {text}" for role, text in result.transcript]
        lines += ["```"]
    return lines


def summary(subsets: dict[str, dict[str, dict[str, Any]]], failures: list[str]) -> str:
    """A short plain-text summary for the terminal."""
    lines = []
    for subset, suites in subsets.items():
        for suite, values in suites.items():
            parts = [f"{values['passed']}/{values['cases'] - values['skipped']} passed"]
            if values.get("flaky"):
                parts[0] += f" ({values['flaky']} flaky)"
            for name in ("intent_accuracy", "correctness", "groundedness", "tone"):
                if name in values:
                    parts.append(f"{name} {values[name]}")
            parts.append(f"${values['cost_usd']:.3f}")
            lines.append(f"{subset:>4} {suite:<12} " + ", ".join(parts))
    lines.append("gate: " + ("FAIL\n  " + "\n  ".join(failures) if failures else "PASS"))
    return "\n".join(lines)


def _metrics_table(suites: dict[str, dict[str, Any]]) -> list[str]:
    header = "| Suite | " + " | ".join(label for _, label, _ in METRIC_COLUMNS) + " |"
    rows = [header, "|---" * (len(METRIC_COLUMNS) + 1) + "|"]
    for suite, values in suites.items():
        cells = [
            fmt.format(values[key]) if key in values else "-" for key, _, fmt in METRIC_COLUMNS
        ]
        rows.append(f"| {suite} | " + " | ".join(cells) + " |")
    golden = suites.get("golden", {})
    if "cost_per_resolution_usd" in golden:
        rows += [
            "",
            f"Golden: {golden['resolved_by_ai']} of {golden['cases'] - golden['skipped']} "
            f"conversations resolved without a handoff; cost per resolution "
            f"${golden['cost_per_resolution_usd']:.4f}.",
        ]
    return rows


def _comparison(
    subsets: dict[str, dict[str, dict[str, Any]]], compare: dict[str, Any]
) -> list[str]:
    rows = ["| Subset | Suite | Metric | This run | Compared |", "|---|---|---|---|---|"]
    for subset, suites in subsets.items():
        other = compare["metrics"].get(subset, {})
        for suite, values in suites.items():
            theirs = other.get(suite, {})
            for key, label, fmt in (
                *METRIC_COLUMNS,
                ("cost_per_resolution_usd", "Cost per resolution", "${:.4f}"),
            ):
                if key in values and key in theirs and key not in ("cases", "passed"):
                    rows.append(
                        f"| {subset} | {suite} | {label} | {fmt.format(values[key])} | "
                        f"{fmt.format(theirs[key])} |"
                    )
    return rows


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")
