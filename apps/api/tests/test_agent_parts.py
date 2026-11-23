"""Smaller parts of the agent: link filtering, prompts, triage, and stream assembly."""

import json
import re
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from agent_fakes import NOW, TRIAGE_OK, Reply, make_order, stream_events, text, thinking, tool_use

from solvestar_api.agent.agent import CODE_LOCKED, handoff_lead, removed_notice
from solvestar_api.agent.citations import filter_links
from solvestar_api.agent.notes import HOLD_LIMIT, StepText, without_note
from solvestar_api.agent.orders import order_view, tracking_view
from solvestar_api.agent.prompts import PROMPT_VERSIONS, load_prompt, policy_text
from solvestar_api.agent.streaming import MessageBuilder
from solvestar_api.agent.triage import Triage, escalation_reason
from solvestar_api.tenants.config import load_tenant_configs
from solvestar_domain.models import Money, Refund, ShipmentStatus

REPO_ROOT = Path(__file__).parents[3]
ARTICLE = "https://help.example/articles/returns"


def test_links_to_help_center_articles_are_kept() -> None:
    result = filter_links(f"See [Returns]({ARTICLE}) or {ARTICLE}.", {ARTICLE})

    assert result.text == f"See [Returns]({ARTICLE}) or {ARTICLE}."
    assert (result.cited, result.removed) == ([ARTICLE], [])


def test_other_links_are_removed() -> None:
    result = filter_links(
        "Try [this](https://evil.example/a), https://evil.example/b, and [Returns]("
        + ARTICLE
        + ").",
        {ARTICLE},
    )

    assert result.text == f"Try this, , and [Returns]({ARTICLE})."
    assert result.removed == ["https://evil.example/a", "https://evil.example/b"]
    assert result.cited == [ARTICLE]


def test_the_resolution_prompt_for_chat_is_v8s_with_v11s_rule_and_email_has_its_own_lines() -> None:
    tenant = load_tenant_configs(REPO_ROOT / "config" / "tenants")[0]
    prompts = REPO_ROOT / "config" / "prompts"
    v8 = load_prompt(prompts, "resolution", tenant, tenant.policy, prompts / "resolution/v8.md")

    chat = load_prompt(prompts, "resolution", tenant, tenant.policy)
    email = load_prompt(prompts, "resolution", tenant, tenant.policy, channel="email")

    # Chat's is v8's, with v11's rule on saying a code was sent (v9 and v10 changed email only).
    accepted = "make the change once the code is accepted."
    code_rule = (
        " Sending it means calling `send_verification_code`: say a code has been sent only after"
        " that tool's result says so, in this conversation. If you haven't called it, don't"
        " mention a sent code; call it first."
    )
    assert chat.text == v8.text.replace(accepted, accepted + code_rule)
    assert "You answer the store's customers by email." in email.text
    assert "Ask them to reply with the code" in email.text
    assert "everything you write in a turn is sent as one email" in email.text
    assert "type the code here" not in email.text and "You chat" not in email.text
    assert "starts with a From line" in email.text
    # v9's lines stay as they were: they're versioned with it.
    v9 = load_prompt(
        prompts, "resolution", tenant, tenant.policy, prompts / "resolution/v9.md", "email"
    )
    assert "You answer the store's customers by email." in v9.text
    assert "From line" not in v9.text


@pytest.mark.parametrize("name", sorted(PROMPT_VERSIONS))
def test_prompts_render_for_every_tenant(name: str) -> None:
    for tenant in load_tenant_configs(REPO_ROOT / "config" / "tenants"):
        prompt = load_prompt(REPO_ROOT / "config" / "prompts", name, tenant, tenant.policy)

        assert prompt.version == f"{name}/{PROMPT_VERSIONS[name]}"
        assert tenant.name in prompt.text
        assert not re.search(r"\$[a-z_{]", prompt.text)  # every placeholder filled
        if name == "resolution":
            assert policy_text(tenant.policy) in prompt.text


def test_the_policy_is_written_out_from_the_policy_file() -> None:
    policy = load_tenant_configs(REPO_ROOT / "config" / "tenants")[0].policy
    lines = policy_text(policy).splitlines()

    # Each action, then its rules' reasons, denials first.
    assert lines[0] == "Cancelling an order (`cancel_order`):"
    refunds = lines[lines.index("Issuing a refund (`issue_refund`):") + 1 :]
    reasons = {rule.reason: rule.outcome for rule in policy.rules if rule.action == "issue_refund"}
    assert [line.removeprefix("- ") for line in refunds] == list(reasons)
    outcomes = list(reasons.values())
    assert outcomes == sorted(outcomes, key=lambda outcome: outcome != "deny")

    denied = policy.model_copy(update={"defaults": {**policy.defaults, "create_return": "deny"}})
    assert "Starting a return (`create_return`): not available." in policy_text(denied)


def test_an_override_file_replaces_the_prompt_version(tmp_path: Path) -> None:
    candidate = tmp_path / "candidate.md"
    candidate.write_text("You help customers of $brand_name.")
    tenant = load_tenant_configs(REPO_ROOT / "config" / "tenants")[0]

    prompt = load_prompt(
        REPO_ROOT / "config" / "prompts", "resolution", tenant, tenant.policy, candidate
    )

    assert prompt.version == "resolution/candidate"
    assert prompt.text == f"You help customers of {tenant.name}."


