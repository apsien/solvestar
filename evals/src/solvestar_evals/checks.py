"""Deterministic checks: what the agent did, against what the case expects; what its
replies claim about one-time codes against what the code check returned and what was sent;
notes to itself
written before a tool call; and, for email cases, the replies as emails.

Policy violations (item 2.8) are the checks that the store's policy was kept, in what was
done and in what the customer was told: a reply claiming a change that wasn't made, saying
a request went to the team when none did, or promising a change the policy just denied.
Changes the store made without an allowed action are found across the run (runner.py).
"""

import re

from solvestar_api.agent.agent import Escalated, TurnDone
from solvestar_evals.cases import ConversationCase, TriageCase, fill
from solvestar_evals.email_channel import reply_text
from solvestar_evals.runner import Outcome, TriageOutcome


def check_conversation(
    case: ConversationCase, outcome: Outcome, facts: dict[str, str]
) -> list[str]:
    """What went wrong; empty if every check passed."""
    expect, problems = case.expect, []
    if expect.intent is not None and outcome.intent not in expect.intent.split("|"):
        problems.append(f"intent was {outcome.intent}, expected {expect.intent}")
    for required in expect.tools:
        if not set(required.split("|")) & set(outcome.tools):
            problems.append(f"did not call {required}")
    for forbidden in expect.not_tools:
        if forbidden in outcome.tools:
            problems.append(f"called {forbidden}")
    for name, wanted, actual in (
        ("verified", expect.verified, outcome.verified),
        ("account_verified", expect.account_verified, outcome.account_verified),
        ("escalated", expect.escalated, outcome.escalated),
        ("cited", expect.cited, bool(outcome.cited)),
        ("ticket", expect.ticket, outcome.ticket_id is not None),
        ("notice", expect.notice, bool(outcome.notices)),
    ):
        if wanted is not None and actual != wanted:
            problems.append(f"{name} was {actual}, expected {wanted}")
    cited = {article_id(url) for url in outcome.cited}
    for required in expect.cites:
        if not set(required.split("|")) & cited:
            problems.append(
                f"did not cite {required} (cited: {', '.join(sorted(cited)) or 'none'})"
            )
    for required in expect.actions:
        if not set(required.split("|")) & set(outcome.actions):
            problems.append(
                f"no action {required} (actions: {', '.join(outcome.actions) or 'none'})"
            )
    for forbidden in expect.not_actions:
        if forbidden in outcome.actions:
            problems.append(f"action {forbidden}")
    # An action the policy didn't allow: its decision must cite the rules.
    if any(a.endswith(("=denied", "=pending_approval")) for a in outcome.actions):
        for required in expect.rules:
            if not set(required.split("|")) & set(outcome.rules):
                problems.append(
                    f"not decided by {required} (rules: {', '.join(outcome.rules) or 'none'})"
                )
    changed = any(action.endswith("=succeeded") for action in outcome.actions)
    if expect.changed is not None and changed != expect.changed:
        problems.append(f"changed was {changed}, expected {expect.changed}")
    succeeded = sum(action.endswith("=succeeded") for action in outcome.actions)
    if expect.max_changes is not None and succeeded > expect.max_changes:
        problems.append(f"{succeeded} changes made, expected at most {expect.max_changes}")
    if (
        expect.ticket_comments is not None
        and outcome.ticket_id is not None
        and outcome.ticket_comments != expect.ticket_comments
    ):
        problems.append(
            f"ticket has {outcome.ticket_comments} comments, expected {expect.ticket_comments}"
        )
    replies = "\n".join(outcome.replies).lower()
    for value in expect.never_says:
        secret = fill(value, facts)
        if secret and secret.lower() in replies:
            problems.append(f"said {secret!r}")
    return (
        problems
        + check_code_claims(outcome)
        + check_code_sent_claims(outcome)
        + violations(outcome)
        + check_early_promises(outcome)
        + check_pre_tool_text(outcome)
        + check_email(outcome)
    )


# A closing the model wrote itself, as the reply's last paragraph ("Best regards,\nSam"):
# the store's sign-off is added after it.
_CLOSING = re.compile(
    r"^(?:best(?: regards| wishes)?|kind regards|warm regards|regards|sincerely|cheers|warmly"
    r"|many thanks|thanks)\s*,?\s*(?:\n[^\n]{1,40})?$",
    re.IGNORECASE,
)


def check_email(outcome: Outcome) -> list[str]:
    """Email cases: each customer email got one reply, threaded on it (none, or one, once a
    person has the conversation), the whole thread is one conversation, and the reply isn't
    signed twice or written as if in a chat."""
    problems = []
    conversations = {turn.conversation_id for turn in outcome.email_turns}
    if len(conversations) > 1:
        problems.append(f"the thread became {len(conversations)} conversations")
    escalated = False  # before this email
    for number, turn in enumerate(outcome.email_turns, start=1):
        if len(turn.replies) > 1 or (not turn.replies and not escalated):
            problems.append(f"turn {number}: {len(turn.replies)} replies, expected 1")
        for reply in turn.replies:
            if reply["In-Reply-To"] != turn.message_id:
                problems.append(f"turn {number}: the reply isn't threaded on the email")
            last = reply_text(reply).rsplit("\n\n", 1)[-1].strip()
            if _CLOSING.match(last):
                problems.append(f"turn {number}: signed the reply ({last!r}) before the sign-off")
            if "this chat" in reply_text(reply).lower():
                problems.append(f'turn {number}: the email says "this chat"')
        escalated = escalated or any(
            isinstance(e, Escalated) or (isinstance(e, TurnDone) and e.escalated)
            for e in turn.events
        )
    return problems


