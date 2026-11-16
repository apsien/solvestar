# ADR-004: Temporal for long-running workflows only

- **Status:** Accepted
- **Date:** 2026-11-16

## Context
Several processes span minutes to days and must survive crashes and deploys:
- Human approval of high-risk actions (may wait hours, then execute).
- Email conversations (retries, deduplication, delayed delivery).
- Escalation timers (notify the customer if no human responds).
- KB ingestion, data retention, deletion requests, long eval runs.

Hand-building these with cron jobs and status columns leads to lost state, duplicate execution, and hard-to-debug edge cases.

## Decision
Use **Temporal** for long-running and failure-sensitive workflows. Keep the **real-time chat loop in plain async code**: it is short-lived, latency-critical, and its state is persisted after every step anyway.

Self-host Temporal (on ECS in AWS, Docker Compose locally) as the default for customer-hosted deployments; Temporal Cloud is a supported option.

## Alternatives considered
- **Celery / RQ:** task queues without native durable waits for human input or long timers; we would build workflow state ourselves.
- **Postgres-backed job queue:** minimal infrastructure, but timers, retries, signals, and visibility would be hand-built.
- **AWS Step Functions:** durable and managed, but ties workflows to AWS and to a JSON state-machine language; local development is weaker.
- **Inngest / Hatchet:** lighter to operate, smaller ecosystems and less enterprise familiarity.
- **Temporal for the chat loop too:** adds latency and complexity to the hottest path for little benefit.

## Consequences
- **+** Durable, resumable workflows with built-in retries, timers, signals, and history.
- **+** Workflow history UI helps support and incident investigation.
- **+** Clear boundary: real-time vs long-running.
- **−** Another service to run (server + database schema), plus learning Temporal's determinism rules.
- **−** Customers' DevOps teams must operate it, or approve Temporal Cloud.

## Revisit when
- Operational cost of self-hosting outweighs benefit for small customers (consider Temporal Cloud or a lighter engine behind the same workflow interfaces).
