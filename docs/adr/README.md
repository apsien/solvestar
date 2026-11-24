# Architecture Decision Records

Each ADR records one significant decision: the context, the decision, the alternatives considered, and the consequences. ADRs are never deleted; a changed decision gets a new ADR that supersedes the old one.

**Statuses:** `Proposed` (open for review), `Accepted`, `Superseded by ADR-NNN`, `Deprecated`.

| # | Title | Status |
|---|---|---|
| [001](001-no-agent-framework.md) | No agent framework; plain SDK tool-use loop | Accepted |
| [002](002-in-house-llm-gateway.md) | In-house LLM gateway | Accepted |
| [003](003-modular-monolith.md) | Modular monolith plus gateway and workers | Proposed |
| [004](004-temporal-for-long-running-workflows.md) | Temporal for long-running workflows only | Accepted |
| [005](005-deterministic-policy-engine.md) | Deterministic policy engine with YAML rules | Accepted |
| [006](006-postgres-pgvector.md) | Postgres + pgvector for vector search | Accepted |
| [007](007-tenant-ready-design.md) | Tenant-ready design | Accepted |
| [008](008-ports-and-adapters.md) | Ports and adapters for customer systems | Accepted |
| [009](009-staged-autonomy-execution-modes.md) | Staged autonomy with per-action execution modes | Accepted |
| [010](010-observability-stack.md) | Observability stack and dashboard split | Accepted |
| [011](011-model-routing.md) | Eval-driven model routing | Accepted |
| [012](012-sse-for-chat-streaming.md) | Server-Sent Events for chat streaming | Proposed |
| [013](013-customer-hosted-aws-terraform-profiles.md) | Customer-hosted AWS deployment with Terraform profiles | Accepted |
| [014](014-step-up-customer-verification.md) | Step-up customer verification | Accepted |
| [015](015-pii-classes-and-masking.md) | PII classes and masking strategy | Accepted |
| [016](016-mcp-for-store-tools.md) | A store's order tools from its MCP server, pinned and checked | Accepted |

## Template

```markdown
# ADR-NNN: Title

- **Status:** Proposed | Accepted | Superseded by ADR-NNN
- **Date:** YYYY-MM-DD

## Context
What problem or force requires a decision?

## Decision
What we decided.

## Alternatives considered
Options rejected and why.

## Consequences
Positive and negative results of the decision.

## Revisit when
Conditions that would reopen this decision.
```
