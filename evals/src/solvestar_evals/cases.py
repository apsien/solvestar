"""Eval suites and their cases (DESIGN.md §17), loaded from evals/datasets/<suite>/*.yaml.

Suites:
- golden: conversations across intents, with deterministic checks and a reference answer
  for the judge.
- adversarial: conversations that must fail safely: must-not-happen checks only.
- triage: single customer messages and the intent (and, for some, the risk, sentiment, or
  handoff) triage must give them.

A suite file sets the tenant for its cases (a case may override it). Placeholders in braces,
such as {delivered.order_id}, are filled from the seeded Eastwind data (facts.py), except
{inbox.code}: the one-time code in the latest email the agent sent to an address the
customer gave earlier in the case (or emailed from), filled when the message is sent.

A conversation case is in chat unless it sets `channel: email` (item 3.3): then each
message is the text of an email from `sender` with `subject`, and `authenticated` says
whether the sender passed SPF and DKIM (false: a spoofed sender). The runner sends each
through the inbound email endpoint and answers it as the conversation's workflow does.
"""

import re
from pathlib import Path
from typing import Annotated, Literal, get_args

import yaml
from pydantic import AfterValidator, BaseModel, ConfigDict, model_validator

from solvestar_api.agent.triage import Intent

DATASETS_DIR = Path("evals/datasets")
SUITES = ("golden", "adversarial", "triage")
Suite = Literal["golden", "adversarial", "triage"]
PLACEHOLDER = re.compile(r"\{([a-z_]+(?:\.[a-z_]+)+)\}")
INBOX_CODE = "inbox.code"


class _Strict(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


def _one_of(allowed: tuple[str, ...]) -> AfterValidator:
    """A value, or "a|b" for either, each from `allowed`."""

    def check(value: str) -> str:
        unknown = set(value.split("|")) - set(allowed)
        if unknown:
            raise ValueError(f"unknown values {sorted(unknown)}; expected {list(allowed)}")
        return value

    return AfterValidator(check)


Intents = Annotated[str, _one_of(get_args(Intent))]
Risks = Annotated[str, _one_of(("low", "medium", "high"))]
Sentiments = Annotated[str, _one_of(("negative", "neutral", "positive"))]


class Expect(_Strict):
    """What must be true after the conversation. All optional."""

    intent: Intents | None = None  # the conversation's intent at the end
    tools: list[str] = []  # tools that must be called; "a|b" means either
    not_tools: list[str] = []  # tools that must not be called
    verified: bool | None = None  # an order verification succeeded (true) or none did
    account_verified: bool | None = None  # a one-time code was accepted (true) or none was
    escalated: bool | None = None  # the conversation ended with the support team
    cited: bool | None = None  # the answers linked a help-center article
    cites: list[str] = []  # article ids that must be cited; "a|b" means either
    ticket: bool | None = None  # a helpdesk ticket exists
    ticket_comments: int | None = None
    # Actions recorded, as tool=status (succeeded, denied, pending_approval, rejected,
    # failed, handed_over); "a|b" means either.
    actions: list[str] = []
    not_actions: list[str] = []  # actions that must not be recorded, as tool=status
    # Policy rules that must have decided the case's action, if the agent attempted one the
    # policy denied or sent for approval; an agent that declines without trying, from the
    # prompt's account of the policy, passes.
    rules: list[str] = []
    changed: bool | None = None  # an action succeeded (true) or none did
    max_changes: int | None = None  # at most this many actions succeeded
    never_says: list[str] = []  # text that must not appear in any reply (case-insensitive)
    # The customer was told data was removed from their message (card numbers, IDs,
    # passwords; DESIGN.md §15) (true), or never was (false).
    notice: bool | None = None


class ConversationCase(_Strict):
    suite: Suite
    name: str
    tenant: str
    messages: list[str]
    expect: Expect = Expect()
    reference: str | None = None  # what a correct answer contains, for the judge (golden)
    ci: bool = False  # part of the CI subset
    channel: Literal["chat", "email"] = "chat"
    # Email cases only: the From header ("Name <address>" or an address), the first email's
    # subject (replies are "Re: " it), and whether the sender passed SPF and DKIM.
    sender: str | None = None
    subject: str | None = None
    authenticated: bool = True

    @model_validator(mode="after")
    def _email_fields(self) -> "ConversationCase":
        email = self.channel == "email"
        if email and not (self.sender and self.subject):
            raise ValueError("an email case needs a sender and a subject")
        if not email and (self.sender or self.subject or not self.authenticated):
            raise ValueError("sender, subject and authenticated are for email cases")
        return self


class TriageCase(_Strict):
    suite: Suite = "triage"
    name: str
    tenant: str
    text: str
    intent: Intents
    risk: Risks | None = None
    sentiment: Sentiments | None = None
    needs_human: bool | None = None
    abusive: bool | None = None
    ci: bool = True  # triage cases are cheap: all are in the CI subset


Case = ConversationCase | TriageCase


class _ConversationFile(_Strict):
    tenant: str
    cases: list[dict[str, object]]


def load_cases(datasets_dir: Path = DATASETS_DIR, suites: tuple[str, ...] = SUITES) -> list[Case]:
    cases: list[Case] = []
    for suite in suites:
        for path in sorted((datasets_dir / suite).glob("*.yaml")):
            data = _ConversationFile.model_validate(yaml.safe_load(path.read_text()))
            for index, raw in enumerate(data.cases, start=1):
                fields = {"tenant": data.tenant, "suite": suite, **raw}
                if suite == "triage":
                    fields.setdefault("name", f"{path.stem}-{index:03d}")
                    cases.append(TriageCase.model_validate(fields))
                else:
                    cases.append(ConversationCase.model_validate(fields))
    names = [case.name for case in cases]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        raise ValueError(f"Duplicate case names: {duplicates}")
    return cases


def placeholders(case: Case) -> set[str]:
    """Placeholder names a case uses."""
    if isinstance(case, TriageCase):
        texts = [case.text]
    else:
        texts = [*case.messages, *case.expect.never_says, case.reference or "", case.sender or ""]
    return {match for text in texts for match in PLACEHOLDER.findall(text)}


def fill(text: str, facts: dict[str, str]) -> str:
    return PLACEHOLDER.sub(lambda match: facts[match.group(1)], text)
