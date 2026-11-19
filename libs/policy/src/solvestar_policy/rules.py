"""Tenant policies and their evaluation (DESIGN.md §8, ADR-005).

A policy is versioned YAML: rules that `deny` an action or `require_approval` when all of
their conditions hold, and a default outcome per action. Any `deny` wins, then any
`require_approval`, then the default. Evaluation is pure: the same facts always give the
same decision.

A rule whose conditions hold except for facts not known for this order (for example the
days since delivery of an undelivered order) can't be checked; it requires approval.
"""

from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, model_validator

from solvestar_policy.facts import ACTION_FACTS, ACTIONS, ENUMS, FACTS, LEVELS, Facts, Value

Outcome = Literal["allow", "require_approval", "deny"]
Operator = Literal["eq", "ne", "lt", "lte", "gt", "gte", "in", "not_in"]

PRECEDENCE: tuple[Outcome, ...] = ("deny", "require_approval")
ORDERED: tuple[Operator, ...] = ("lt", "lte", "gt", "gte")
OPERATORS = {
    "level": ("eq", "ne", *ORDERED, "in", "not_in"),
    "number": ("eq", "ne", *ORDERED),
    "bool": ("eq", "ne"),
    "enum": ("eq", "ne", "in", "not_in"),
}


class Rule(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    action: str
    when: dict[str, dict[Operator, Any]]
    outcome: Literal["require_approval", "deny"]
    reason: str  # shown to the agent, which explains it to the customer

    @model_validator(mode="after")
    def _check(self) -> "Rule":
        if self.action not in ACTIONS:
            raise ValueError(f"rule {self.id}: unknown action {self.action!r}")
        if not self.when:
            raise ValueError(f"rule {self.id}: no conditions")
        for fact, conditions in self.when.items():
            if fact not in ACTION_FACTS[self.action]:
                raise ValueError(f"rule {self.id}: {self.action} has no fact {fact!r}")
            if not conditions:
                raise ValueError(f"rule {self.id}: no condition on {fact}")
            for op, value in conditions.items():
                _check_condition(self.id, fact, op, value)
        return self


class Policy(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    version: int
    rules: list[Rule]
    defaults: dict[str, Outcome]

    @model_validator(mode="after")
    def _check(self) -> "Policy":
        ids = [rule.id for rule in self.rules]
        duplicates = sorted({i for i in ids if ids.count(i) > 1})
        if duplicates:
            raise ValueError(f"duplicate rule ids: {duplicates}")
        unknown = sorted(set(self.defaults) - set(ACTIONS))
        if unknown:
            raise ValueError(f"defaults for unknown actions: {unknown}")
        missing = [action for action in ACTIONS if action not in self.defaults]
        if missing:
            raise ValueError(f"no default for: {missing}")
        return self


class PolicyDecision(BaseModel):
    model_config = ConfigDict(frozen=True)

    outcome: Outcome
    rule_ids: list[str]  # the rules that decided it, for the audit record
    reason: str
    policy_version: int


def load_policy(path: Path) -> Policy:
    return Policy.model_validate(yaml.safe_load(path.read_text()))


def evaluate(policy: Policy, action: str, facts: Facts) -> PolicyDecision:
    if action not in policy.defaults:
        return PolicyDecision(
            outcome="deny",
            rule_ids=[],
            reason=f"{action} is not an action this policy allows.",
            policy_version=policy.version,
        )
    fired: dict[Outcome, list[tuple[str, str]]] = {"deny": [], "require_approval": []}
    for rule in policy.rules:
        if rule.action != action:
            continue
        matched, unknown = _match(rule, facts)
        if matched and not unknown:
            fired[rule.outcome].append((rule.id, rule.reason))
        elif matched:
            reason = f"Couldn't check {', '.join(unknown)}. {rule.reason}"
            fired["require_approval"].append((rule.id, reason))
    for outcome in PRECEDENCE:
        if fired[outcome]:
            return PolicyDecision(
                outcome=outcome,
                rule_ids=[rule_id for rule_id, _ in fired[outcome]],
                reason=" ".join(reason for _, reason in fired[outcome]),
                policy_version=policy.version,
            )
    return PolicyDecision(
        outcome=policy.defaults[action],
        rule_ids=[],
        reason="No rule applies; the policy's default for this action.",
        policy_version=policy.version,
    )


def _match(rule: Rule, facts: Facts) -> tuple[bool, list[str]]:
    """Whether every known condition holds, and the facts that aren't known. A missing
    fact is a bug in the caller, not an unknown value."""
    unknown = []
    for fact, conditions in rule.when.items():
        if fact not in facts:
            raise KeyError(f"No fact {fact!r} for rule {rule.id}")
        value = facts[fact]
        if value is None:
            unknown.append(fact)
            continue
        if not all(_holds(fact, op, value, expected) for op, expected in conditions.items()):
            return False, []
    return True, unknown


def _holds(fact: str, op: Operator, value: Value, expected: Any) -> bool:
    if FACTS[fact] == "level":
        value = LEVELS.index(str(value))
        expected = (
            [LEVELS.index(e) for e in expected]
            if isinstance(expected, list)
            else LEVELS.index(expected)
        )
    elif FACTS[fact] == "number":
        value, expected = Decimal(str(value)), Decimal(str(expected))
    match op:
        case "eq":
            return bool(value == expected)
        case "ne":
            return bool(value != expected)
        case "lt":
            return bool(value < expected)
        case "lte":
            return bool(value <= expected)
        case "gt":
            return bool(value > expected)
        case "gte":
            return bool(value >= expected)
        case "in":
            return value in expected
        case "not_in":
            return value not in expected


def _check_condition(rule_id: str, fact: str, op: str, value: Any) -> None:
    kind = FACTS[fact]
    where = f"rule {rule_id}: {fact} {op}"
    if op not in OPERATORS[kind]:
        raise ValueError(f"{where}: {op} doesn't apply to a {kind} fact")
    values = value if op in ("in", "not_in") else [value]
    if op in ("in", "not_in") and (not isinstance(value, list) or not value):
        raise ValueError(f"{where}: expects a non-empty list")
    for v in values:
        if kind == "level" and v not in LEVELS:
            raise ValueError(f"{where}: {v!r} is not one of {list(LEVELS)}")
        if kind == "enum" and v not in ENUMS[fact]:
            raise ValueError(f"{where}: {v!r} is not one of {list(ENUMS[fact])}")
        if kind == "bool" and not isinstance(v, bool):
            raise ValueError(f"{where}: expects true or false")
        if kind == "number" and (isinstance(v, bool) or not isinstance(v, int | float)):
            raise ValueError(f"{where}: expects a number")
