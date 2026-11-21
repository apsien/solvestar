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
| `account` | One-time code sent to an email address on file | Account actions |

- Verification state is enforced by the **action executor and tools in code**, not by the model.
- Attempts are rate-limited, locked out after repeated failures, and audited.
- The demo includes an inbox page showing one-time codes sent to synthetic customers.
- **Update (item 3.2):** by email, order-level verification needs the sender to be the order's email and to pass SPF and DKIM, as the delivery reports (the results are part of the signed delivery, never read from the email). A sender that doesn't is told so before the order is looked at, so nothing about the order is revealed and it isn't a failed attempt; a one-time code, answered by reply, works as in chat.
- **Update (item 2.1):** the code can be requested with just an email address, without an order verified first, so a customer without an order number can still verify. The answer is the same whether or not the address is on an account, so it reveals nothing. Signing in from the brand's website (a signed identity token for logged-in shoppers) became a per-customer integration, chosen once a customer's sign-in system is known (DESIGN.md §14.2): not every store can sign tokens, and the method depends on how its site signs people in.

## Alternatives considered
- **Always require login:** strongest, but blocks anonymous help and email support.
- **Verify everyone up front:** unnecessary friction for simple questions.
- **Knowledge-based questions (e.g. last purchase amount):** weak; easily guessed or researched.
- **SMS one-time codes:** adds telephony setup and cost; email is sufficient for initial scope (SMS is a stretch goal).

## Consequences
- **+** Low friction for most requests; strong protection for risky ones.
- **+** Enforcement in code resists prompt-injection attempts to skip verification.
- **−** Email-based codes depend on the customer's email account security.
- **−** Letting signed-in shoppers skip the code requires work from the customer's web team, different for each sign-in system.

## Revisit when
- Customers require stronger factors (passkeys, SMS, authenticator apps) or regulatory requirements change.
