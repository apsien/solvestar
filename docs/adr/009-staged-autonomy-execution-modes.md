# ADR-009: Staged autonomy with per-action execution modes

- **Status:** Accepted
- **Date:** 2026-11-16

## Context
Customers will not allow an AI to act on their production systems on day one. They need evidence, on their own data, that it makes the same decisions their agents would, and the ability to pull back instantly. Different request types carry different risk (order status vs refunds), so trust must be granted per request type, not all at once.

## Decision
- Every action supports three **execution modes**: `live` (executed), `shadow` (recorded as intended, not executed), `dry_run` (logged only).
- Rollout is controlled per **tenant × intent** with stages: `off` → `shadow` → `assist` → `canary` (percentage of conversations, sticky by conversation id) → `production`.
- Stages and canary percentages are runtime configuration (Postgres, cached in Redis): changes apply within seconds, are audited, and can be reverted instantly.
- Shadow outputs are compared with human decisions (helpdesk data, or simulator labels in the demo) in a shadow comparison report.
- Integration credentials follow the stage: read-only during shadow, write access only after sign-off.

## Alternatives considered
- **Big-bang launch after offline testing:** offline evals don't capture live traffic; one failure damages trust across all intents.
- **Global on/off switch:** too coarse; low-risk intents wait on high-risk ones.
- **Feature flags only (no shadow mode):** no evidence before customer impact.

## Consequences
- **+** Customers see evidence before granting autonomy; strong sales and governance story.
- **+** Instant, granular rollback.
- **+** Same mechanism serves demos (walk through the stages live).
- **−** Every action path must implement all three modes correctly (enforced by the action executor and contract tests).
- **−** Shadow tables and comparison jobs add storage and complexity.

## Revisit when
- Customers want rollout by additional dimensions (channel, customer segment, region).