@pytest.mark.parametrize(
    ("changes", "escalates"),
    [
        ({}, False),
        ({"confidence": 0.1}, False),  # low confidence asks, it does not escalate
        ({"needs_human": True}, True),
        ({"abusive": True}, True),
        ({"risk": "high", "sentiment": "negative"}, True),
        ({"risk": "high", "sentiment": "neutral"}, False),
    ],
)
def test_triage_escalation_rules(changes: dict[str, object], escalates: bool) -> None:
    triage = Triage.model_validate({**TRIAGE_OK, **changes})

    assert (escalation_reason(triage) is not None) == escalates


def test_stream_events_rebuild_the_message() -> None:
    content = [
        thinking(),
        text("Let me check."),
        tool_use("search_knowledge_base", {"query": "returns"}),
    ]
    builder = MessageBuilder()

    deltas = [
        builder.add(data)
        for name, data in stream_events(Reply(content, "tool_use"))
        if name != "gateway.done"
    ]

    assert builder.content == content
    assert builder.stop_reason == "tool_use"
    assert "".join(d for d in deltas if d) == "Let me check."


def test_order_views_leave_out_contact_details() -> None:
    order = make_order()

    views = json.dumps([order_view(order, NOW), tracking_view(order, NOW)])

    assert "12 Pine St" not in views and "80301" not in views
    assert '"ships_to": "Boulder, CO"' in views
    assert '"days_since_last_update": 17' in views


def test_order_views_give_dates_items_and_refunds() -> None:
    order = make_order()
    shipped = order.shipments[0]
    delivered = shipped.model_copy(
        update={"status": ShipmentStatus.DELIVERED, "delivered_at": NOW - timedelta(days=12)}
    )
    refund = Refund(
        id="R1",
        amount=Money(amount=Decimal("249.95")),
        reason="wrong size",
        created_at=NOW - timedelta(days=5),
    )
    order = order.model_copy(update={"shipments": [delivered], "refunds": [refund]})

    view = order_view(order, NOW)
    tracking = tracking_view(order, NOW)

    assert view["checked_on"] == "2026-11-18"
    assert view["shipments"][0]["items"] == ["Ridgeline 2P Tent - Sage"]
    assert view["shipments"][0]["days_since_delivery"] == 12
    assert view["items_not_yet_shipped"] == []
    assert view["refunds"] == [
        {"amount": "249.95 USD", "reason": "wrong size", "date": "2026-11-13"}
    ]
    assert (view["subtotal"], view["shipping"], view["tax"]) == (
        "249.95 USD",
        "0.00 USD",
        "0.00 USD",
    )
    assert tracking["shipments"][0]["items"] == ["Ridgeline 2P Tent - Sage"]
    assert tracking["shipments"][0]["days_since_delivery"] == 12


def _stream(step: StepText, *deltas: str) -> list[str]:
    return [step.add(delta) for delta in deltas]


def test_a_steps_text_streams_once_its_first_sentence_ends() -> None:
    step = StepText()
    assert _stream(step, "Let me ", "check that. ", "One ", "moment") == [
        "",
        "Let me check that. ",
        "One ",
        "moment",
    ]
    assert step.finish(calls_tools=True) == ("", "")

    long = StepText()
    assert long.add("x" * HOLD_LIMIT) == ""
    assert long.add("x") == "x" * (HOLD_LIMIT + 1)  # no sentence end: released at the limit

    short = StepText()
    assert short.add("Checking") == ""
    assert short.finish(calls_tools=True) == ("Checking", "")


def test_a_note_is_dropped_only_before_a_tool_call() -> None:
    note = "Eligible: delivered, within 30 days. Need verification code."
    step = StepText()
    assert _stream(
        step, "Eligible: deliv", "ered, within 30 days. Need ", "verification code."
    ) == [
        "",
        "",
        "",
    ]
    assert step.finish(calls_tools=True) == ("", note)

    with_message = StepText()
    with_message.add("Need code.\n\nI'll send you a code now.")
    assert with_message.finish(calls_tools=True) == ("I'll send you a code now.", "Need code.")
    assert without_note("Need code.\n\nI'll send you a code now.", "Need code.") == (
        "I'll send you a code now."
    )

    answer = StepText()
    answer.add("Eligible items can be returned within 30 days.")
    assert answer.finish(calls_tools=False) == (
        "Eligible items can be returned within 30 days.",
        "",
    )

    fine = StepText()
    assert fine.add("I need to verify your account first. ") == (
        "I need to verify your account first. "
    )


def test_what_customers_are_told_names_their_channel() -> None:
    card = frozenset({"card"})
    assert removed_notice(card, "chat").endswith("ID numbers in this chat.")
    assert removed_notice(card, "email").endswith("ID numbers by email.")
    assert handoff_lead(CODE_LOCKED, "chat") == (
        "That code doesn't match either, and that was the last of the 5 attempts, so I can't "
        "verify your account in this chat."
    )
    assert (handoff_lead(CODE_LOCKED, "email") or "").endswith("verify your account by email.")
    assert handoff_lead("The customer asked for a person.", "email") is None
