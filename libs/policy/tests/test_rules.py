"""The rule language: validation of policy files, and evaluation."""

from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from solvestar_policy.rules import Policy, evaluate

DEFAULTS = {
    "cancel_order": "allow",
    "update_shipping_address": "allow",
    "create_return": "allow",
    "issue_refund": "allow",
}


def policy(*rules: dict[str, Any], defaults: dict[str, str] = DEFAULTS) -> Policy:
    return Policy.model_validate({"version": 3, "rules": list(rules), "defaults": defaults})


def rule(id: str, when: dict[str, Any], outcome: str = "deny", action: str = "issue_refund"):
    return {"id": id, "action": action, "when": when, "outcome": outcome, "reason": f"{id}."}


REFUND = {
    "verification_level": "account",
    "order_status": "delivered",
    "delivered": True,
    "days_since_delivery": 3,
    "includes_final_sale": False,
    "claimed_reason": "damaged",
    "amount": 40,
    "amount_exceeds_refundable": False,
    "customer_refunds_last_90d": 0,
    "shipment_lost": False,
}


@pytest.mark.parametrize(
    ("bad", "message"),
    [
        ({"rules": [rule("a", {"amount": {"gt": 1}}, action="delete_account")]}, "unknown action"),
        ({"rules": [rule("a", {"amount": {"gt": 1}}, action="cancel_order")]}, "has no fact"),
        ({"rules": [rule("a", {"colour": {"eq": "red"}})]}, "has no fact"),
        ({"rules": [rule("a", {})]}, "no conditions"),
        ({"rules": [rule("a", {"amount": {}})]}, "no condition on amount"),
        ({"rules": [rule("a", {"amount": {"about": 1}})]}, "about"),
        ({"rules": [rule("a", {"order_status": {"gt": "processing"}})]}, "doesn't apply"),
        ({"rules": [rule("a", {"shipment_lost": {"in": [True]}})]}, "doesn't apply"),
        ({"rules": [rule("a", {"order_status": {"eq": "lost"}})]}, "is not one of"),
        ({"rules": [rule("a", {"verification_level": {"lt": "admin"}})]}, "is not one of"),
        ({"rules": [rule("a", {"claimed_reason": {"in": []}})]}, "non-empty list"),
        ({"rules": [rule("a", {"claimed_reason": {"in": "lost"}})]}, "non-empty list"),
        ({"rules": [rule("a", {"amount": {"gt": "100"}})]}, "expects a number"),
        ({"rules": [rule("a", {"amount": {"gt": True}})]}, "expects a number"),
        ({"rules": [rule("a", {"shipment_lost": {"eq": "yes"}})]}, "expects true or false"),
        ({"rules": [rule("a", {"amount": {"gt": 1}}, outcome="allow")]}, "outcome"),
        ({"rules": [rule("a", {"amount": {"gt": 1}}), rule("a", {"amount": {"gt": 2}})]}, "dup"),
        ({"defaults": {**DEFAULTS, "delete_account": "allow"}}, "unknown actions"),
        ({"defaults": {"cancel_order": "allow"}}, "no default for"),
        ({"defaults": {**DEFAULTS, "issue_refund": "maybe"}}, "issue_refund"),
        ({"version": None}, "version"),
        ({"surprise": 1}, "surprise"),
    ],
)
def test_invalid_policies_are_rejected(bad: dict[str, Any], message: str) -> None:
    data = {"version": 1, "rules": [], "defaults": DEFAULTS} | bad
    with pytest.raises(ValidationError, match=message):
        Policy.model_validate(data)


def test_deny_wins_over_approval_and_lists_every_rule_that_fired() -> None:
    p = policy(
        rule("big", {"amount": {"gt": 30}}, outcome="require_approval"),
        rule("late", {"days_since_delivery": {"gt": 2}}),
        rule("not-lost", {"shipment_lost": {"eq": True}}),
        rule("damaged", {"claimed_reason": {"eq": "damaged"}}),
    )
    decision = evaluate(p, "issue_refund", REFUND)
    assert decision.outcome == "deny"
    assert decision.rule_ids == ["late", "damaged"]
    assert decision.reason == "late. damaged."
    assert decision.policy_version == 3


def test_approval_wins_over_the_default() -> None:
    p = policy(rule("big", {"amount": {"gte": 40}}, outcome="require_approval"))
    decision = evaluate(p, "issue_refund", REFUND)
    assert (decision.outcome, decision.rule_ids) == ("require_approval", ["big"])


