# Budget (BudgetNearlyUsed, BudgetUsedUp)

**What it means:** a tenant has spent 80% or more (warning) or all (page) of its daily or monthly hard budget for model calls (`config/tenants/<tenant>/gateway.yaml`, in US dollars per UTC day and calendar month). Once it's used up, the gateway refuses the tenant's calls, and its conversations go to the support team until the period ends.

**Look at:**
- Grafana → SolveStar → **LLM & cost**: cost by tenant and route, tokens and cache hit rate.
- Langfuse (http://localhost:3002): the tenant's most expensive calls and conversations.
- The `metering` table, for the exact spend.

**Likely causes:** more traffic than planned; a conversation stuck in a loop of tool calls (each conversation has its own cost limit, `agent_conversation_budget_usd`); a route moved to a more expensive model; the prompt cache not being hit (cache hit rate down); abuse.

**What to do:**
1. If it's expected traffic, agree a higher budget with the customer and raise `hard_usd` (and `soft_usd`).
2. If it's a loop or abuse, find the conversations in Langfuse and take them over in the console.
3. If the cache hit rate fell, check what changed in the prompts.
