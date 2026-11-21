# Policy anomaly (PolicyAnomaly)

**What it means:** a tenant's actions denied by policy or held for approval in the last hour are more than 3 standard deviations above its last 7 days, for 15 minutes.

**Look at:**
- Grafana → SolveStar → **Agent quality**: policy decisions by tool and outcome.
- The console's approvals queue for the tenant.
- The `actions` table: the rule ids behind the denials and holds.

**Likely causes:** a policy change (`config/tenants/<tenant>/policy.yaml`, or in the console) stricter than meant; a wave of refund or return requests (a product recall, a delayed shipment); someone probing for refunds.

**What to do:**
1. If a policy change caused it, check it with the store and roll it back if it was a mistake.
2. If it's real demand, warn the support team about the approvals queue.
3. If it looks like abuse, look at the conversations and their customers.
