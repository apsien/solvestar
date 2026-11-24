"""Eastwind's order changes through its MCP tools (item 4.8): the OrderActions port, for a
store whose agent takes its order tools from the store's MCP server.

The tools return Eastwind's resources, as its REST API does, so the REST adapter's mappers
turn them into SolveStar's models. A tool's refusal keeps the store's code (ActionRejected);
a server that can't be reached, or differs from its reviewed copy, is an UpstreamError, after
which the change may or may not have happened, as with REST.
"""

from collections.abc import Callable
from decimal import Decimal
from typing import Any

from solvestar_adapters.eastwind import _order, _parse, _refund, _return
from solvestar_adapters.mcp import McpTools, ToolRefused
from solvestar_domain.errors import ActionRejected
from solvestar_domain.models import Address, Money, Order, Refund, Return


class EastwindMcpActions:
    def __init__(self, tools: McpTools):
        self._tools = tools

    async def cancel_order(self, order_id: str, reason: str, idempotency_key: str) -> Order:
        arguments = {"order_id": order_id, "reason": reason}
        return await self._act("cancel_order", arguments, idempotency_key, _order)

    async def update_shipping_address(
        self, order_id: str, address: Address, idempotency_key: str
    ) -> Order:
        if address.country != "US":
            raise ActionRejected("invalid_request", "Eastwind ships within the US.")
        arguments = {
            "order_id": order_id,
            "line1": address.line1,
            "line2": address.line2 or "",
            "city": address.city,
            "region": address.region,
            "postal_code": address.postal_code,
        }
        return await self._act("update_shipping_address", arguments, idempotency_key, _order)

    async def create_return(
        self, order_id: str, skus: list[str], reason: str, idempotency_key: str
    ) -> Return:
        arguments = {"order_id": order_id, "skus": skus, "reason": reason}
        return await self._act(
            "create_return", arguments, idempotency_key, lambda d: _return(d, "USD")
        )

    async def issue_refund(
        self, order_id: str, amount: Money, reason: str, idempotency_key: str
    ) -> Refund:
        if amount.currency != "USD":
            raise ActionRejected(
                "unsupported_currency", f"Eastwind refunds in USD, not {amount.currency}."
            )
        cents = amount.amount * 100
        if cents != cents.to_integral_value():
            raise ActionRejected(
                "invalid_amount", f"{amount.amount} is not a whole number of cents."
            )
        arguments = {
            "order_id": order_id,
            "amount": str(amount.amount.quantize(Decimal("0.01"))),
            "reason": reason,
            "skus": [],  # what the refund is for is SolveStar's record; the store takes none
        }
        return await self._act(
            "issue_refund", arguments, idempotency_key, lambda d: _refund(d, "USD")
        )

    async def _act[T](
        self,
        tool: str,
        arguments: dict[str, Any],
        idempotency_key: str,
        mapper: Callable[[dict[str, Any]], T],
    ) -> T:
        try:
            data = await self._tools.call(tool, {**arguments, "idempotency_key": idempotency_key})
        except ToolRefused as exc:
            raise ActionRejected(exc.code, exc.message) from exc
        return _parse(mapper, data)
