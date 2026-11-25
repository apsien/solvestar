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
5. Mode: in shadow mode (the twin of a shadowed conversation, item 5.1) the action and
   the policy's decision are recorded in `shadow_actions`, and the model is told what live
   mode would have told it, with nothing done or sent for approval. Otherwise a denial goes
   back to the model; an action that needs approval waits for a person's decision in an
   ApprovalWorkflow (the conversation is handed to the support team instead if the workflow
   can't be started); an allowed action in dry_run is handed to the support team; an
   allowed action in live mode calls the system, retrying with the same key while it
   doesn't answer.
6. Audit: the outcome is recorded in `actions`, and every attempt in `audit_events`.

While an approval is pending, the conversation's other changes are refused, and so is the
same action on the same order from another conversation. Once a person
approves, the workflow calls `execute_approved`, which makes the change with the action's
original key, so it happens once however often it's retried.
"""

import asyncio
import hashlib
import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol

from opentelemetry import trace

from solvestar_api.agent.orders import NOT_VERIFIED, ORDER_SYSTEM_DOWN, Systems, order_view
from solvestar_api.agent.store import AgentStore
from solvestar_api.agent.tools import (
    ActionInput,
    AddressInput,
    CancelInput,
    RefundInput,
    ReturnInput,
)
from solvestar_api.policies import Policies
from solvestar_api.tenants.config import TenantConfig
from solvestar_db.models import Action, Approval, Conversation
from solvestar_domain.errors import ActionRejected, UpstreamError
from solvestar_domain.models import Address, Money, Order, Refund, Return
from solvestar_domain.ports import OrderActions
from solvestar_policy.facts import ProposedAction, compute_facts
from solvestar_policy.rules import PolicyDecision, evaluate
from solvestar_telemetry import METER, TRACER

logger = logging.getLogger(__name__)
_POLICY_DECISIONS = METER.create_counter("policy.decisions", description="By outcome")

# Seconds to wait before each retry of a call the system didn't answer.
RETRY_DELAYS = (0.5, 1.0)
# The customer's orders read for their refund history; the store returns at most 50.
CUSTOMER_ORDERS = 50

WITH_THE_TEAM = (
    "Not done: the conversation is with the support team now, so they will handle any changes."
)
WAITING_FOR_APPROVAL = (
    "Not done: another request in this conversation is waiting for approval from the "
    "store's team. Make no other changes until the customer hears back."
)
ALREADY_WAITING = (
    "Not done: a request to {what} is already waiting for approval from the store's team "
    "(asked for in an earlier conversation). It doesn't need asking again: the customer will "
    "hear back by email once the team decides. Tell the customer this."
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


class ApprovalStarter(Protocol):
    """Starts the workflow that waits for a person's decision (the worker's
    ApprovalWorkflow). Raises if it can't."""

    async def start(self, approval: Approval, sla: timedelta) -> None: ...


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
        policies: Policies,
        approvals: ApprovalStarter | None = None,  # None: approvals go to the support team
    ):
        self._store = store
        self._systems = systems
        self._tenants = tenants
        self._policies = policies
        self._approvals = approvals

    async def run(self, conversation: Conversation, tool: str, args: ActionInput) -> ActionOutcome:
        """In an action.execute span (DESIGN.md §16.1)."""
        mode = _mode(conversation, self._tenants[conversation.tenant_id])
        attributes = {"tool": tool, "mode": mode}
        with TRACER.start_as_current_span("action.execute", attributes=attributes) as span:
            outcome = await self._run(conversation, tool, args)
            span.set_attribute("status", outcome.summary)
            return outcome

    async def _run(self, conversation: Conversation, tool: str, args: ActionInput) -> ActionOutcome:
        request = _request(tool, args)
        key = action_key(conversation.id, tool, request.args)
        previous = await self._store.action(key)
        if previous is not None and previous.status == "succeeded" and previous.result:
            trace.get_current_span().set_attribute("idempotent_hit", True)
            return _done(request, previous.result, datetime.now(UTC))
        status = (await self._store.get(conversation.id)).status
        if status == "escalated":
            return ActionOutcome(WITH_THE_TEAM, False, "with the team")
        if status == "pending_approval":
            return ActionOutcome(WAITING_FOR_APPROVAL, False, "waiting for approval")
        if previous is not None and (decided := await self._store.approval_for(previous.id)):
            if decided.status == "rejected":
                content = "Not done: the store's team reviewed this request and didn't approve it."
                note = f" Their note: {decided.note}" if decided.note else ""
                return ActionOutcome(content + note, False, "not approved")
            # Expired or never started: it went to the support team.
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
        if await self._store.pending_approval_for_order(tenant.id, order.id, tool):
            what = DESCRIPTIONS[tool].format(**request.args)
            return ActionOutcome(ALREADY_WAITING.format(what=what), False, "already waiting")
        now = datetime.now(UTC)
        try:
            facts = compute_facts(
                request.proposed, order, customer_orders, "account" if own else "order", now
            )
        except ValueError as exc:  # items not in the order
            return ActionOutcome(f"Invalid input: {exc}.", True, "invalid input")
        policy = await self._policies.current(tenant.id)
        with TRACER.start_as_current_span("policy.evaluate", attributes={"tool": tool}) as span:
            decision = evaluate(policy, tool, facts)
            span.set_attributes({"outcome": decision.outcome, "rule_ids": decision.rule_ids})
        mode = _mode(conversation, tenant)
        _POLICY_DECISIONS.add(
            1, {"tenant": tenant.id, "tool": tool, "outcome": decision.outcome, "mode": mode}
        )
        if mode == "shadow":
            await self._store.record_shadow_action(
                conversation,
                tool,
                request.order_id,
                request.args,
                decision.outcome,
                decision.rule_ids,
                decision.policy_version,
            )
            return _as_live(request, decision, tenant, conversation.channel, order)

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
            if self._approvals is not None:
                sla = timedelta(hours=tenant.approvals.sla_hours)
                what = DESCRIPTIONS[tool].format(**request.args)
                approval = await self._store.request_approval(conversation, key, now + sla, what)
                try:
                    await self._approvals.start(approval, sla)
                except Exception:
                    logger.warning("Couldn't start the approval workflow", exc_info=True)
                    await self._store.approval_not_started(approval)
                else:
                    return _sent_for_approval(
                        decision, tenant.approvals.sla_hours, conversation.channel
                    )
            return _handed_over(request, decision, "Approval needed", decision.reason)
        if mode == "dry_run":
            await record("handed_over")
            return _handed_over(
                request, decision, "Allowed in dry run", "The store's team makes this change."
            )

        call = _call(
            self._systems.order_actions(conversation.tenant_id),
            tool,
            request.order_id,
            request.args,
            key,
        )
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

    async def execute_approved(
        self, action: Action, conversation: Conversation, approved_by: str
    ) -> dict[str, Any]:
        """Makes an approved change, once: with the action's original key, so the system
        returns the first result if it already made it. Returns what the system returned.
        Raises ActionRejected if the system refuses, and UpstreamError if it doesn't answer
        (the caller retries)."""
        if action.status == "succeeded" and action.result:
            return action.result
        call = _call(
            self._systems.order_actions(conversation.tenant_id),
            action.tool,
            action.order_id,
            action.args,
            action.idempotency_key,
        )

        async def record(status: str, **fields: Any) -> None:
            await self._store.record_action(
                conversation,
                action.idempotency_key,
                actor=approved_by,
                status=status,
                approved_by=approved_by,
                attempts=1,
                **fields,
            )

        try:
            result = await call()
        except ActionRejected as exc:
            await record("rejected", error_code=exc.code)
            raise
        except UpstreamError:
            await record("failed", error_code="no_answer")
            raise
        data = result.model_dump(mode="json")
        await record("succeeded", result=data, error_code=None)
        return data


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
    actions: OrderActions, tool: str, order_id: str, args: dict[str, Any], key: str
) -> Callable[[], Awaitable[Order | Return | Refund]]:
    match tool:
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
    raise ValueError(f"Not an action: {tool}")


