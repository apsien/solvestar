"""The order tools a store offers on its MCP server (item 4.8), as the model sees them.

For a store with `order_tools` in its tenant.yaml, the model's seven order tools are the
server's, from their reviewed copy (config/mcp/<server>.json; `make mcp-pin`): its names,
descriptions, and input schemas, not SolveStar's. SolveStar changes three things:
- the arguments it fills in itself are removed: the verified account's customer id, so the
  model can't choose whose orders are listed, and the changes' idempotency keys;
- each description gets SolveStar's note on what the tool needs (verification) or what is
  checked before it runs, which the store can't know;
- the schemas are made strict (no other properties, schema titles removed), so the model's
  arguments always match them.
Everything else about the tools works as for SolveStar's own: the same input models and
checks before a call (tools.py, actions.py), the same verification.
"""

import copy
from typing import Any

from solvestar_api.agent.tools import ACTION_TOOLS, DEFINITIONS

# SolveStar's tools that a store's MCP server provides instead, and the arguments SolveStar
# fills in for each.
FILLED_IN: dict[str, tuple[str, ...]] = {
    "get_order": (),
    "get_shipment_tracking": (),
    "list_recent_orders": ("customer_id",),
    **{tool: ("idempotency_key",) for tool in ACTION_TOOLS},
}
MCP_TOOLS = frozenset(FILLED_IN)

_ORDER_NOTE = (
    " Only for an order verified in this conversation with verify_order, or an order of the "
    "customer's verified account."
)
_CHECKED = (
    " Checked against the customer's verification and the store's policy before anything "
    "changes; the result says whether it was done."
)
NOTES = {
    "get_order": _ORDER_NOTE,
    "get_shipment_tracking": _ORDER_NOTE,
    "list_recent_orders": " Only once the customer's account is verified with a one-time code.",
    **{tool: _CHECKED for tool in ACTION_TOOLS},
}


def definitions(pins: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """The model's tools for a store on MCP: SolveStar's own, with the order tools from the
    pinned copy. Sorted by name, as SolveStar's are, so the cached prompt prefix holds."""
    missing = sorted(MCP_TOOLS - pins.keys())
    if missing:
        raise ValueError(f"The MCP server's reviewed copy lacks {missing}")
    own = [tool for tool in DEFINITIONS if tool["name"] not in MCP_TOOLS]
    served = [_definition(pins[name]) for name in sorted(MCP_TOOLS)]
    return sorted(own + served, key=lambda tool: str(tool["name"]))


def _definition(tool: dict[str, Any]) -> dict[str, Any]:
    name = tool["name"]
    schema = _strict(copy.deepcopy(tool["inputSchema"]))
    for argument in FILLED_IN[name]:
        schema["properties"].pop(argument)
        schema["required"].remove(argument)
    return {
        "name": name,
        "description": tool.get("description", "") + NOTES[name],
        "strict": True,
        "input_schema": schema,
    }


def _strict(schema: dict[str, Any]) -> dict[str, Any]:
    """Titles removed and objects closed, in the schema and the schemas inside it."""
    schema.pop("title", None)
    if schema.get("type") == "object":
        schema["additionalProperties"] = False
        schema.setdefault("required", sorted(schema.get("properties", {})))
    for key in ("properties", "$defs"):
        for inner in schema.get(key, {}).values():
            _strict(inner)
    if isinstance(schema.get("items"), dict):
        _strict(schema["items"])
    for key in ("anyOf", "allOf", "oneOf"):
        for inner in schema.get(key, []):
            _strict(inner)
    return schema
