# ADR-011: Eval-driven model routing

- **Status:** Accepted
- **Date:** 2026-11-16

## Context
Different steps have different quality, latency, and cost needs. Triage runs on every message and must be fast and cheap. Resolution needs strong reasoning and reliable tool use. Eval judging runs at volume. Model prices and capabilities change frequently.

## Decision
- Default routes:
  - **Triage, judging, KB contextualization:** fast model (`claude-haiku-5-5`), low effort.
  - **Resolution:** stronger model (`claude-sonnet-5-5`), effort tuned per intent.
  - **Benchmark:** `claude-opus-5-5` evaluated against the default on the full eval suite.
- Routes are **configuration** in the gateway (ADR-002), overridable per tenant.
- Routing changes are made only with **eval evidence**: quality gates must hold, and cost per resolved conversation (not per request) is compared.
- The same model is available on two platforms (Anthropic API and Amazon Bedrock) for failover and for customers that require Bedrock.

## Alternatives considered
- **Strongest model everywhere:** highest quality, but cost and latency are unnecessary for triage.
- **Cheapest model everywhere:** lower cost, but resolution quality and tool-use reliability suffer.
- **Dynamic per-request difficulty routing (a classifier picks the model):** promising, but adds complexity; can be layered on later once evals show where it pays off.

## Consequences
- **+** Cost and latency matched to each step.
- **+** Model upgrades become eval-backed configuration changes.
- **+** Published comparison (quality vs cost per resolution) is itself a deliverable.
- **−** Multiple models mean multiple prompt caches and prompts tuned per model.
- **−** Eval suite must be maintained to keep routing decisions trustworthy.

## Revisit when
- New models change the quality/cost frontier.
- Evals show a cheaper configuration (e.g. stronger model at lower effort) matches quality.