def _mode(conversation: Conversation, tenant: TenantConfig) -> str:
    return "shadow" if conversation.shadow_of is not None else tenant.actions.mode


def _as_live(
    request: _Request, decision: PolicyDecision, tenant: TenantConfig, channel: str, order: Order
) -> ActionOutcome:
    """In shadow mode, what live mode would have told the model, so its turn goes on as it
    would have; nothing was done or sent."""
    if decision.outcome == "deny":
        content = (
            f"Not done: the store's policy doesn't allow this. {decision.reason} Explain "
            "this to the customer."
        )
        return ActionOutcome(content, False, "denied (shadow)")
    if decision.outcome == "require_approval":
        outcome = _sent_for_approval(decision, tenant.approvals.sla_hours, channel)
        return ActionOutcome(outcome.content, False, "sent for approval (shadow)")
    view: dict[str, Any] = {"result": "done", "order_id": request.order_id}
    match request.tool:
        case "cancel_order":
            view["order_status"] = "cancelled"
        case "update_shipping_address":
            view["shipping_address"] = {
                k: v for k, v in request.args.items() if k != "order_id" and v is not None
            }
        case "create_return":
            view |= {"return_status": "requested", "skus": request.args["skus"]}
        case "issue_refund":
            view |= {
                "refunded": f"{request.args['amount']} {order.total.currency}",
                "to": "the original payment method",
            }
    return ActionOutcome(json.dumps(view, ensure_ascii=False), False, "done (shadow)")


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


def _sent_for_approval(decision: PolicyDecision, sla_hours: float, channel: str) -> ActionOutcome:
    where = "by email" if channel == "email" else "in this chat and by email"
    content = (
        f"Not done yet: this needs approval from the store's team ({decision.reason}). It has "
        f"been sent to them. The customer will hear back {where}, within {sla_hours:g} hours. "
        "Tell the customer this briefly, without saying it's done."
    )
    return ActionOutcome(content, False, "sent for approval")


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
