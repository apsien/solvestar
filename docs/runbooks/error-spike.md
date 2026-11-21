# Error spike (ErrorSpike)

**What it means:** more than 2% of a service's requests answered with a 5xx for 5 minutes. The `job` label is the service: `solvestar-api`, `solvestar-gateway`, or `eastwind-mock` (the simulated store).

**Look at:**
- Grafana → SolveStar → **Service health**: 5xx by endpoint for that service, and its error logs.
- Loki: `{service_name="<job>"} | severity_text="ERROR"`; open a line's trace (Tempo) to see where it failed.
- Tempo: search the service with status error.

**Likely causes:**
- the database: down, out of connections, or a migration not applied (`make migrate`; an `UndefinedColumn` error in the logs);
- Redis down (chat limits, the gateway's rate limits and embedding cache);
- the gateway down, which the api's chat endpoint reports;
- the store's API down (`eastwind-mock`), for order lookups;
- a bad release.

**What to do:**
1. Find the failing endpoint and the error in the logs.
2. Restore what it depends on (database, Redis, gateway, store's API) or roll back the release.
3. Check it's back: the 5xx rate in Service health falls, and the alert resolves (Mailpit gets a resolved email).
