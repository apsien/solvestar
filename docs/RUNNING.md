# Starting and stopping SolveStar

How to bring every part of SolveStar up and shut it all down, on this machine and on AWS, and how to check that nothing is left running. First-time setup (`.env`, `make install`, `make seed`) is in the [README's quick start](../README.md#quick-start); the AWS account's one-time setup is in the [README's AWS section](../README.md#aws).

## On this machine

Everything local runs on this machine: as Docker containers (Docker Compose), or as processes in terminals with `make run-*`; none of it runs on AWS. Nothing local costs money, except model calls (chats, evals, `make kb-ingest`).

### What there is

| Part | Runs as | Started by | Stopped by |
|---|---|---|---|
| Infrastructure: Postgres, Redis, Temporal (and its UI), Keycloak, Mailpit | Docker containers on this machine | `make up` | `make down` |
| Observability: the collector, Prometheus, Alertmanager, Loki, Tempo, Grafana, Langfuse, and Umami (site analytics) | Docker containers on this machine | `make up-observability` | `make down` |
| SolveStar's services, from source, with reloading on changes | A process in each terminal, outside Docker | `make run-api`, `make run-gateway`, `make run-eastwind`, `make run-worker`, `make run-web`, each in its own terminal | Ctrl+C in each terminal |
| Or SolveStar's services, from the images | Docker containers on this machine | `make up-app` | `make down` |
| The load-test stack, a separate throwaway SolveStar | Docker containers on this machine | `make load-up` | `make load-down` |

Use either the services from source or the services from the images, not both: they use the same ports (8000 to 8002 and 3000).

### Ports

Everything local listens on `localhost`. Two sets of services use the same ports (the services from source and from the images), so only one of them can run at a time.

| Port | Service | Started by | Address |
|---|---|---|---|
| 3000 | Web app: demo storefronts with the chat widget, and the console | `make run-web` or `make up-app` | http://localhost:3000/demo/outdoor, http://localhost:3000/console |
| 8000 | SolveStar's API (chat, email, console, webhooks) | `make run-api` or `make up-app` | http://localhost:8000/healthz |
| 8001 | Model gateway (the model platforms, budgets, metering) | `make run-gateway` or `make up-app` | http://localhost:8001/healthz |
| 8002 | Simulated store, Eastwind Commerce (its REST API, and its MCP server at `/mcp/`) | `make run-eastwind` or `make up-app` | http://localhost:8002/healthz |
| None | Worker (workflows on Temporal) | `make run-worker` or `make up-app` | No port: it connects to Temporal |
| 5432 | Postgres (SolveStar's and the store's databases) | `make up` | User, password, and database `solvestar` |
| 6379 | Redis | `make up` | |
| 7233 | Temporal | `make up` | |
| 8080 | Temporal's UI | `make up` | http://localhost:8080 |
| 8081 | Keycloak (the console's sign-in) | `make up` | http://localhost:8081 (admin / admin) |
| 1025 | Mailpit's SMTP (email the store and SolveStar send) | `make up` | |
| 8025 | Mailpit's inbox | `make up` | http://localhost:8025 |
| 4317, 4318 | OpenTelemetry Collector (traces, metrics, and logs in, over gRPC and HTTP) | `make up-observability` | |
| 8889 | The collector's metrics, for Prometheus | `make up-observability` | |
| 9090 | Prometheus | `make up-observability` | http://localhost:9090 |
| 9093 | Alertmanager | `make up-observability` | http://localhost:9093 |
| 3001 | Grafana (dashboards, traces, logs, alerts) | `make up-observability` | http://localhost:3001 |
| 3002 | Langfuse (model calls) | `make up-observability` | http://localhost:3002 |
| 3003 | Umami (site analytics: visits to the home page, the tour, and the storefronts) | `make up-observability` | http://localhost:3003 (admin / umami) |
| 18000 | The load-test stack's API | `make load-up` | http://localhost:18000/healthz |

Tempo, Loki, and Langfuse's and Umami's own databases have no port on `localhost`: they're reached inside Docker only (Tempo and Loki through Grafana). The load-test stack's other services (its own Postgres, Redis, Temporal, gateway, store, and worker) are inside Docker only too, so it can run beside the usual ones.

To see what's listening on a port, for example 8001:
```
lsof -nP -iTCP:8001 -sTCP:LISTEN
```

### Start everything (from source)

1. Start the infrastructure:
   ```
   make up
   ```
2. Optionally, start observability (Grafana at http://localhost:3001, Langfuse at http://localhost:3002, Umami at http://localhost:3003):
   ```
   make up-observability
   ```
   With Umami up, `make run-web` counts visits to the public pages in it; start Umami first, since `make run-web` checks for it when it starts.
3. Start each service in its own terminal, in this order:
   ```
   make run-gateway
   make run-eastwind
   make run-api
   make run-worker
   make run-web
   ```
4. Check they're up: each prints `{"status":"ok",...}`:
   ```
   curl -s localhost:8001/healthz; echo   # the model gateway
   curl -s localhost:8002/healthz; echo   # the simulated store (Eastwind Commerce)
   curl -s localhost:8000/healthz; echo   # SolveStar's API
   ```
   The worker has no port: it's up when its terminal shows it started, with no errors.
   The web app is at http://localhost:3000/demo/outdoor and the console at http://localhost:3000/console.

### Start everything (from the images)

1. Stop any `make run-*` first (Ctrl+C in each terminal), then check nothing listens on SolveStar's ports. This prints nothing when they're free:
   ```
   lsof -nP -iTCP:8000 -iTCP:8001 -iTCP:8002 -iTCP:3000 -sTCP:LISTEN
   ```
2. Start the infrastructure and the services (this builds the images first, which takes a few minutes):
   ```
   make up
   make up-app
   ```
3. Optionally, observability:
   ```
   make up-observability
   ```

### Stop everything

1. Stop the services from source: Ctrl+C in each `make run-*` terminal.
2. Stop the containers (the infrastructure, observability, and the services from the images):
   ```
   make down
   ```
   The data stays in Docker volumes (the databases, Langfuse), so `make up` brings it back.
3. If the load-test stack is up, remove it (its data goes with it):
   ```
   make load-down
   ```
4. Check nothing is left:
   - No SolveStar containers. This prints nothing:
     ```
     docker ps --format '{{.Names}}' | grep -E '^solvestar' || true
     ```
   - No service still listening on SolveStar's ports, such as a `make run-*` in a forgotten terminal. This prints nothing:
     ```
     lsof -nP -iTCP:8000 -iTCP:8001 -iTCP:8002 -iTCP:3000 -sTCP:LISTEN
     ```
     If it prints a process, stop it in its terminal (Ctrl+C), or with `kill <PID>` using the PID it shows.

## On AWS

Each environment (`demo`, `staging`, `production`) is created on demand and costs money until it's destroyed: about $0.16 an hour for demo, $0.28 for staging, and $0.47 for production. The environments are independent: start or stop any of them, in any order. With all three down, the account costs about $1.50 a month (the DNS zone, the images in ECR, the state bucket, the API-keys and analytics secrets, and the analytics exports).

### Sign in first

The commands use the `solvestar` AWS profile. The sign-in lasts several hours:
```
aws login --profile solvestar --region us-east-2
```

### Check what's running

For each environment:
```
make aws-status PROFILE=demo
make aws-status PROFILE=staging
make aws-status PROFILE=production
```
An environment that's up prints its addresses and its services' running counts; one that's down prints "Environment … isn't deployed".

### Bring an environment up

```
make aws-up PROFILE=demo
```
It shows Terraform's plan and asks for `yes`, then creates the environment, migrates and seeds its databases, restores the site analytics' counts from their last export (if there is one), starts the services, and builds the knowledge base: 15 to 25 minutes. It deploys the images tagged with your checkout's commit, so:
- **For a commit on `main` that's been pushed:** CI has built its images; check its run on GitHub has finished first.
- **For another commit's images**, for example the last ones CI built: `IMAGE_TAG=<commit> make aws-up PROFILE=demo`.
- **For uncommitted changes:** `make aws-push` first, which builds and pushes the images from this machine.

The infrastructure comes from your checkout's Terraform, whichever images are deployed: deploying older images with newer Terraform is a combination that hasn't been tested together.

Then check it:
```
make aws-status PROFILE=demo
make aws-smoke PROFILE=demo
```
The same commands work with `PROFILE=staging` and `PROFILE=production`.

### Take an environment down

1. Destroy it:
   ```
   make aws-down PROFILE=demo
   ```
   It first exports the site analytics' counts (Umami's database) to the shared exports bucket, so `make aws-up` can bring them back; that takes a minute or two. If the export fails, it stops and asks whether to destroy anyway, losing the counts since the last export; only `yes` goes on. Then it shows what will be destroyed and asks for `yes`. Before answering, scroll up and check that the plan's summary reads `Plan: 0 to add, 0 to change, N to destroy.` and that the resources are that environment's (named `solvestar-demo`, or tagged `demo`). Everything in that environment is deleted, its database included; the shared resources (the images, the DNS zone, the API-keys and analytics secrets, the analytics exports, GitHub's roles) are kept.
2. It ends by checking what still costs money. It should print "Nothing billable is left for demo (the database, Redis, load balancer, CloudFront, network)." If it lists anything, run it again, or remove what's listed in the AWS console.
3. Check:
   ```
   make aws-status PROFILE=demo
   ```
   It should print "Environment demo isn't deployed (make aws-up PROFILE=demo)."

The same commands work with `PROFILE=staging` and `PROFILE=production`. To stop everything, take down each environment that `make aws-status` shows as up; production first, since it costs the most.

Don't edit `infra/terraform/aws.sh` while one of these commands runs: the shell reads the script as it goes, and a change can make it fail partway.

### From GitHub instead

In the repository's Actions tab, each started by hand: **Deploy to staging** deploys a commit to staging and smoke-tests it; **Promote to production** deploys the commit staging runs to production; **Destroy** takes either down. They share one queue, so a second run waits for the first.

### Spend limit

The AWS project has a monthly spend limit (AWS Settings → Billing). When it's reached, AWS pauses the whole project and stops all its resources, and deletes the data if the project isn't resumed within 90 days. The limit counts charges before credits: credits are applied when the month's invoice is issued, so an environment left running can reach the limit even when credits would pay for it. AWS Settings → Billing shows the month-end forecast and warns before the limit; take environments down, or raise the limit, before it's reached.
