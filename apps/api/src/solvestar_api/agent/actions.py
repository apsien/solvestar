"""The action executor: the one path by which the agent changes a tenant's systems
(DESIGN.md §9).

The model proposes; code decides. For each action tool call:
1. Validation: the tool's input model (in the agent), then the items against the order.
2. Verification: the order verified in this conversation (level "order"), or one of the
   verified account's orders ("account"). Otherwise it is refused, as the order tools are.
3. Policy: facts computed from the order as it is now (solvestar_policy), and the tenant's
   policy decides: allow, require_approval, or deny.
4. Idempotency: the key is a hash of the conversation, the tool, and its arguments. A key
   that already succeeded returns its result without calling the system again; any other
   is checked again, since verification or the order may have changed.
5. Mode: a denial goes back to the model; an approval, or an allowed action in dry_run,
   is handed to the support team; an allowed action in live mode calls the system, retrying
   with the same key while it doesn't answer.
6. Audit: the outcome is recorded in `actions`, and every attempt in `audit_events`.
"""

import asyncio
import hashlib
import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from solvestar_api.agent.orders import NOT_VERIFIED, ORDER_SYSTEM_DOWN, Systems, order_view
from solvestar_api.agent.store import AgentStore
from solvestar_api.agent.tools import (
    ActionInput,
    AddressInput,
    CancelInput,
    RefundInput,
    ReturnInput,
)
from solvestar_api.tenants.config import TenantConfig
from solvestar_db.models import Conversation
from solvestar_domain.errors import ActionRejected, UpstreamError
from solvestar_domain.models import Address, Money, Order, Refund, Return
from solvestar_domain.ports import OrderActions
from solvestar_policy.facts import ProposedAction, compute_facts
from solvestar_policy.rules import PolicyDecision, evaluate

logger = logging.getLogger(__name__)

# Seconds to wait before each retry of a call the system didn't answer.
RETRY_DELAYS = (0.5, 1.0)
# The customer's orders read for their refund history; the store returns at most 50.
CUSTOMER_ORDERS = 50

WITH_THE_TEAM = (
    "Not done: the conversation is with the support team now, so they will handle any changes."
)
UNKNOWN_OUTCOME = (
    "The store didn't answer, so it isn't known whether this was done. Don't tell the "
    "customer it was done or that it failed; offer to pass the request to the support team."
)
DESCRIPTIONS = {
    "cancel_order": "cancel order {order_id}",
    "update_shipping_address": "change the shipping address of order {order_id}",
    "create_return": "start a return on order {order_id}",
    "issue_refund": "refund {amount} on order {order_id}",
}


@dataclass(frozen=True)
class Handoff:
    reason: str
    summary: str


@dataclass(frozen=True)
class ActionOutcome:
    content: str  # for the model
    is_error: bool
    summary: str  # for the event stream
    # The agent hands the conversation over with this, and tells the model how the team
    # will reply.
    handoff: Handoff | None = None


@dataclass(frozen=True)
class _Request:
    tool: str
    order_id: str
    args: dict[str, Any]  # canonical: the key is computed from them
    proposed: ProposedAction


