"""The model's view of a store's MCP tools (item 4.8): from the reviewed copy, with what
SolveStar fills in removed and its notes added."""

import copy
from pathlib import Path

import pytest

from solvestar_adapters.mcp import load_pins
from solvestar_api.agent.mcp_tools import MCP_TOOLS, NOTES, definitions
from solvestar_api.agent.tools import DEFINITIONS

PINS = load_pins(Path(__file__).parents[3] / "config" / "mcp" / "eastwind.json")


def test_the_stores_tools_take_what_solvestars_checks_validate() -> None:
    """The same names and inputs as SolveStar's own order tools, so the same input models
    and checks apply; only the descriptions are the store's."""
    own = {tool["name"]: tool for tool in DEFINITIONS}
    served = {tool["name"]: tool for tool in definitions(PINS)}

    assert list(served) == list(own)  # sorted the same, for the prompt cache
    for name in MCP_TOOLS:
        assert served[name]["input_schema"] == own[name]["input_schema"]
        assert served[name]["description"] == PINS[name]["description"] + NOTES[name]
        assert served[name]["strict"] is True
    for name in own.keys() - MCP_TOOLS:
        assert served[name] == own[name]


def test_what_solvestar_fills_in_is_not_offered() -> None:
    served = {tool["name"]: tool for tool in definitions(PINS)}

    assert "customer_id" in PINS["list_recent_orders"]["inputSchema"]["properties"]
    assert served["list_recent_orders"]["input_schema"]["properties"] == {}
    for name in ("cancel_order", "update_shipping_address", "create_return", "issue_refund"):
        assert "idempotency_key" in PINS[name]["inputSchema"]["properties"]
        assert "idempotency_key" not in served[name]["input_schema"]["properties"]
        assert "idempotency_key" not in served[name]["input_schema"]["required"]


def test_a_copy_without_an_order_tool_is_refused() -> None:
    pins = copy.deepcopy(PINS)
    del pins["issue_refund"]

    with pytest.raises(ValueError, match="issue_refund"):
        definitions(pins)
