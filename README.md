# SolveStar

The project page, with a video walkthrough and the live demo: https://solvestar.appliedaieng.com

AI customer support platform: resolves routine support requests end to end, takes policy-checked actions, and hands complex cases to human agents, rolled out in stages from shadow mode to production.

- [Project Plan](docs/PROJECT_PLAN.md): goals, deliverables, rollout, customer involvement
- [System Design](docs/DESIGN.md): architecture and components
- [Architecture](docs/ARCHITECTURE.md): components, how they talk, build status
- [Flows](docs/FLOWS.md): sequence diagrams from first message to resolution or escalation
- [The AI's tools](docs/TOOLS.md): the tools the model can call, when it uses them, and the checks in code around them
- [MCP](docs/MCP.md): a store's order tools from its MCP server: the server, SolveStar as the host, the reviewed copy, and how to run and check it
- [Shadow mode](docs/SHADOW_MODE.md): what it is and is for, how it works, turning it on and off, and using it when a store starts and when SolveStar changes
- [Evals](docs/EVALS.md): what evals are, SolveStar's suites, how a run is graded and gated, running them, reading the report, and adding a case
- [Data Model](docs/DATA_MODEL.md): database schema and table relationships
- [Retrieval-Augmented Generation](docs/RAG.md): how help-center knowledge is ingested, searched, reranked, and used by the agent
- [Starting and stopping](docs/RUNNING.md): bringing every part up and shutting it all down, locally and on AWS, and checking nothing is left running
- [Implementation Plan](docs/IMPLEMENTATION_PLAN.md): build items, status, and how to test each
- [Architecture Decision Records](docs/adr/)

## Prerequisites

- Docker with Docker Compose
- [uv](https://docs.astral.sh/uv/) (installs Python 3.12 automatically)
- Node.js 20.9 or later and [pnpm](https://pnpm.io/) 12, for the web app (`apps/web`)

## Quick start

```bash
cp .env.example .env      # then fill in the API keys, and set GATEWAY_API_KEY (openssl rand -hex 32),
                          # PII_ENCRYPTION_KEY, and EASTWIND_MCP_TOKENS (.env.example says how)
cp apps/web/.env.example apps/web/.env.local   # then set CONSOLE_SESSION_SECRET (openssl rand -hex 32)
make install              # create the Python environment, install the web app and its test browser
make up                   # start local infrastructure
make seed                 # migrate the SolveStar database, load tenants and synthetic Eastwind data
make check                # lint, type-check, test (Python and the web app)
```

Run a service locally (each in its own terminal):

```bash
make run-api              # SolveStar API on :8000 (chat endpoints; needs the gateway and Redis)
make run-gateway          # LLM gateway on :8001
make run-eastwind         # simulated Eastwind Commerce API on :8002
make run-worker           # workflows on Temporal (approvals, conversations, ingestion); Temporal's UI at http://localhost:8080
make run-web              # web app on :3000: demo storefronts with the chat widget, and the console
```

Build the knowledge base from the help-center articles (needs the gateway, the Eastwind API, and the worker running) and search it:

```bash
make kb-ingest            # DIRECT=1 builds it in this terminal, without the worker
make kb-search Q="Can I return a tent I used once?"
```

Chat with the agent in the terminal (needs the gateway and the Eastwind API running, and the knowledge base built):

```bash
make chat                 # Eastwind Outdoor; TENANT=eastwind-home for the other store
```

A customer without an order number can verify their account instead: the store's email system (simulated by the Eastwind API) sends a one-time code, which you can read in Mailpit's inbox at http://localhost:8025.

Or in the browser: with the api and the web app running as well (`make run-api`, `make run-web`), open http://localhost:3000/demo/outdoor or http://localhost:3000/demo/home and use the chat button. Another site embeds the widget with one script tag (see `apps/web/public/widget.js`).

Or through the chat endpoints that the widget uses (needs `make run-api` as well). The reply streams back as Server-Sent Events:

```bash
KEY=$(awk '/widget_key/ {print $2}' config/tenants/eastwind-outdoor/tenant.yaml)
REF=$(curl -s -X POST localhost:8000/chat/sessions -H "X-Widget-Key: $KEY" | python3 -c 'import sys, json; print(json.load(sys.stdin)["conversation"])')
curl -N -X POST localhost:8000/chat/messages -H "X-Widget-Key: $KEY" -H 'Content-Type: application/json' \
  -d "{\"conversation\": \"$REF\", \"text\": \"Can I return a tent I used once?\"}"
```

The endpoints and their events are described in `apps/api/src/solvestar_api/chat/routes.py`. More examples (order questions, "talk to a person", duplicate sends, another store's key) are in "How to test (part A)" under 1.6 in [docs/IMPLEMENTATION_PLAN.md](docs/IMPLEMENTATION_PLAN.md).

The support team's console is at http://localhost:3000/console (needs `make up` for Keycloak, `make run-api`, and `make run-web`). Sign in as one of the local demo users, each with the password `solvestar`:

| User | Role | Stores |
|---|---|---|
| `olivia` | agent | Eastwind Outdoor |
| `hiro` | agent | Eastwind Home |
| `sam` | supervisor | Eastwind Outdoor |
| `ada` | admin | both |

The users, their roles (groups `/roles/…`) and stores (groups `/stores/…`) are in Keycloak's `solvestar` realm, imported at startup from `infra/compose/keycloak/solvestar-realm.json`.

In the console, a store's Escalations list the conversations handed to the team. Open one and "Take over" to chat with the customer live: your replies appear in their chat widget within a few seconds and are added to the helpdesk ticket. "Release" puts it back in the queue. Supervisors (`sam`) also see Approvals, the changes the store's policy sends for a decision, and the Dashboard: the store's conversations, automated resolution rate, escalations by reason, and model cost over the last 7, 30, or 90 days; admins (`ada`) also see Settings, the chat widget's colour and logo, and the store's policy for the agent's actions, where each save is a new version the agent uses from its next message.

**Shadow mode.** In Settings, admins set a rollout stage for the store and for each intent: `production` (the AI answers), `shadow` (the team answers, and the AI works each conversation in the background, recorded but never sent), or `off`. A shadowed conversation is in the Escalations as any other; the AI's would-be replies are hidden from whoever may answer it until it's finished. The staff member who has it finishes it with what they did (the intent, and the action on which order), which resolves it and is compared with what the AI would have done. Supervisors see the Shadow report: per intent, how often the AI agreed (the target is 90%), its would-be actions the policy would have denied, and each disagreement (DESIGN.md §4.4; how to use it: [docs/SHADOW_MODE.md](docs/SHADOW_MODE.md)).

The gateway can fall back to the same Claude model on Amazon Bedrock when the Anthropic API fails. Locally this is off (the Bedrock fallbacks are skipped). To turn it on, sign in with the AWS CLI (`aws login --profile solvestar --region us-east-2`), set `BEDROCK_REGION=us-east-2` in `.env`, and start the gateway with the sign-in's temporary credentials in its environment. They expire after about 15 minutes; after that the Bedrock fallbacks fail and the next fallback is used, until the gateway is started again this way (the parentheses keep the credentials out of your terminal, where they'd outlive their 15 minutes and hide the profile from other `aws` commands):

```bash
(eval "$(aws configure export-credentials --profile solvestar --format env)" && make run-gateway)
```

The helpdesk can tell SolveStar when a ticket changes, so a solved ticket resolves its conversation straight away rather than at the next 15-minute check. To turn this on locally, add a signing secret per store for both sides to `.env`, then restart `make run-api` and `make run-eastwind`:

```bash
uv run python -c 'import json, secrets; s = {t: secrets.token_hex(32) for t in ("outdoor", "home")}; print("HELPDESK_WEBHOOK_SECRETS=" + json.dumps({f"eastwind-{t}": v for t, v in s.items()})); print("EASTWIND_WEBHOOKS=" + json.dumps({t: {"url": f"http://localhost:8000/webhooks/helpdesk/eastwind-{t}", "secret": v} for t, v in s.items()}))' >> .env
```

## Local services

| Service | URL / port |
|---|---|
| Postgres (pgvector) | `localhost:5432` (user/password/db: `solvestar`) |
| Redis | `localhost:6379` |
| Temporal | `localhost:7233`, UI at http://localhost:8080 |
| Keycloak | http://localhost:8081 (admin / admin); the console's users are in the `solvestar` realm |
| Mailpit | SMTP `localhost:1025`, UI at http://localhost:8025 (the email the simulated store sends, such as one-time codes) |
| API | http://localhost:8000 |
| LLM gateway | http://localhost:8001 |
| Eastwind Commerce API (simulated) | http://localhost:8002 |

Local credentials are for development only.

## Simulated customer systems

SolveStar reaches a customer's systems (orders, customers, products, helpdesk) only through adapters. For development and demos, `apps/eastwind-mock` stands in for Eastwind Commerce's systems: an HTTP API over its own `eastwind_commerce` database, filled with deterministic synthetic data for the two stores. It also holds each brand's help-center articles and a simple helpdesk, where escalated conversations become tickets. At a real customer, the Eastwind adapter is replaced by one for their systems; nothing else changes.

The data generator plants scenarios that the agent, policies, and evals rely on: lost and delayed shipments, partial shipments, orders inside and outside the 30-day return window, final-sale items, and customers with frequent refunds. Fault injection (`EASTWIND_FAULT_LATENCY_MS`, `EASTWIND_FAULT_ERROR_RATE`) simulates an unreliable customer system.

## AWS

Environments (profiles `demo`, `staging`, `production`; `infra/terraform/environments/`) are created on demand and destroyed after. They need the AWS CLI, Terraform, and Docker; the commands use the `solvestar` profile unless `AWS_PROFILE` says otherwise.

Once per account (done for this one):

```bash
make aws-bootstrap            # the S3 bucket for Terraform's state
make aws-shared               # image repositories (ECR), the API-keys secret, GitHub's roles, the site analytics' secret and exports bucket
make aws-api-keys             # the model API keys from .env into that secret (again when a key changes)
```

Bring an environment up, use it, take it down:

```bash
aws login --profile solvestar --region us-east-2   # first; the sign-in lasts several hours
make aws-up PROFILE=demo      # create or update it, migrate, seed, restore the site analytics, start, build the knowledge base (15 to 25 minutes)
make aws-status PROFILE=demo  # its addresses, services, and how to read the demo users' password
make aws-smoke PROFILE=demo   # check it: health and version, sign-in page, a chat, an email answered
make aws-down PROFILE=demo    # export the site analytics, destroy it, then check nothing billable is left
```

`make aws-up` deploys the images tagged with your checkout's commit. For a commit on `main` that's been pushed, CI has already put them in ECR (check its run has finished). Only for uncommitted changes run `make aws-push` first: it builds the five images for ARM on this machine and pushes them, tagged with the commit plus a hash of the changes (for a commit CI has pushed, it fails: ECR's tags can't be overwritten). `IMAGE_TAG=<commit> make aws-up PROFILE=…` deploys another commit's images. The same commands work with `PROFILE=staging` and `PROFILE=production`; production needs AWS's paid plan (the free plan refuses its database), and from GitHub it goes through Promote to production instead (below).

The demo costs about $0.16 an hour while it's up. The console's demo users are the local ones, with a password generated for each environment. Grafana, with the dashboards, traces, logs, and alerts of that environment, is at `<api address>/grafana/` (for example https://api.app.solvestar.appliedaieng.com/grafana/): supervisors and admins sign in with their console account.

**Site analytics.** Umami counts visits to the demo's public pages (the home page, the tour at `/try`, the storefronts): visitors, pages, countries, referrers, devices, and on the storefronts the chat being opened and messages sent, never what they say. No cookies, and no IP addresses or anything else that identifies someone are stored; the console and sign-in aren't counted. Its dashboard is at `analytics.<web address>` (for example https://analytics.app.solvestar.appliedaieng.com), user `admin`, with the password in the secret `solvestar/shared/analytics` (`make aws-status` prints the command); `/share/<share_id>` from the same secret is a read-only view to show someone. Add `?utm_source=<label>` to a link you send (for example `https://app.solvestar.appliedaieng.com/try?utm_source=acme`) to see how many visits it brought, in Umami's UTM report. The counts outlive the environment: `make aws-down` exports them and `make aws-up` restores them (kept 90 days after the last export). Locally, `make up-observability` starts Umami at http://localhost:3003 (admin / umami).

For people trying the demo, its home page links to a guided tour at `/try` (for example https://app.solvestar.appliedaieng.com/try): [docs/TRY_SOLVESTAR.md](docs/TRY_SOLVESTAR.md), shown with that environment's own addresses. Share the two passwords with them (the console's, and Mailpit's for the inbox); they're not in the guide.

From GitHub (Actions tab, each started by hand): CI on `main` pushes the images to ECR (x86 and ARM, tagged with the commit). **Deploy to staging** deploys a commit to staging and smoke-tests it; **Promote to production** deploys the commit staging runs to production and smoke-tests it; **Destroy** takes either down. They get short-lived AWS credentials from GitHub's OIDC token (no AWS keys in GitHub); they need the repository variable `AWS_ACCOUNT_ID`.

How the environments relate:

- **They're independent.** demo, staging, and production each have their own Terraform state, network, database, and services; none uses another's. Create or destroy them in any order, or only one (production costs the most per hour, so destroy it first when stopping both).
- **One at a time.** Deploy to staging, Promote to production, and Destroy share one queue: a second run waits until the first finishes. `make aws-*` from your machine isn't in that queue, but Terraform's lock on each environment's state still stops two runs changing the same environment at once.
- **Promotion needs staging.** Promote to production deploys only the commit staging is running. Production keeps running without staging, but its next update means deploying that commit to staging first (or `make aws-up PROFILE=production` from your machine, which doesn't check).
- **Nothing stops by itself.** An environment costs money until it's destroyed (demo about $0.16 an hour, staging $0.28, production $0.47). The project's monthly spend limit pauses everything if reached (data kept; raise the limit to resume, then `make aws-up` again).

## Repository layout

```
apps/
  api/            API service: agent, knowledge-base ingestion and search (SolveStar database migrations)
  gateway/        LLM gateway: routes, retries, fallbacks, metering, embeddings and reranking
  eastwind-mock/  simulated Eastwind Commerce systems and help-center content
  worker/         durable workflows on Temporal: approvals, conversations (escalations, idle, close)
  web/            Next.js web app: the chat widget and its loader script, demo storefronts, the console
libs/
  domain/         domain models and ports (interfaces to customer systems)
  adapters/       adapters implementing the ports (Eastwind)
  db/             SolveStar database models, shared by the services
  pii/            PII protection: prohibited data removed, emails and phone numbers masked or encrypted
  policy/         policy engine: tenant rules deciding whether an agent action may run
config/
  tenants/        per-tenant configuration and policies
  gateway/        LLM routes and model prices
  prompts/        versioned prompt files
evals/            evaluation framework (make eval): runner, checks, judge, reports, CI gate
  datasets/       golden conversations, adversarial cases, triage messages, retrieval questions
  baselines/      scores the CI gate compares against
infra/
  compose/        local infrastructure (Keycloak's realm in compose/keycloak)
  docker/         the services' images
  terraform/      AWS: modules, the shared and per-environment roots, profiles (make aws-*)
docs/             plan, design, ADRs
```

## Common commands

| Command | Does |
|---|---|
| `make up` / `make down` | Start / stop local infrastructure |
| `make images` / `make check-images` | Build SolveStar's container images (api, gateway, worker, simulated store, web) / check them: non-root, health checks, no secrets |
| `make up-app` | Run the five services from their images in place of `make run-*` (stop those first; needs `make up`) |
| `make images-multiarch` | Build every image for x86 and ARM (several minutes) |
| `make up-observability` | Also start the OpenTelemetry Collector, Tempo, Loki, Prometheus (http://localhost:9090), Alertmanager (http://localhost:9093; alerts are emailed to Mailpit), Grafana (http://localhost:3001; dashboards in the folder SolveStar, Explore for traces and logs), Langfuse (http://localhost:3002, sign in as `admin@solvestar.local` / `solvestar-local`; the model calls, masked), and Umami (http://localhost:3003, admin / umami; visits to the public pages, from `make run-web` started after it). It restarts those that read config files from `infra/compose/`, so a changed file takes effect. While the collector is up, `make run-*` export traces, metrics, and logs, and log JSON lines with trace ids. Runbooks for the alerts: `docs/runbooks/` |
| `make logs` | Follow infrastructure logs |
| `make migrate` | Apply SolveStar database migrations |
| `make seed` | Migrate, sync tenants, and rebuild the synthetic Eastwind data |
| `make fmt` | Auto-fix lint and formatting |
| `make check` | Lint, type-check, and test, Python and web, and the alert rules (database and chat tests need `make up`; the rules need Docker) |
| `make check-rules` | The SLO and alert rules only: Prometheus's checks and rule tests, in its container |
| `make run-web` | Web app on :3000 (demo storefronts at `/demo/outdoor` and `/demo/home`, the console at `/console`) |
| `make web-check` | The web app only: lint, type-check, and the widget's browser tests against canned api responses |
| `make e2e-live` | One real conversation per brand in the browser, against the running api, gateway, and Eastwind API (a few cents) |
| `make smoke-llm` | Call the real Anthropic and Voyage APIs through the gateway's routes (needs `ANTHROPIC_API_KEY` and `VOYAGE_API_KEY` in `.env`; costs well under a cent) |
| `make kb-ingest [TENANT=…] [DIRECT=1]` | Build and activate a new knowledge-base version from the help-center articles, in the worker (`DIRECT=1`: in this terminal) |
| `make kb-search Q="…" [TENANT=…]` | Search a tenant's knowledge base (default `eastwind-outdoor`) |
| `make eval-retrieval` | Measure retrieval quality on the test questions (calls Voyage; about a cent per run) |
| `make clear-embedding-cache` | Delete cached embeddings; the next ingest embeds every chunk again |
| `make chat [TENANT=…] [CONVERSATION=…]` | Chat with the agent in the terminal (calls Claude and Voyage; about a cent per message) |
| `make email FROM=… SUBJECT=… BODY=… [TO=…] [REPLY_TO=…] [REPEAT=…] [SPOOFED=1]` | Email a store's support address as a customer: a copy in Mailpit, and delivered to the api as SES would, with the sender's SPF and DKIM passed (`SPOOFED=1`: failed); needs `make run-api` and `EMAIL_WEBHOOK_SECRET` in `.env`. Prints the email's Message-ID, for `REPLY_TO` |
| `make run-worker` | The worker: workflows on Temporal for approvals and conversations, including answering email and sending the replies to Mailpit (needs `make up`) |
| `make mcp-pin [STORE=…] [WRITE=1]` | The simulated store's MCP tools against their reviewed copy (`config/mcp/eastwind.json`): the differences; `WRITE=1` makes the live tools the reviewed copy (review the diff before committing); needs `make run-eastwind` |
| `make approvals` | Approvals waiting for a decision |
| `make approve ID=… BY=… [NOTE=…]`, `make reject ID=… BY=… NOTE=…` | Decide an approval from the terminal (or in the console); the worker makes an approved change and tells the customer |
| `make eval [SUITE=…] [ONLY=…] [PROMPT=…] [MODEL=…]` | Run the evals (golden conversations, adversarial cases, triage) against the real models in throwaway databases, with a report and a regression gate (about $1.30; needs `make up`) |
| `make eval-ci` | The CI subset of the evals, capped at $0.75 |
| `make eval-baseline` | A full eval run that also updates the committed baselines |
