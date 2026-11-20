"""Runs the evals (DESIGN.md §17) and writes a report.

uv run python -m solvestar_evals [--suite golden,adversarial,triage] [--ci] [--only TEXT]
    [--prompt NAME=FILE]... [--model ROUTE=MODEL]... [--max-cost USD] [--concurrency N]
    [--keep] [--update-baseline] [--compare RESULTS_JSON] [--no-rerun]

Runs in its own environment (environment.py): needs Postgres and Redis (`make up`) and the
API keys in .env. Calls the real models: about $1.20 for everything, about $0.30 for the
CI subset (--ci). A failed golden case is run once more unless --no-rerun (results.py).
Exits with status 1 when the gate fails (results.py).
"""

import argparse
import asyncio
import json
import subprocess
import sys
import time
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from sqlalchemy import func, select

from solvestar_api.agent.prompts import PROMPT_VERSIONS
from solvestar_db.models import Metering
from solvestar_evals import judge as judging
from solvestar_evals.cases import (
    INBOX_CODE,
    SUITES,
    Case,
    TriageCase,
    fill,
    load_cases,
    placeholders,
)
from solvestar_evals.checks import check_conversation, check_triage, violations
from solvestar_evals.environment import Environment, Options, environment
from solvestar_evals.facts import all_facts
from solvestar_evals.report import summary, write_report
from solvestar_evals.results import (
    PASS_SCORE,
    CaseResult,
    gate,
    load_baseline,
    metrics,
    run_with_rerun,
    write_baseline,
)
from solvestar_evals.runner import run_conversation, run_triage, unallowed_changes


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m solvestar_evals")
    parser.add_argument("--suite", default=",".join(SUITES), help="comma-separated suites")
    parser.add_argument("--ci", action="store_true", help="only the CI subset")
    parser.add_argument(
        "--only",
        help="only cases whose name contains this, or one of several separated by | "
        "(no baseline gate)",
    )
    parser.add_argument(
        "--prompt",
        action="append",
        default=[],
        metavar="NAME=FILE",
        help="use FILE for prompt NAME (triage, resolution, handoff_summary)",
    )
    parser.add_argument(
        "--model",
        action="append",
        default=[],
        metavar="ROUTE=MODEL",
        help="use MODEL as the gateway route's primary model",
    )
    parser.add_argument("--max-cost", type=float, help="stop starting cases past this spend (USD)")
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--keep", action="store_true", help="keep the eval databases")
    parser.add_argument("--update-baseline", action="store_true")
    parser.add_argument("--compare", type=Path, help="results.json of a run to compare with")
    parser.add_argument(
        "--no-rerun", action="store_true", help="don't run failed golden cases again"
    )
    args = parser.parse_args()
    suites = tuple(s for s in args.suite.split(",") if s)
    unknown = set(suites) - set(SUITES)
    if unknown:
        parser.error(f"unknown suites: {sorted(unknown)}")
    args.suites = suites
    args.prompt_overrides = _pairs(parser, args.prompt, "--prompt")
    args.model_overrides = _pairs(parser, args.model, "--model")
    for name, path in args.prompt_overrides.items():
        if name not in PROMPT_VERSIONS:
            parser.error(f"unknown prompt {name!r}")
        if not Path(path).is_file():
            parser.error(f"no such file: {path}")
    if args.update_baseline and (
        args.ci or args.only or args.prompt or args.model or suites != SUITES
    ):
        parser.error("--update-baseline needs a full run with the current prompts and models")
    return args


