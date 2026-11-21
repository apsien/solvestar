# Workflow failures (WorkflowFailures)

**What it means:** a Temporal workflow (`workflow_type`: ConversationWorkflow, ApprovalWorkflow, or KbIngestionWorkflow) failed in the last 10 minutes. Activities are retried, so a failed workflow is a bug or an input it can't handle, not a passing outage.

**Look at:**
- Temporal's UI (http://localhost:8080): the failed workflow's history and error.
- The worker's logs (Loki, `{service_name="solvestar-worker"} | severity_text="ERROR"`) and the workflow's trace (Tempo).
- Grafana → SolveStar → **Workflows & email**.

**Likely causes:** a code change that breaks determinism (a workflow changed without versioning); an activity error that isn't retried; bad data in the conversation or approval.

**What to do:**
1. Read the error in Temporal's UI.
2. A conversation: it is no longer followed (idle resolution, ticket checks, email answers); hand it to the support team in the console if the customer is waiting.
3. An approval: decide it from the helpdesk ticket, or `make approvals`.
4. Fix the bug; a non-determinism error needs the workflow change versioned.
