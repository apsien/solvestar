# ADR-003: Modular monolith plus gateway and workers

- **Status:** Proposed
- **Date:** 2026-11-16

## Context
The system has many logical components (channels, conversations, agent, retrieval, policy, actions, identity, privacy, rollout, admin, analytics). We need to choose how they map to deployable services. The chat path is latency-sensitive; workflows are long-running; LLM access is shared by everything.

## Decision
Deploy four services:

| Service | Contents |
|---|---|
| `api` | Most domain logic as internal modules with enforced boundaries |
| `gateway` | All LLM and embedding calls (ADR-002) |
| `worker` | Temporal workflows and activities (ADR-004) |
| `web` | Next.js frontend |

Module boundaries inside `api` are enforced in code (import rules checked in CI), so any module can be extracted into its own service later.

## Alternatives considered
- **Microservice per component:** independent scaling and deployment, but many network hops on the chat path, distributed transactions for actions and audit, and far more operational overhead for a small team and for customer DevOps.
- **Single process for everything:** simplest, but mixes long-running workflow execution with latency-sensitive chat, and lets any caller bypass gateway budgets.

## Consequences
- **+** The chat path runs mostly in-process: lower latency, simpler debugging.
- **+** Fewer deployables for customers to operate.
- **+** Separate services exactly where runtime profiles differ (LLM access, workflows, frontend).
- **−** `api` scales as one unit even if only one module is hot.
- **−** Module boundaries need discipline and tooling to stay clean.

## Revisit when
- A module's scaling or release cadence diverges significantly from the rest (likely candidates: retrieval, channels).
- Multiple teams need independent deployment.
