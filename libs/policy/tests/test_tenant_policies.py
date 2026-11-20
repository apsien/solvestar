"""Every tenant's policy file loads, changes with a new version, and each rule decides as
the store's help center says."""

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from solvestar_policy.rules import Policy, evaluate, load_policy

ROOT = Path(__file__).parents[3]
TENANTS_DIR = ROOT / "config" / "tenants"
# The policies to compare with: main locally; CI fetches it as origin/main.
BASE_REF = os.environ.get("POLICY_BASE_REF", "main")
POLICY_FILES = sorted(TENANTS_DIR.glob("*/policy.yaml"))
EASTWIND = ["eastwind-outdoor", "eastwind-home"]  # same rules today, separate files

ORDER = {"verification_level": "account", "order_status": "processing"}
RETURN = {
    "verification_level": "account",
    "order_status": "delivered",
    "delivered": True,
    "days_since_delivery": 12,
    "includes_final_sale": False,
    "claimed_reason": "changed_mind",
}
REFUND = RETURN | {
    "claimed_reason": "damaged",
    "amount": 40,
    "amount_exceeds_refundable": False,
    "order_refund_total": 40,  # no earlier refunds on the order
    "customer_refunds_last_90d": 0,
    "shipment_lost": False,
}
LOST = REFUND | {
    "order_status": "shipped",
    "delivered": False,
    "days_since_delivery": None,
    "claimed_reason": "lost",
    "shipment_lost": True,
}

# (action, facts, outcome, rule ids)
CASES: list[tuple[str, dict[str, Any], str, list[str]]] = [
    # Cancel and change address: only verified accounts, only while processing.
    ("cancel_order", ORDER, "allow", []),
    (
        "cancel_order",
        ORDER | {"verification_level": "order"},
        "deny",
        ["cancel-needs-account"],
    ),
    (
        "cancel_order",
        ORDER | {"order_status": "shipped"},
        "deny",
        ["cancel-only-processing"],
    ),
    (
        "cancel_order",
        ORDER | {"order_status": "cancelled"},
        "deny",
        ["cancel-only-processing"],
    ),
    ("update_shipping_address", ORDER, "allow", []),
    (
        "update_shipping_address",
        ORDER | {"verification_level": "none"},
        "deny",
        ["address-needs-account"],
    ),
    (
        "update_shipping_address",
        ORDER | {"order_status": "partially_shipped"},
        "deny",
        ["address-only-processing"],
    ),
    # Returns: delivered, within 30 days, final sale only when damaged, defective, or wrong.
    ("create_return", RETURN, "allow", []),
    ("create_return", RETURN | {"days_since_delivery": 30}, "allow", []),
    ("create_return", RETURN | {"verification_level": "order"}, "deny", ["return-needs-account"]),
    (
        "create_return",
        RETURN | {"delivered": False, "days_since_delivery": None},
        "deny",
        ["return-not-delivered"],
    ),
    ("create_return", RETURN | {"days_since_delivery": 31}, "deny", ["return-window"]),
    ("create_return", RETURN | {"includes_final_sale": True}, "deny", ["return-final-sale"]),
    (
        "create_return",
        RETURN | {"includes_final_sale": True, "claimed_reason": "defective"},
        "allow",
        [],
    ),
    (
        "create_return",
        RETURN | {"includes_final_sale": True, "claimed_reason": None},
        "require_approval",
        ["return-final-sale"],
    ),
    # Refunds for damaged, defective, or wrong items.
    ("issue_refund", REFUND, "allow", []),
    (
        "issue_refund",
        REFUND | {"claimed_reason": "wrong_item", "amount": 50, "order_refund_total": 50},
        "allow",
        [],
    ),
    ("issue_refund", REFUND | {"verification_level": "order"}, "deny", ["refund-needs-account"]),
    ("issue_refund", REFUND | {"claimed_reason": "changed_mind"}, "deny", ["refund-reason"]),
    ("issue_refund", REFUND | {"claimed_reason": "other"}, "deny", ["refund-reason"]),
    (
        "issue_refund",
        REFUND | {"claimed_reason": None},
        "require_approval",
        ["refund-reason", "refund-lost-not-lost"],
    ),
    ("issue_refund", REFUND | {"order_status": "cancelled"}, "deny", ["refund-cancelled-order"]),
    (
        "issue_refund",
        REFUND | {"amount_exceeds_refundable": True},
        "deny",
        ["refund-over-refundable"],
    ),
    ("issue_refund", REFUND | {"days_since_delivery": 31}, "deny", ["refund-damage-window"]),
    (
        "issue_refund",
        REFUND | {"amount": 50.01, "order_refund_total": 50.01},
        "require_approval",
        ["refund-approval-damage-claim"],
    ),
    (
        "issue_refund",
        REFUND | {"amount": 100.01, "order_refund_total": 100.01},
        "require_approval",
        ["refund-approval-amount", "refund-approval-damage-claim"],
    ),
    (
        "issue_refund",
        REFUND | {"customer_refunds_last_90d": 3},
        "require_approval",
        ["refund-approval-velocity"],
    ),
    ("issue_refund", REFUND | {"customer_refunds_last_90d": 2}, "allow", []),
    # Several smaller refunds on one order: the thresholds count the earlier ones.
    (
        "issue_refund",
        REFUND | {"amount": 45, "order_refund_total": 90},
        "require_approval",
        ["refund-approval-damage-claim"],
    ),
    ("issue_refund", REFUND | {"amount": 5, "order_refund_total": 50}, "allow", []),
    # Refunds for lost packages.
    ("issue_refund", LOST | {"amount": 100, "order_refund_total": 100}, "allow", []),
    ("issue_refund", LOST | {"shipment_lost": False}, "deny", ["refund-lost-not-lost"]),
    (
        "issue_refund",
        LOST | {"amount": 140, "order_refund_total": 140},
        "require_approval",
        ["refund-approval-amount"],
    ),
    (
        "issue_refund",
        LOST | {"amount": 60, "order_refund_total": 120},
        "require_approval",
        ["refund-approval-amount"],
    ),
    # A deny wins over approvals.
    (
        "issue_refund",
        REFUND | {"amount": 500, "order_refund_total": 500, "amount_exceeds_refundable": True},
        "deny",
        ["refund-over-refundable"],
    ),
]


