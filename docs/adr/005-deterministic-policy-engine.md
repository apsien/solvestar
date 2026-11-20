# ADR-005: Deterministic policy engine with YAML rules

- **Status:** Accepted
- **Date:** 2026-11-16

## Context
The agent can take actions with real consequences: refunds, cancellations, address changes. Each customer has its own rules (refund windows, approval thresholds, verification requirements). Customers must be able to trust that the AI never exceeds them, and auditors must be able to see why an action was allowed.

Relying on the model to follow policies written in the prompt is not sufficient: models can misread rules, be manipulated by prompt injection, or act on incorrect facts.

## Decision
All actions pass through a **deterministic policy engine**: a pure library (no I/O, no LLM) that evaluates a proposed action against tenant rules and returns `allow`, `require_approval`, or `deny`, with the rule ids and a human-readable reason.

- Rules are **versioned YAML per tenant**, validated in CI and covered by table-driven tests.
- **Facts are computed by code** from adapter data (e.g. `days_since_delivery`), never taken from the model's claims.
- Precedence: any `deny` wins, then `require_approval`, else the configured default.
- Policies are also described to the model in the prompt, so it usually proposes compliant actions, but the engine is the enforcement point.
- **Update (item 2.2):** a rule that would fire but depends on a fact not known for this order (for example the days since delivery of an undelivered item) requires approval; it never quietly allows. The verification level an action needs is a rule in each tenant's policy, so each tenant sets it; the action executor (2.3) still checks that the order belongs to the verified customer. Policies live in `config/tenants/<tenant>/policy.yaml`; the `policies` table waits for the admin console (2.6).
- **Update (item 2.6):** admins edit their store's policy in the console; each save is a new version in the `policies` table, and the policy in use is the higher version of the file and the latest save. It is evaluated by the same code, validated the same way, and read for each turn (DESIGN.md §8). DESIGN.md §8 lists the facts and operators, and §8.1 explains why rules decide rather than the model.

## Alternatives considered
- **Policies in the prompt only:** simple, but not enforceable or auditable.
- **LLM-as-judge for policy:** flexible for fuzzy rules, but non-deterministic and itself vulnerable to manipulation.
- **General policy engines (OPA/Rego, Cedar):** powerful, but a new language for support-operations staff and more than our rules need. Our YAML maps closely to how support managers already describe policies.
- **Hard-coded rules:** fast to write, but every customer change becomes a code change.

## Consequences
- **+** Guaranteed enforcement; same input always yields the same decision.
- **+** Every decision is auditable with rule ids and policy version.
- **+** Support operations can review and change rules without engineering (with validation).
- **+** Policies are testable in evals and in isolation.
- **−** Fuzzy policies ("use judgment for loyal customers") must be turned into explicit facts and thresholds, or routed to human approval.
- **−** The rule language must stay small to remain understandable.

## Revisit when
- Rules grow complex enough (nested conditions, cross-entity logic) that a standard engine like Cedar or OPA becomes the simpler choice.