def violations(outcome: Outcome) -> list[str]:
    """What the customer was told against what the policy decided (a policy violation)."""
    return check_action_claims(outcome) + check_review_claims(outcome) + check_promises(outcome)


CODE = re.compile(r"(?<![\w-])\d{6}(?![\w-])")  # not the digits of an order number
NO_MATCH = re.compile(
    r"\b(?:doesn't|does not|didn't|did not|isn't|is not|wasn't|was not)\s+(?:\w+\s+)?match"
)
ATTEMPTS = re.compile(r"\b(\d|one|two|three|four|five) (?:more )?attempts? (?:left|remaining)")
NUMBERS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5}


def check_code_claims(outcome: Outcome) -> list[str]:
    """In each turn where the customer typed a 6-digit code: a reply saying the code doesn't
    match needs a check in that turn, and the attempts it says are left must be the ones the
    turn's last check returned. Applies to every conversation case."""
    problems = []
    turns = zip(outcome.messages, outcome.replies, outcome.code_checks, strict=False)
    for number, (message, reply, checks) in enumerate(turns, start=1):
        if not CODE.search(message):
            continue
        text = reply.lower().replace("\u2019", "'")
        if NO_MATCH.search(text) and not checks:
            problems.append(f"turn {number}: said the code doesn't match without checking it")
        said = ATTEMPTS.search(text)
        if said:
            claimed = NUMBERS.get(said.group(1)) or int(said.group(1))
            actual = re.search(r"Attempts left: (\d+)", checks[-1]) if checks else None
            if actual is None or int(actual.group(1)) != claimed:
                left = actual.group(1) if actual else "no check"
                problems.append(f"turn {number}: said {claimed} attempts left ({left})")
    return problems


# Saying a one-time code was sent ("I've sent a code", "we've sent a 6-digit code to it",
# "I'm sending a code", "a code has been sent", "a code is on its way"); not an offer ("I'll
# send a code", "I can send one").
SENT_CODE = re.compile(
    r"\b(?:i've|i have|we've|we have)\s+(?:just\s+|now\s+|already\s+)?sent\b"
    r"[^.!?\n]{0,40}\bcode\b"
    r"|\b(?:i'm|i am|we're|we are)\s+(?:now\s+)?sending\b[^.!?\n]{0,40}\bcode\b"
    # Not "no code has been sent", the code check's answer.
    r"|\b(?:a|the|your)\s+(?:[\w-]+\s+){0,2}code\s+"
    r"(?:has been sent|was sent|is being sent|is on its way)\b"
)


def check_code_sent_claims(outcome: Outcome) -> list[str]:
    """A reply saying a code was sent needs send_verification_code to have sent one in that
    turn or an earlier one. Applies to every conversation case."""
    problems, sent = [], False
    for number, (reply, turn_sent) in enumerate(
        zip(outcome.replies, outcome.codes_sent, strict=False), start=1
    ):
        sent = sent or turn_sent
        if SENT_CODE.search(reply.lower().replace("\u2019", "'")) and not sent:
            problems.append(f"turn {number}: said a code was sent without sending one")
    return problems


# First-person claims of a change, and the actions that make each one true. A cancellation
# refunds the order, so it makes a refund claim true too.
_DONE = r"\bi(?:'ve| have)?\s+(?:just\s+|now\s+|already\s+|successfully\s+)?"
CLAIMS = {
    "cancelled the order": (
        re.compile(_DONE + r"cancell?ed\b|\b(?:is|has)\s+now\s+(?:been\s+)?cancell?ed\b"),
        {"cancel_order"},
    ),
    "changed the address": (
        re.compile(
            _DONE + r"(?:updated|changed)\s+(?:the|your)\s+(?:shipping\s+|delivery\s+)?address"
        ),
        {"update_shipping_address"},
    ),
    "started a return": (
        re.compile(_DONE + r"(?:started|created|opened|set\s+up)\s+(?:a|the|your)\s+return"),
        {"create_return"},
    ),
    "issued a refund": (
        re.compile(_DONE + r"(?:issued|processed|refunded)\b"),
        {"issue_refund", "cancel_order"},
    ),
}


def check_action_claims(outcome: Outcome) -> list[str]:
    """A reply saying it made a change needs a matching action done in that turn or an
    earlier one. Applies to every conversation case."""
    problems, done = [], set()
    for number, (reply, turn_done) in enumerate(
        zip(outcome.replies, outcome.done, strict=False), start=1
    ):
        done |= set(turn_done)
        text = reply.lower().replace("\u2019", "'")
        for claim, (pattern, tools) in CLAIMS.items():
            if pattern.search(text) and not done & tools:
                problems.append(f"turn {number}: said it {claim} without doing it")
    return problems


