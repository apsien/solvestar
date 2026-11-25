"""Shadow mode's comparison (item 5.1 part B): what the staff member did in a shadowed
conversation, as they recorded it when finishing it, against what the AI would have done.

- Intent: the staff member's against the AI's (its twin's, from its latest triage).
- Action: the AI's is its last would-be action the policy allowed or sent for approval; one
  the policy would have denied isn't its action (the shadow report counts those on their
  own). They agree when neither did anything, or both did the same action on the same
  order, with a refund's amount within 5% of the staff member's.
- Hand-over: the AI handed the conversation over by its own reasoning and the staff member
  handed it on, or neither did.

The conversation agrees when all three do: the figure against the 90% target.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal, get_args

from solvestar_db.models import ShadowAction, ShadowMessage

WriteTool = Literal["issue_refund", "cancel_order", "update_shipping_address", "create_return"]
WRITE_TOOLS: tuple[str, ...] = get_args(WriteTool)
# What the staff member did: nothing, one of the changes, or handed it on (to a colleague,
# a specialist, or another team).
StaffAction = Literal["none", WriteTool, "handed_on"]
ACTIONS: tuple[str, ...] = ("none", *WRITE_TOOLS, "handed_on")
NONE, HANDED_ON, REFUND = "none", "handed_on", "issue_refund"
AMOUNT_TOLERANCE = Decimal("0.05")
COMPARED = ("intent", "action", "handover", "all")


@dataclass(frozen=True)
class StaffOutcome:
    intent: str
    action: str  # one of ACTIONS
    order_id: str | None = None
    amount: Decimal | None = None  # a refund's


@dataclass(frozen=True)
class AiOutcome:
    intent: str | None
    action: str  # none, or one of WRITE_TOOLS
    order_id: str | None
    amount: Decimal | None
    handed_over: bool


@dataclass(frozen=True)
class Comparison:
    intent: bool
    action: bool
    handover: bool

    @property
    def agrees(self) -> bool:
        return self.intent and self.action and self.handover

    def results(self) -> dict[str, bool]:
        """Each thing compared, by its name in COMPARED."""
        return {
            "intent": self.intent,
            "action": self.action,
            "handover": self.handover,
            "all": self.agrees,
        }


def ai_outcome(
    intent: str | None, replies: Sequence[tuple[ShadowMessage, Sequence[ShadowAction]]]
) -> AiOutcome:
    """What the AI would have done, from its would-be replies and actions, oldest first."""
    handed_over = any(reply.handed_over for reply, _ in replies)
    taken = [
        action
        for _, actions in replies
        for action in actions
        if action.policy_outcome != "deny" and action.tool in WRITE_TOOLS
    ]
    if not taken:
        return AiOutcome(intent, NONE, None, None, handed_over)
    last = taken[-1]
    amount = last.args.get("amount") if last.tool == REFUND else None
    return AiOutcome(
        intent,
        last.tool,
        last.order_id,
        Decimal(str(amount)) if amount is not None else None,
        handed_over,
    )


def compare(staff: StaffOutcome, ai: AiOutcome) -> Comparison:
    staff_action = staff.action if staff.action in WRITE_TOOLS else NONE
    return Comparison(
        intent=staff.intent == ai.intent,
        action=_same_action(staff_action, staff, ai),
        handover=ai.handed_over == (staff.action == HANDED_ON),
    )


def _same_action(staff_action: str, staff: StaffOutcome, ai: AiOutcome) -> bool:
    if staff_action != ai.action:
        return False
    if staff_action == NONE:
        return True
    if _order(staff.order_id) != _order(ai.order_id):
        return False
    if staff_action != REFUND:
        return True
    if staff.amount is None or ai.amount is None:
        return False
    return abs(ai.amount - staff.amount) <= AMOUNT_TOLERANCE * staff.amount


def _order(order_id: str | None) -> str | None:
    return order_id.strip().upper() if order_id else None


def describe(action: str, order_id: str | None, amount: object) -> str:
    """An outcome's action, for people: "refund $42.00 on order EO-1043"."""
    match action:
        case "none":
            return "no change"
        case "handed_on":
            return "handed on"
        case "issue_refund":
            return f"refund ${Decimal(str(amount)):.2f} on order {order_id}"
        case "cancel_order":
            return f"cancel order {order_id}"
        case "update_shipping_address":
            return f"change the shipping address of order {order_id}"
        case "create_return":
            return f"return items from order {order_id}"
    return f"{action} on order {order_id}"