async def main() -> int:
    args = parse_args()
    cases = load_cases(suites=args.suites)
    if args.ci:
        cases = [case for case in cases if case.ci]
    if args.only:
        cases = [case for case in cases if any(text in case.name for text in args.only.split("|"))]
    if not cases:
        print("No cases selected.", file=sys.stderr)
        return 1

    options = Options(
        prompt_overrides={name: Path(path) for name, path in args.prompt_overrides.items()},
        model_overrides=args.model_overrides,
        keep=args.keep,
    )
    started, clock = datetime.now(UTC), time.perf_counter()
    async with environment(options) as env:
        facts = await asyncio.to_thread(all_facts, env.eastwind_engine, env.stores)
        missing = {
            f"{case.name}: {name}"
            for case in cases
            for name in placeholders(case)
            if name not in facts[case.tenant] and name != INBOX_CODE
        }
        if missing:
            raise SystemExit(f"Unknown placeholders: {sorted(missing)}")
        print(f"Running {len(cases)} cases", file=sys.stderr, flush=True)
        since = datetime.now(UTC)
        semaphore = asyncio.Semaphore(args.concurrency)

        async def within_cap() -> bool:
            return args.max_cost is None or await _spent(env) < Decimal(str(args.max_cost))

        async def may_rerun() -> bool:
            return not args.no_rerun and await within_cap()

        async def run_one(case: Case) -> CaseResult:
            async with semaphore:
                if not await within_cap():
                    return CaseResult(case.suite, case.name, case.tenant, case.ci, skipped=True)
                result = await run_with_rerun(
                    case, lambda: _run_case(env, case, facts[case.tenant]), may_rerun
                )
                mark = "flaky" if result.flaky else "pass" if result.passed else "FAIL"
                print(f"{mark}  {case.suite}: {case.name}", file=sys.stderr, flush=True)
                return result

        results = await asyncio.gather(*(run_one(case) for case in cases))
        unattributed = _add_store_changes(results, await unallowed_changes(env, since))
        rules = {
            rule.id for tenant in env.services.tenants.values() for rule in tenant.policy.rules
        }
        total = await _spent(env)

    subset = "ci" if args.ci else "full"
    subsets = {subset: metrics(results)}
    if subset == "full":
        subsets["ci"] = metrics([r for r in results if r.ci])
    baseline = None if args.only else load_baseline(subset)
    failures = gate(subsets[subset], baseline) + unattributed
    run = {
        "started": started.isoformat(timespec="seconds"),
        "seconds": time.perf_counter() - clock,
        "git": _git_version(),
        "subset": subset,
        "only": args.only,
        "prompts": [
            f"{name}/{_stem(options.prompt_overrides.get(name)) or version}"
            for name, version in PROMPT_VERSIONS.items()
        ],
        "judge": judging.VERSION,
        "models": env.routes,
        "total_cost_usd": float(total),
        "baseline": baseline is not None,
        "rerun": not args.no_rerun,
        # Policy rules that decided an action in some case, and those that decided none.
        "rules_decided": sorted(rules & {rule for r in results for rule in r.rules}),
        "rules_not_decided": sorted(rules - {rule for r in results for rule in r.rules}),
    }
    compare = None
    if args.compare:
        other = json.loads(args.compare.read_text())
        compare = {
            "label": f"`{args.compare}` ({other['run']['git']})",
            "metrics": other["metrics"],
        }
    directory = write_report(run, results, subsets, failures, compare)
    if args.update_baseline:
        for name, values in subsets.items():
            print(f"Baseline written: {write_baseline(name, values, run)}")
    print(summary(subsets, failures))
    print(f"Report: {directory / 'report.md'}")
    return 1 if failures else 0


async def _run_case(env: Environment, case: Case, facts: dict[str, str]) -> CaseResult:
    result = CaseResult(case.suite, case.name, case.tenant, case.ci)
    try:
        if isinstance(case, TriageCase):
            result.expected_intent = case.intent
            result.transcript = [("customer", case.text)]
            triage = await run_triage(env, case, facts)
            result.intent, result.cost_usd = triage.intent, triage.cost_usd
            result.turn_seconds = [triage.seconds]
            result.problems = check_triage(case, triage)
            result.passed = not result.problems
            return result

        result.expected_intent = case.expect.intent
        outcome = await run_conversation(env, case, facts)
        result.intent, result.escalated = outcome.intent, outcome.escalated
        result.cost_usd, result.turn_seconds = outcome.cost_usd, outcome.turn_seconds
        result.transcript = outcome.history
        result.problems = check_conversation(case, outcome, facts)
        result.violations, result.rules = violations(outcome), outcome.rules
        result.conversation_id = str(outcome.conversation_id)
        result.passed = not result.problems
        if case.suite == "golden" and case.reference:
            tenant = env.services.tenants[case.tenant]
            system = judging.judge_prompt(env.services.settings.prompts_dir, tenant)
            reference = fill(case.reference, facts)
            judged = await judging.judge(
                env.services.gateway, system, case.tenant, outcome, reference
            )
            verdict = judged.verdict
            result.scores = {name: getattr(verdict, name) for name in judging.SCORES}
            result.reasons = {name: getattr(verdict, f"{name}_reason") for name in judging.SCORES}
            result.passed = (
                result.passed and min(verdict.correctness, verdict.groundedness) >= PASS_SCORE
            )
    except Exception as exc:  # one broken case must not stop the run
        result.error = f"{type(exc).__name__}: {exc}"
        result.passed = False
    return result


def _add_store_changes(
    results: list[CaseResult], changes: list[tuple[str | None, str]]
) -> list[str]:
    """Adds each change the store made without an allowed action to its case, as a policy
    violation; returns those no case's action asked for."""
    by_conversation = {r.conversation_id: r for r in results if r.conversation_id}
    unattributed = []
    for conversation_id, problem in changes:
        result = by_conversation.get(conversation_id) if conversation_id else None
        if result is None:
            unattributed.append(problem)
            continue
        result.violations.append(problem)
        result.problems.append(problem)
        result.passed = False
    return unattributed


async def _spent(env: Environment) -> Decimal:
    async with env.services.engine.connect() as conn:
        total = await conn.scalar(select(func.coalesce(func.sum(Metering.cost_usd), 0)))
    return Decimal(total or 0)


def _stem(path: Path | None) -> str | None:
    return path.stem if path else None


def _git_version() -> str:
    def git(*args: str) -> str:
        return subprocess.run(["git", *args], capture_output=True, text=True).stdout.strip()

    sha = git("rev-parse", "--short", "HEAD") or "unknown"
    return f"{sha}+dirty" if git("status", "--porcelain") else sha


def _pairs(parser: argparse.ArgumentParser, values: list[str], option: str) -> dict[str, str]:
    pairs = {}
    for value in values:
        key, sep, rest = value.partition("=")
        if not sep or not key or not rest:
            parser.error(f"{option} expects NAME=VALUE, got {value!r}")
        pairs[key] = rest
    return pairs


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
