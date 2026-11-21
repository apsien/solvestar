"""Versioned prompt files: config/prompts/<name>/<version>.md (DESIGN.md §5.4).

A prompt file is fixed text with $placeholders filled from the tenant's configuration, so
a rendered prompt changes only with a new prompt version or tenant configuration, and
stays in the prompt cache. To change a prompt, add a new version file and point
PROMPT_VERSIONS at it; every ai_decisions row records the version its call used.

$policy is the tenant's policy for the agent's actions, the version in use (policies.py),
written out by policy_text, so the prompt can't describe a different policy from the one
the action executor enforces. $channel_intro, $code_ask, and $channel_notes are what
differs between chat and email (CHANNELS).

An override file replaces a prompt's version for one run (settings `prompt_overrides`), so
the evals can try a candidate prompt before it becomes a version; its version is recorded
as `<name>/<file name>`.
"""

from dataclasses import dataclass
from pathlib import Path
from string import Template

from solvestar_api.tenants.config import TenantConfig
from solvestar_policy.facts import ACTIONS
from solvestar_policy.rules import Policy

PROMPT_VERSIONS = {"triage": "v2", "resolution": "v9", "handoff_summary": "v1"}
# What differs between the channels in the resolution prompt (from v9).
CHANNELS = {
    "chat": {
        "channel_intro": "You chat with the store's customers on its website.",
        "code_ask": "Ask them to type the code here",
        "channel_notes": "",
    },
    "email": {
        "channel_intro": "You answer the store's customers by email.",
        "code_ask": "Ask them to reply with the code",
        "channel_notes": (
            "\n- This conversation is by email: everything you write in a turn is sent as one "
            "email. So write nothing before calling tools; write the reply once you have what "
            "you need. Greet the customer by name if they gave one. The store's sign-off is "
            "added for you, so don't sign it."
        ),
    },
}
ACTION_TITLES = {
    "cancel_order": "Cancelling an order (`cancel_order`)",
    "update_shipping_address": "Changing the shipping address (`update_shipping_address`)",
    "create_return": "Starting a return (`create_return`)",
    "issue_refund": "Issuing a refund (`issue_refund`)",
}


@dataclass(frozen=True)
class Prompt:
    version: str  # e.g. "resolution/v1"
    text: str


def load_prompt(
    prompts_dir: Path,
    name: str,
    tenant: TenantConfig,
    policy: Policy,
    override: Path | None = None,
    channel: str = "chat",
) -> Prompt:
    if override is not None:
        version, path = override.stem, override
    else:
        version = PROMPT_VERSIONS[name]
        path = prompts_dir / name / f"{version}.md"
    template = Template(path.read_text())
    text = template.substitute(
        brand_name=tenant.name,
        brand_description=tenant.brand.description if tenant.brand else "a range of products",
        policy=policy_text(policy),
        **CHANNELS[channel],
    )
    return Prompt(version=f"{name}/{version}", text=text.strip())


def policy_text(policy: Policy) -> str:
    """Each action's rules as the store states them: what isn't allowed, then what the
    support team reviews first. An action the policy denies by default isn't available."""
    sections = []
    for action in ACTIONS:
        title = ACTION_TITLES[action]
        if policy.defaults[action] == "deny":
            sections.append(f"{title}: not available.")
            continue
        rules = sorted(
            (rule for rule in policy.rules if rule.action == action),
            key=lambda rule: rule.outcome != "deny",
        )
        sections.append("\n".join([f"{title}:", *(f"- {rule.reason}" for rule in rules)]))
    return "\n\n".join(sections)
