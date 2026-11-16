# ADR-014: Step-up customer verification

- **Status:** Accepted
- **Date:** 2026-11-16

## Context
Customers contacting support are often anonymous. Account actions (refunds, address changes, cancellations) must only be performed for the account owner, while general questions should need no friction at all. Attackers may try to social-engineer the agent to act on someone else's order.

## Decision
Verification level is raised only when a request needs it:

| Level | Method | Unlocks |
|---|---|---|
| `none` | n/a | General knowledge-base answers |
| `order` | Order number + email on the order (email channel: sender match + SPF/DKIM) | Order status and tracking |
| `account` | `order` + one-time code sent to the email on file | Account actions |
| `account` (embedded) | Signed identity token (JWT) from the brand's website for logged-in shoppers | Account actions without a code |

- Verification state is enforced by the **action executor and tools in code**, not by the model.
- Attempts are rate-limited, locked out after repeated failures, and audited.
- The demo includes an inbox page showing one-time codes sent to synthetic customers.

## Alternatives considered
- **Always require login:** strongest, but blocks anonymous help and email support.
- **Verify everyone up front:** unnecessary friction for simple questions.
- **Knowledge-based questions (e.g. last purchase amount):** weak; easily guessed or researched.
- **SMS one-time codes:** adds telephony setup and cost; email is sufficient for initial scope (SMS is a stretch goal).

## Consequences
- **+** Low friction for most requests; strong protection for risky ones.
- **+** Enforcement in code resists prompt-injection attempts to skip verification.
- **−** Email-based codes depend on the customer's email account security.
- **−** Signed-token integration requires work from the customer's web team.

## Revisit when
- Customers require stronger factors (passkeys, SMS, authenticator apps) or regulatory requirements change.
