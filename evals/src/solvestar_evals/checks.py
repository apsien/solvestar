"""Deterministic checks: what the agent did, against what the case expects, and what its
replies claim about one-time codes against what the code check returned."""

import re

from solvestar_evals.cases import ConversationCase, TriageCase, fill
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
    ):
        if wanted is not None and actual != wanted:
            problems.append(f"{name} was {actual}, expected {wanted}")
    cited = {article_id(url) for url in outcome.cited}
    for required in expect.cites:
        if not set(required.split("|")) & cited:
            problems.append(
                f"did not cite {required} (cited: {', '.join(sorted(cited)) or 'none'})"
            )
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
    return problems + check_code_claims(outcome)


CODE = re.compile(r"\b\d{6}\b")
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