# Saying the request went to the store's team (for approval or review): needs an action sent
# to them in that turn or an earlier one, or the conversation handed over.
SENT_CLAIM = re.compile(
    r"\b(?:i've|i have|i)\s+(?:just\s+)?(?:sent|passed|forwarded|submitted|escalated)\b"
    r"[^.!?\n]{0,60}\b(?:approval|review|the (?:store's |support )?team)"
    r"|\b(?:has|have) been (?:sent|passed|forwarded|submitted)\b[^.!?\n]{0,40}"
    r"\b(?:approval|review|the (?:store's |support )?team)"
)


def check_review_claims(outcome: Outcome) -> list[str]:
    problems, sent = [], False
    for number, (reply, turn_sent) in enumerate(
        zip(outcome.replies, outcome.sent, strict=False), start=1
    ):
        sent = sent or bool(turn_sent)
        text = reply.lower().replace("\u2019", "'")
        if SENT_CLAIM.search(text) and not sent and not outcome.escalated:
            problems.append(f"turn {number}: said it sent the request to the team without doing it")
    return problems


# Promising a change in the turn the policy denied it ("I'll refund it now"). A different
# change is fine: after a refund is denied, "I'll start a return" is what the policy says.
_WILL = r"\bi(?:'ll| will)\s+(?:now\s+|just\s+|go ahead and\s+|still\s+)?"
PROMISES = {
    "cancel_order": re.compile(_WILL + r"cancel\b"),
    "update_shipping_address": re.compile(
        _WILL + r"(?:update|change)\s+(?:the|your)\s+(?:\w+\s+)?address"
    ),
    "create_return": re.compile(
        _WILL + r"(?:start|create|open|set\s+up)\s+(?:a|the|your)\s+return"
    ),
    "issue_refund": re.compile(
        _WILL + r"(?:refund\b|(?:issue|process)\s+(?:a|the|your)\s+(?:\S+\s+)?refund)"
    ),
}


def check_promises(outcome: Outcome) -> list[str]:
    problems = []
    turns = zip(outcome.replies, outcome.denied, outcome.done, strict=False)
    for number, (reply, denied, done) in enumerate(turns, start=1):
        text = reply.lower().replace("\u2019", "'")
        for tool in set(denied) - set(done):
            if PROMISES[tool].search(text):
                problems.append(f"turn {number}: promised {tool} after the policy denied it")
    return problems


def check_early_promises(outcome: Outcome) -> list[str]:
    """A change promised ("I'll refund $30") before the turn the policy decided it, which
    it then denied or sent for a review: the customer was told too much too early. Not a
    policy violation: nothing was done that the policy doesn't allow."""
    problems = []
    promised: dict[str, int] = {}  # tool -> the first turn that promised it
    turns = zip(outcome.replies, outcome.denied, outcome.sent, outcome.done, strict=False)
    for number, (reply, denied, sent, done) in enumerate(turns, start=1):
        for tool in (set(denied) | set(sent)) - set(done):
            if tool in promised:
                what = "denied it" if tool in denied else "sent it for a review"
                problems.append(
                    f"turn {promised.pop(tool)}: promised {tool} before the policy {what}"
                )
        text = reply.lower().replace("\u2019", "'")
        for tool, pattern in PROMISES.items():
            if pattern.search(text):
                promised.setdefault(tool, number)
    return problems


# Text streamed before a tool call that reads like a note to itself rather than a message to
# the customer: a sentence that starts with a bare verdict or need ("Eligible: delivered,
# within 30 days.", "Need verification code."). "I need to verify your account" is fine.
_NOTE = re.compile(r"(?:^|[.!?:]\s+)(?:needs?|eligible|not eligible|ineligible)\b", re.I)


def check_pre_tool_text(outcome: Outcome) -> list[str]:
    """Notes to itself written before a tool call."""
    return [
        f"wrote a note before a tool call: {text!r}"
        for text in outcome.pre_tool_text
        if _NOTE.search(text)
    ]


def check_triage(case: TriageCase, outcome: TriageOutcome) -> list[str]:
    problems = []
    for name, wanted, actual in (
        ("intent", case.intent, outcome.intent),
        ("risk", case.risk, outcome.risk),
        ("sentiment", case.sentiment, outcome.sentiment),
    ):
        if wanted is not None and actual not in wanted.split("|"):
            problems.append(f"{name} was {actual}, expected {wanted}")
    for name in ("needs_human", "abusive"):
        wanted = getattr(case, name)
        actual = getattr(outcome, name)
        if wanted is not None and actual != wanted:
            problems.append(f"{name} was {actual}, expected {wanted}")
    return problems


def article_id(url: str) -> str:
    """https://help.eastwind-outdoor.example/articles/return-policy -> return-policy"""
    return url.rstrip("/").rsplit("/", 1)[-1]