def test_every_tenant_with_a_policy_file_is_covered() -> None:
    assert sorted(path.parent.name for path in POLICY_FILES) == sorted(EASTWIND)


@pytest.mark.parametrize("path", POLICY_FILES, ids=lambda path: path.parent.name)
def test_policy_files_are_valid(path: Path) -> None:
    load_policy(path)


def version_problem(base: str, current: str) -> str | None:
    """What's wrong with the version of a policy changed from `base` to `current` (YAML
    text); comments and layout don't count as changes."""
    old, new = yaml.safe_load(base), yaml.safe_load(current)
    old_version, new_version = old.pop("version"), new.pop("version")
    if new_version < old_version:
        return f"version went down from {old_version} to {new_version}"
    if new != old and new_version == old_version:
        return f"the policy changed, but its version is still {new_version}"
    return None


def git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True)


@pytest.mark.parametrize("path", POLICY_FILES, ids=lambda path: path.parent.name)
def test_a_changed_policy_has_a_new_version(path: Path) -> None:
    if git("rev-parse", "--verify", "--quiet", f"{BASE_REF}^{{commit}}").returncode:
        pytest.fail(f"No {BASE_REF} to compare policies with (POLICY_BASE_REF)")
    base = git("show", f"{BASE_REF}:{path.relative_to(ROOT).as_posix()}")
    if base.returncode:
        return  # a new policy file: any version
    problem = version_problem(base.stdout, path.read_text())
    assert problem is None, f"{path.parent.name}: {problem} (compared with {BASE_REF})"


BASE = "version: 2\nrules: []\ndefaults: {cancel_order: allow}\n"


@pytest.mark.parametrize(
    ("current", "problem"),
    [
        (BASE, None),
        ("# a comment\n" + BASE.replace(": allow", ":   allow"), None),
        (BASE.replace("version: 2", "version: 3"), None),
        (BASE.replace("version: 2", "version: 3").replace("allow", "deny"), None),
        (BASE.replace("allow", "deny"), "the policy changed, but its version is still 2"),
        (BASE.replace("version: 2", "version: 1"), "version went down from 2 to 1"),
    ],
)
def test_version_problems(current: str, problem: str | None) -> None:
    assert version_problem(BASE, current) == problem


@pytest.fixture(scope="module", params=EASTWIND)
def policy(request: pytest.FixtureRequest) -> Policy:
    return load_policy(TENANTS_DIR / request.param / "policy.yaml")


@pytest.mark.parametrize(("action", "facts", "outcome", "rule_ids"), CASES)
def test_eastwind_rules(
    policy: Policy, action: str, facts: dict[str, Any], outcome: str, rule_ids: list[str]
) -> None:
    decision = evaluate(policy, action, facts)
    assert (decision.outcome, decision.rule_ids) == (outcome, rule_ids), decision.reason


def test_every_eastwind_rule_is_tested(policy: Policy) -> None:
    tested = {rule_id for *_, rule_ids in CASES for rule_id in rule_ids}
    assert {rule.id for rule in policy.rules} == tested
