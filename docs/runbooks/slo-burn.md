# SLO burn (SLOBurnFast, SLOBurnSlow)

**What it means:** an SLO (Project Plan §3.3) is using its error budget too fast. The `slo` label says which:

| slo | Good event | Objective |
|---|---|---|
| `chat_ttft` | a chat turn's first text within 1.5 s | 95% |
| `chat_reply` | a chat answer without tool calls within 6 s | 95% |
| `availability` | an api request without a 5xx | 99.9% |
| `email_answer` | an email answered (or handed over) within 5 minutes | 95% |

Fast: 14.4 times the sustainable rate over 1 hour and 5 minutes (2% of a month's budget an hour); page. Slow: 6 times over 6 hours and 30 minutes; warning.

**Look at:**
- Grafana → SolveStar → **SLOs**: which SLO, since when, budget left.
- `chat_ttft`, `chat_reply`: **LLM & cost** → time to first token and call duration by route and model; fallbacks and circuits. **Agent quality** → turns by intent.
- `availability`: **Service health** → 5xx by endpoint, and the api's logs (Loki, `{service_name="solvestar-api"} | severity_text="ERROR"` or the logs panel).
- `email_answer`: **Workflows & email** → queue depth and oldest email; Temporal's UI (http://localhost:8080) for stuck ConversationWorkflows.

**Likely causes:** the model platform slow or failing over (latency SLOs); a long system prompt or a model change on a route; the database or Redis slow; the worker down or behind (email); a deploy.

**What to do:**
1. If the model platform is slow or failing, see [llm-degradation.md](llm-degradation.md).
2. If 5xx: see [error-spike.md](error-spike.md).
3. If email: see [email-backlog.md](email-backlog.md).
4. If it started with a change (prompt, route, model, release), roll it back.
5. Note the budget spent in the incident; a slow burn that keeps coming back is a ticket to fix the cause.
