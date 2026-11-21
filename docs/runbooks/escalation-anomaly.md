# Escalation anomaly (EscalationAnomaly)

**What it means:** a tenant's share of turns handed to a person over the last hour is more than 3 standard deviations from its last 7 days, for 15 minutes: much higher (the AI struggles) or much lower (it may not hand over when it should).

**Look at:**
- Grafana → SolveStar → **Agent quality**: escalations by reason (`customer_asked`, `abusive`, `high_risk` from triage; `model`, the model's own; `action`, an action's policy; `system`, a limit or failure), turns by intent and outcome, tool errors.
- The console's escalations for the tenant: the handoff summaries say why.
- Langfuse: the conversations' model calls.

**Likely causes:**
- `system` up: the model platform failing (see [llm-degradation.md](llm-degradation.md)), the budget used up (see [budget.md](budget.md)), tools failing (the store's API down).
- `model` up: a question the knowledge base can't answer (a new product, an incident at the store), or a prompt change.
- `customer_asked` or `high_risk` up: something at the store upsets customers (late deliveries, an outage).
- Down: a prompt or triage change; check a sample of answered conversations.

**What to do:** find the reason that moved, fix its cause (platform, budget, tool, knowledge base article), roll back a recent prompt change if it lines up, and tell the support team if more handoffs are coming.
