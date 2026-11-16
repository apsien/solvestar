# ADR-007: Tenant-ready design

- **Status:** Accepted
- **Date:** 2026-11-16

## Context
SolveStar is deployed into customers' own environments (ADR-013), where a single customer may run several brands or business units. A future SaaS offering would need multiple customers on shared infrastructure. Adding tenancy to an existing schema and codebase later is an expensive migration; full multi-tenant SaaS (isolation tiers, onboarding, billing) is out of scope now.

## Decision
Build **tenant-ready**, not full multi-tenant:
- `tenant_id` on all tenant-owned rows; the repository layer requires a tenant context for every query.
- Per-tenant configuration (KB, policies, tools, model routes, budgets, retention, brand voice) in versioned files.
- Two tenants in the demo (Eastwind Outdoor, Eastwind Home) to prove it works.
- Cross-tenant isolation tests in CI.

Not included: self-service onboarding, billing, per-tenant databases, tenant admin UI. Postgres row-level security is documented as a hardening option.

## Alternatives considered
- **Single-tenant only:** simplest now; costly migration later and no multi-brand support.
- **Full multi-tenant SaaS:** complete, but large scope unrelated to the core value of the product.

## Consequences
- **+** Multi-brand customers supported out of the box.
- **+** Keeps the SaaS path open without a schema migration.
- **+** Per-tenant config makes customer onboarding mostly configuration.
- **−** Every query and cache key must carry tenant context (enforced by the repository layer and tests).
- **−** Slightly more complexity than single-tenant for single-brand customers.

## Revisit when
- Moving to a SaaS offering: add RLS, tenant admin, onboarding, billing, and stronger isolation tiers.
