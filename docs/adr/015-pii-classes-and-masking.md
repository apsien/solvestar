# ADR-015: PII classes and masking strategy

- **Status:** Accepted
- **Date:** 2026-11-16

## Context
A support system handles personal data by necessity: names, emails, addresses, order details. Customers sometimes share data that should never be stored (card numbers, government IDs, passwords). Data flows to several places: the database, LLM providers, logs, traces, LLM-tracing tools, analytics, and eval datasets. Each needs a clear rule.

## Decision
Classify data into three classes, each with fixed handling:

| Class | Examples | Handling |
|---|---|---|
| **Prohibited** | Card numbers, government IDs, passwords | Masked on arrival; never stored; never sent to an LLM; customer told not to share |
| **Personal** | Name, email, phone, address, order ids | Encrypted at rest (field-level for contact fields); sent to the LLM only when the task needs it, otherwise replaced with placeholders; always masked in logs and traces |
| **Operational** | Intents, metrics, costs | Unrestricted within the tenant |

- Detection with **Microsoft Presidio** plus custom recognizers (Luhn-validated card numbers, order-id formats).
- Masking is applied in one shared library used by ingestion, telemetry exporters, and eval dataset builders.
- Per-tenant retention (default: messages anonymized after 180 days) and a deletion workflow for data-subject requests.
- **Update (item 2.7 part A):** prohibited data is detected with SolveStar's own rules (`libs/pii`), not Presidio: for cards, government ids, and passwords Presidio's detectors are patterns as well, and it would bring a large dependency (and a language model) for no gain. Presidio stays an option if names or addresses ever need detecting. DESIGN.md §15 has the rules and where they apply.
- **Update (item 2.7 part B):** emails and phone numbers are found with the same kind of rules. They're masked for good in logs, content gaps, and audit details; in messages they're placeholders with the values encrypted, and the model's transcript and action arguments are encrypted whole (Fernet, one key per deployment). The model still gets the personal data its task needs, rather than placeholders: it needs the email it verifies with and the address it changes, and restoring placeholders in its tool calls and streamed replies would add complexity for no gain in what it sees. Names and street addresses in free text aren't detected.

## Alternatives considered
- **No masking (trust the LLM provider and access controls):** simplest, but logs and traces leak personal data widely; payment card data would bring the system into PCI scope.
- **Mask everything before the LLM:** maximal privacy, but the agent can't complete tasks that need contact details (e.g. confirming a shipping address).
- **Commercial DLP services:** strong detection, but data leaves the environment for scanning and adds cost.

## Consequences
- **+** Clear, testable rules per destination.
- **+** Keeps payment card data out of the system entirely.
- **+** Telemetry is safe to share with operators and vendors.
- **−** Detection is imperfect (false positives mask harmless text; false negatives slip through); monitored and tuned via tests.
- **−** Placeholders add complexity to prompt assembly and response rendering.

## Revisit when
- Entering regulated domains (health, finance) with stricter requirements, or when customers require specific data residency or DLP tooling.
