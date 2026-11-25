"""Shadow mode's comparison of the staff member's outcome and the AI's (agent/agreement.py)."""

from decimal import Decimal

import pytest

from solvestar_api.agent.agreement import (
    AiOutcome,
    StaffOutcome,
    ai_outcome,
    compare,
    describe,
)
from solvestar_db.models import ShadowAction, ShadowMessage


def _reply(handed_over: bool = False) -> ShadowMessage:
    return ShadowMessage(body="", handed_over=handed_over)


def _action(tool: str, order_id: str, policy: str = "allow", **args: object) -> ShadowAction:
    return ShadowAction(tool=tool, order_id=order_id, args=args, policy_outcome=policy)


def _ai(
    action: str = "none",
    order_id: str | None = None,
    amount: str | None = None,
    intent: str | None = "returns_refunds",
    handed_over: bool = False,
) -> AiOutcome:
    return AiOutcome(intent, action, order_id, Decimal(amount) if amount else None, handed_over)


def test_the_ais_action_is_its_last_one_the_policy_didnt_deny() -> None:
    replies = [
        (_reply(), [_action("cancel_order", "EO-1", policy="require_approval")]),
        (_reply(), [_action("issue_refund", "EO-2", amount=42.5)]),
        (_reply(), [_action("issue_refund", "EO-3", policy="deny", amount=500)]),
        (_reply(), [_action("verify_order", "EO-3")]),  # not a change
    ]

    ai = ai_outcome("returns_refunds", replies)

    assert ai == AiOutcome("returns_refunds", "issue_refund", "EO-2", Decimal("42.5"), False)


def test_an_ai_that_changed_nothing_and_handed_over() -> None:
    replies = [
        (_reply(), [_action("issue_refund", "EO-3", policy="deny", amount=500)]),
        (_reply(handed_over=True), []),
    ]

    assert ai_outcome(None, replies) == AiOutcome(None, "none", None, None, True)
    assert ai_outcome(None, []) == AiOutcome(None, "none", None, None, False)  # still working


@pytest.mark.parametrize(
    ("amount", "agrees"),
    [("42.00", True), ("39.90", True), ("39.89", False), ("44.10", True), ("44.11", False)],
)
def test_a_refund_agrees_within_5_percent_of_the_staff_members_amount(
    amount: str, agrees: bool
) -> None:
    staff = StaffOutcome("returns_refunds", "issue_refund", "EO-2", Decimal("42.00"))

    assert compare(staff, _ai("issue_refund", "EO-2", amount)).action is agrees


def test_the_same_action_on_another_order_disagrees_and_order_numbers_ignore_case() -> None:
    staff = StaffOutcome("order_change_cancel", "cancel_order", " eo-7 ")

    assert compare(staff, _ai("cancel_order", "EO-7", intent="order_change_cancel")).agrees
    assert not compare(staff, _ai("cancel_order", "EO-8", intent="order_change_cancel")).action
    assert not compare(staff, _ai("none", intent="order_change_cancel")).action


def test_handing_on_is_compared_with_the_ais_hand_over() -> None:
    handed_on = StaffOutcome("warranty", "handed_on")
    answered = StaffOutcome("warranty", "none")

    both = compare(handed_on, _ai(intent="warranty", handed_over=True))
    only_staff = compare(handed_on, _ai(intent="warranty"))
    only_ai = compare(answered, _ai(intent="warranty", handed_over=True))

    assert both.agrees and both.action  # neither changed anything
    assert not only_staff.handover and only_staff.action
    assert not only_ai.handover


def test_the_conversation_agrees_only_when_all_three_do() -> None:
    staff = StaffOutcome("returns_refunds", "none")

    other_intent = compare(staff, _ai(intent="damaged_defective"))

    assert other_intent.results() == {
        "intent": False,
        "action": True,
        "handover": True,
        "all": False,
    }


def test_outcomes_described_for_people() -> None:
    assert describe("issue_refund", "EO-2", 42.5) == "refund $42.50 on order EO-2"
    assert describe("cancel_order", "EO-7", None) == "cancel order EO-7"
    assert describe("none", None, None) == "no change"
    assert describe("handed_on", None, None) == "handed on"