def action_key(conversation_id: uuid.UUID, tool: str, args: dict[str, Any]) -> str:
    canonical = json.dumps(args, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(f"{conversation_id}|{tool}|{canonical}".encode()).hexdigest()
    return f"solvestar-{digest}"


class ActionExecutor:
    def __init__(
        self,
        store: AgentStore,
        systems: Systems,
        tenants: dict[str, TenantConfig],
    ):
        self._store = store
        self._systems = systems
        self._tenants = tenants

    async def run(self, conversation: Conversation, tool: str, args: ActionInput) -> ActionOutcome:
        request = _request(tool, args)
        key = action_key(conversation.id, tool, request.args)
        previous = await self._store.action(key)
        if previous is not None and previous.status == "succeeded" and previous.result:
            return _done(request, previous.result, datetime.now(UTC))
        if (await self._store.get(conversation.id)).status == "escalated":
            return ActionOutcome(WITH_THE_TEAM, False, "with the team")

        tenant = self._tenants[conversation.tenant_id]
        commerce = self._systems.commerce(conversation.tenant_id)
        verified = await self._store.is_verified(conversation.id, request.order_id)
        account = await self._store.account_customer_id(conversation.id)
        if not verified and account is None:
            return ActionOutcome(NOT_VERIFIED, True, NOT_VERIFIED)
        try:
            order = await commerce.get_order(request.order_id)
            if order is not None and isinstance(args, RefundInput):
                customer_orders = await commerce.list_orders(order.customer_id, CUSTOMER_ORDERS)
            else:
                customer_orders = []
        except UpstreamError:
            logger.warning("Order lookup for an action failed upstream", exc_info=True)
            return ActionOutcome(ORDER_SYSTEM_DOWN, True, ORDER_SYSTEM_DOWN)
        own = order is not None and account is not None and order.customer_id == account
        if order is None or not (verified or own):
            return ActionOutcome(NOT_VERIFIED, True, NOT_VERIFIED)
        now = datetime.now(UTC)
        try:
            facts = compute_facts(
                request.proposed, order, customer_orders, "account" if own else "order", now
            )
        except ValueError as exc:  # items not in the order
            return ActionOutcome(f"Invalid input: {exc}.", True, "invalid input")
        decision = evaluate(tenant.policy, tool, facts)
        mode = tenant.actions.mode

        async def record(status: str, **fields: Any) -> None:
            await self._store.record_action(
                conversation,
                key,
                tool=tool,
                order_id=request.order_id,
                args=request.args,
                status=status,
                mode=mode,
                policy_outcome=decision.outcome,
                rule_ids=decision.rule_ids,
                policy_version=decision.policy_version,
                **{"result": None, "error_code": None, **fields},
            )

        if decision.outcome == "deny":
            await record("denied")
            content = (
                f"Not done: the store's policy doesn't allow this. {decision.reason} Explain "
                "this to the customer."
            )
            return ActionOutcome(content, False, "denied")
        if decision.outcome == "require_approval":
            await record("pending_approval")
            return _handed_over(request, decision, "Approval needed", decision.reason)
        if mode == "dry_run":
            await record("handed_over")
            return _handed_over(
                request, decision, "Allowed in dry run", "The store's team makes this change."
            )

        call = _call(self._systems.order_actions(conversation.tenant_id), request, key)
        attempts = 0
        for delay in (0, *RETRY_DELAYS):
            await asyncio.sleep(delay)
            attempts += 1
            try:
                result = await call()
            except ActionRejected as exc:
                await record("rejected", error_code=exc.code, attempts=attempts)
                content = f"Not done: the store refused. {exc.message}"
                return ActionOutcome(content, False, f"rejected: {exc.code}")
            except UpstreamError as exc:
                logger.warning("%s on %s: attempt %d failed: %s", tool, order.id, attempts, exc)
                continue
            data = result.model_dump(mode="json")
            await record("succeeded", result=data, attempts=attempts)
            return _done(request, data, now)
        await record("failed", error_code="no_answer", attempts=attempts)
        return ActionOutcome(UNKNOWN_OUTCOME, True, "no answer")


def _request(tool: str, args: ActionInput) -> _Request:
    order_id = args.order_id.strip().upper()
    match args:
        case CancelInput(reason=reason):
            fields = {"order_id": order_id, "reason": reason}
            return _Request(tool, order_id, fields, ProposedAction(tool, order_id))
        case AddressInput():
            address = {
                "line1": args.line1,
                "line2": args.line2 or None,
                "city": args.city,
                "region": args.region.upper(),
                "postal_code": args.postal_code,
                "country": "US",
            }
            return _Request(
                tool, order_id, {"order_id": order_id, **address}, ProposedAction(tool, order_id)
            )
        case ReturnInput(skus=skus, reason=reason):
            skus = sorted(set(skus))
            return _Request(
                tool,
                order_id,
                {"order_id": order_id, "skus": skus, "reason": reason},
                ProposedAction(tool, order_id, skus=skus, claimed_reason=reason),
            )
        case RefundInput(amount=amount, reason=reason, skus=skus):
            skus = sorted(set(skus))
            amount = amount.quantize(Decimal("0.01"))
            return _Request(
                tool,
                order_id,
                {"order_id": order_id, "amount": str(amount), "reason": reason, "skus": skus},
                ProposedAction(tool, order_id, skus=skus, amount=amount, claimed_reason=reason),
            )
    raise ValueError(f"Not an action: {tool}")


def _call(
    actions: OrderActions, request: _Request, key: str
) -> Callable[[], Awaitable[Order | Return | Refund]]:
    args, order_id = request.args, request.order_id
    match request.tool:
        case "cancel_order":
            return lambda: actions.cancel_order(order_id, args["reason"], key)
        case "update_shipping_address":
            address = Address(**{k: v for k, v in args.items() if k != "order_id"})
            return lambda: actions.update_shipping_address(order_id, address, key)
        case "create_return":
            return lambda: actions.create_return(order_id, args["skus"], args["reason"], key)
        case "issue_refund":
            amount = Money(amount=Decimal(args["amount"]))
            return lambda: actions.issue_refund(order_id, amount, args["reason"], key)
    raise ValueError(f"Not an action: {request.tool}")


def _done(request: _Request, data: dict[str, Any], now: datetime) -> ActionOutcome:
    view: dict[str, Any] = {"result": "done"}
    match request.tool:
        case "cancel_order" | "update_shipping_address":
            view["order"] = order_view(Order.model_validate(data), now)
        case "create_return":
            ret = Return.model_validate(data)
            view |= {
                "return_status": ret.status.value,
                "skus": ret.skus,
                "return_shipping": f"{ret.return_shipping.amount} {ret.return_shipping.currency}",
                "return_shipping_note": "Deducted from the refund.",
                "label_url": ret.label_url,
            }
        case "issue_refund":
            refund = Refund.model_validate(data)
            view |= {
                "refunded": f"{refund.amount.amount} {refund.amount.currency}",
                "to": "the original payment method",
            }
    return ActionOutcome(json.dumps(view, ensure_ascii=False), False, "done")


def _handed_over(
    request: _Request, decision: PolicyDecision, lead: str, explanation: str
) -> ActionOutcome:
    what = DESCRIPTIONS[request.tool].format(**request.args)
    reason = f"{lead}: {what}"
    summary = (
        f"The assistant asked to {what}, with {json.dumps(request.args)}. {explanation} "
        f"Policy version {decision.policy_version}"
        + (f", rules: {', '.join(decision.rule_ids)}." if decision.rule_ids else ".")
    )
    content = (
        f"Not done yet: {explanation} The request has been passed to the support team, with "
        "this conversation, and they'll take it from here."
    )
    return ActionOutcome(content, False, "handed over", Handoff(reason[:500], summary[:4000]))
