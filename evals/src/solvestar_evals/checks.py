"""Deterministic checks: what the agent did, against what the case expects."""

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
