# ADR-010: Observability stack and dashboard split

- **Status:** Accepted
- **Date:** 2026-11-16

## Context
We need logs, metrics, traces, LLM-specific tracing (prompts, completions, tokens, cost), dashboards, and alerting. Customers already run their own monitoring tools (Grafana, Datadog, New Relic, CloudWatch) and want our telemetry there. Two audiences need dashboards: engineers/operators and support managers/executives.

## Decision
- **Instrumentation:** OpenTelemetry for traces and metrics; structured JSON logs with trace ids. Vendor-neutral, so customers can route telemetry to their own tools.
- **Default backend:** Prometheus (metrics), Loki (logs), Tempo (traces), Grafana (dashboards and alerts), with dashboards and alert rules as code.
- **LLM tracing:** Langfuse, linked to OpenTelemetry traces by trace id; payloads PII-masked.
- **Dashboard split:** operational dashboards in **Grafana**; business dashboards (KPIs, shadow reports, content gaps) **in the SolveStar web app**.
- Self-hosted in production profiles; managed free tiers allowed in the demo profile (ADR-013).

## Alternatives considered
- **Datadog / New Relic as default:** excellent, but commercial lock-in and cost; customers using them can still receive our OpenTelemetry data.
- **LangSmith for LLM tracing:** capable, but less suited to self-hosting in customer environments; Langfuse is open source and framework-agnostic.
- **All dashboards custom in the web app:** more code, and operators would need to learn our UI instead of using their tools.
- **All dashboards in Grafana:** technical look, limited branding and role-based experience for business users.

## Consequences
- **+** Vendor-neutral telemetry; fits customers' existing tools.
- **+** Dashboards and alerts are versioned and reviewable.
- **+** Business users get a polished, role-aware experience.
- **−** Several components to run when self-hosted (managed options mitigate).
- **−** Two dashboard surfaces to maintain.

## Revisit when
- A customer standardizes on one vendor and wants native integrations beyond OpenTelemetry.
