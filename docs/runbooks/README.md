# Runbooks

One per alert (DESIGN.md §16.5; the rules are in `infra/compose/prometheus/rules/alerts.yml`). Each alert's `runbook_url` points here. Locally, alerts arrive by email in Mailpit (http://localhost:8025); the dashboards are in Grafana (http://localhost:3001, folder SolveStar).

| Alert | Severity | Runbook |
|---|---|---|
| SLOBurnFast, SLOBurnSlow | page, warning | [slo-burn.md](slo-burn.md) |
| ErrorSpike | page | [error-spike.md](error-spike.md) |
| LLMFallbackRate, LLMCircuitOpen | warning, page | [llm-degradation.md](llm-degradation.md) |
| BudgetNearlyUsed, BudgetUsedUp | warning, page | [budget.md](budget.md) |
| EscalationAnomaly | warning | [escalation-anomaly.md](escalation-anomaly.md) |
| PolicyAnomaly | warning | [policy-anomaly.md](policy-anomaly.md) |
| EmailBacklog | page | [email-backlog.md](email-backlog.md) |
| WorkflowFailures | page | [workflow-failures.md](workflow-failures.md) |
| McpToolNotAsReviewed | page | [mcp-tools.md](mcp-tools.md) |

Page: someone acts now. Warning: someone looks the same day.