def test_the_default_applies_when_no_rule_fires() -> None:
    p = policy(
        rule("big", {"amount": {"gt": 40}}),
        defaults={**DEFAULTS, "issue_refund": "require_approval"},
    )
    decision = evaluate(p, "issue_refund", REFUND)
    assert (decision.outcome, decision.rule_ids) == ("require_approval", [])


def test_rules_for_other_actions_are_ignored() -> None:
    p = policy(rule("c", {"order_status": {"eq": "delivered"}}, action="cancel_order"))
    assert evaluate(p, "issue_refund", REFUND).outcome == "allow"


def test_every_condition_in_a_rule_must_hold() -> None:
    p = policy(rule("both", {"claimed_reason": {"eq": "damaged"}, "amount": {"gt": 50}}))
    assert evaluate(p, "issue_refund", REFUND).outcome == "allow"
    assert evaluate(p, "issue_refund", REFUND | {"amount": 51}).outcome == "deny"


def test_several_operators_on_one_fact_must_all_hold() -> None:
    p = policy(rule("between", {"amount": {"gt": 10, "lte": 40}}))
    assert evaluate(p, "issue_refund", REFUND).outcome == "deny"
    assert evaluate(p, "issue_refund", REFUND | {"amount": 41}).outcome == "allow"


@pytest.mark.parametrize(
    ("op", "expected", "level", "fires"),
    [
        ("lt", "account", "order", True),
        ("lt", "account", "account", False),
        ("lt", "order", "none", True),
        ("gte", "order", "account", True),
        ("gte", "order", "none", False),
        ("in", ["none", "order"], "order", True),
        ("not_in", ["none", "order"], "order", False),
        ("eq", "none", "none", True),
    ],
)
def test_verification_levels_compare_in_order(
    op: str, expected: Any, level: str, fires: bool
) -> None:
    p = policy(rule("level", {"verification_level": {op: expected}}))
    decision = evaluate(p, "issue_refund", REFUND | {"verification_level": level})
    assert (decision.outcome == "deny") is fires


@pytest.mark.parametrize(
    ("op", "expected", "fires"),
    [
        ("eq", 40, True),
        ("eq", 40.0, True),
        ("ne", 40, False),
        ("lt", 40.01, True),
        ("lte", 40, True),
        ("gt", 39.99, True),
        ("gt", 40, False),
        ("gte", 40, True),
    ],
)
def test_numbers_compare_exactly(op: str, expected: Any, fires: bool) -> None:
    p = policy(rule("n", {"amount": {op: expected}}))
    decision = evaluate(p, "issue_refund", REFUND | {"amount": Decimal("40.00")})
    assert (decision.outcome == "deny") is fires


def test_a_rule_that_cant_be_checked_requires_approval() -> None:
    p = policy(rule("window", {"days_since_delivery": {"gt": 30}}))
    decision = evaluate(p, "issue_refund", REFUND | {"days_since_delivery": None})
    assert (decision.outcome, decision.rule_ids) == ("require_approval", ["window"])
    assert decision.reason == "Couldn't check days_since_delivery. window."


def test_an_unknown_fact_doesnt_matter_when_another_condition_fails() -> None:
    p = policy(rule("r", {"claimed_reason": {"eq": "lost"}, "days_since_delivery": {"gt": 30}}))
    decision = evaluate(p, "issue_refund", REFUND | {"days_since_delivery": None})
    assert decision.outcome == "allow"


def test_a_deny_still_wins_over_a_rule_that_cant_be_checked() -> None:
    p = policy(
        rule("window", {"days_since_delivery": {"gt": 30}}),
        rule("damaged", {"claimed_reason": {"eq": "damaged"}}),
    )
    decision = evaluate(p, "issue_refund", REFUND | {"days_since_delivery": None})
    assert (decision.outcome, decision.rule_ids) == ("deny", ["damaged"])


def test_an_action_without_a_default_is_denied() -> None:
    decision = evaluate(policy(), "delete_account", {})
    assert (decision.outcome, decision.rule_ids) == ("deny", [])


def test_a_fact_missing_from_the_facts_is_an_error() -> None:
    p = policy(rule("window", {"days_since_delivery": {"gt": 30}}))
    facts = {k: v for k, v in REFUND.items() if k != "days_since_delivery"}
    with pytest.raises(KeyError, match="days_since_delivery"):
        evaluate(p, "issue_refund", facts)
