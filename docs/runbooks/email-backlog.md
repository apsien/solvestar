# Email backlog (EmailBacklog)

**What it means:** a tenant has an inbound email that has waited more than 10 minutes to be answered (the email SLO is 5 minutes). The api reads the queue every 30 seconds.

**Look at:**
- Grafana → SolveStar → **Workflows & email**: queue depth and oldest email per tenant, answer latency, workflow failures.
- Temporal's UI (http://localhost:8080): the conversation's ConversationWorkflow, running or failed, and its activities' retries.
- The worker's logs (Loki, `{service_name="solvestar-worker"}`).

**Likely causes:** the worker isn't running; Temporal is down; the gateway or model platform failing, so answering is retried; SMTP failing (replies waiting to be sent); a workflow failed.

**What to do:**
1. Start or restart the worker (`make run-worker`) and check Temporal is up.
2. If answering fails, see [llm-degradation.md](llm-degradation.md); an email the AI can't answer, or whose reply can't be sent, eventually goes to the support team.
3. Watch the queue drain on the dashboard.
