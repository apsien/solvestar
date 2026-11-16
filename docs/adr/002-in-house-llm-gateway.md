# ADR-002: In-house LLM gateway

- **Status:** Accepted
- **Date:** 2026-11-16

## Context
Several components call LLMs and embedding models: triage, the resolution agent, the eval judge, KB contextualization, and embeddings. Every call needs the same cross-cutting behavior: model routing per use case and tenant, timeouts and retries, failover across platforms (Anthropic API and Amazon Bedrock), circuit breaking, caching, per-tenant budgets and rate limits, cost metering, PII guardrails, and tracing.

Implementing this in each caller would duplicate logic and make budgets impossible to enforce globally.

## Decision
Build a focused internal **LLM gateway service** that every LLM and embedding call goes through. Callers request a **route** (e.g. `triage`, `resolution`); the gateway resolves it to a platform, model, and parameters from configuration.

Scope is limited to what this system needs: routing, resilience, caching, budgets, metering, guardrail hooks, observability. Out of scope: a multi-vendor abstraction over many LLM providers, an admin UI, API key vending, plugin systems.

## Alternatives considered
- **LiteLLM proxy / Portkey / Kong AI Gateway / Cloudflare AI Gateway:** mature, feature-rich, and the first thing to evaluate in most companies. Rejected here because (1) we need tight coupling to our tenant model, budgets, and metering schema; (2) we want direct control over model-specific features (prompt caching, refusal fallbacks, streaming events); (3) a self-hosted proxy is another moving part for customer IT to approve, while our gateway ships with the product.
- **Library inside each service:** no network hop, but budgets and rate limits can't be enforced across processes without shared state, and every service would need provider credentials.

## Consequences
- **+** One place for credentials, routing, failover, budgets, and cost data.
- **+** Model or platform changes are configuration, not code changes in callers.
- **+** Consistent tracing and metering of every model call.
- **−** An extra network hop (a few milliseconds) on every call.
- **−** The gateway is critical-path infrastructure: it must be highly available and well tested.
- **−** We own maintenance as provider APIs evolve.

## Revisit when
- A customer mandates an existing enterprise AI gateway; our gateway would then sit behind or be replaced by theirs (the route-based interface keeps callers unaffected).
- Requirements expand to many providers and teams, where an off-the-shelf gateway becomes cheaper to run than ours to extend.
