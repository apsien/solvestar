# SolveStar: Architecture

| | |
|---|---|
| **Status** | Living document, updated as components are built |
| **Last updated** | 2026-11-18 |
| **Related** | [System Design](DESIGN.md) (detailed design), [Data Model](DATA_MODEL.md), [Flows](FLOWS.md), [ADRs](adr/), [Implementation Plan](IMPLEMENTATION_PLAN.md) |

This document shows every component of SolveStar, the systems around it, and how they talk to each other, at three levels of zoom: the system in its environment, the deployable services and data stores, and the modules inside the API service. Each component is marked with its build status. Design details live in DESIGN.md; this document is the map.

**Status legend:** ✅ built · 🔜 next · ⏳ planned (with implementation item)

---

## 1. System context

Who uses SolveStar, and which outside systems it depends on.

```mermaid
flowchart TB
    CUST([End customer<br/>shopper of a brand])
    STAFF([Support staff<br/>agents, supervisors])
    ADMIN([Customer admins<br/>support ops, IT])

    SS[[SolveStar<br/>AI customer support platform]]

    subgraph CS["Customer's existing systems (Eastwind)"]
        SITE[Brand storefront<br/>embeds chat widget]
        COM[Commerce API<br/>orders, customers, products]
        HD[Helpdesk<br/>tickets, human agents]
        IDP[Identity provider<br/>staff login]
    end

    subgraph EXT["External services"]
        ANT[Anthropic API<br/>Claude models]
        BR[Amazon Bedrock<br/>Claude models, fallback]
        EMB[Embeddings provider<br/>Voyage AI]
        SES[Email<br/>Amazon SES]
    end

    CUST -->|chat in the widget| SITE
    SITE -->|widget: HTTPS + SSE| SS
    CUST -->|email| SES
    SES -->|inbound mail| SS
    SS -->|replies| SES
    STAFF -->|console| SS
    STAFF -->|work escalated tickets| HD
    ADMIN -->|configure, roll out, monitor| SS
    SS -->|read orders, actions| COM
    SS -->|create and update tickets| HD
    SS -->|staff sign-in| IDP
    SS -->|LLM calls| ANT
    SS -->|LLM calls on failover| BR
    SS -->|embeddings| EMB
```

| Party or system | Relationship to SolveStar |
|---|---|
| End customer | Asks for help by chat (widget on the brand site) or email. Never logs in to SolveStar; identity is verified per conversation (DESIGN.md §14.2) |
| Support staff | Handle escalations and approvals. Work in the customer's helpdesk (system of record) and SolveStar's console (approvals, live conversations) |
| Customer admins | Configure tenants, policies, and rollout stages; watch dashboards |
| Commerce API | Source of truth for orders, shipments, refunds, customers, products. Reached only through an adapter (ADR-008). Simulated by `apps/eastwind-mock` |
| Helpdesk | System of record for support cases (DESIGN.md §3.1). Reached only through the `HelpdeskService` port. Simulated by the Eastwind mock since item 1.5 |
| Customer's email service | Sends the store's own email to its customers, such as one-time codes (DESIGN.md §14.2), with the store's templates and sending domain. Reached only through the `NotificationService` port. Simulated by the Eastwind mock since item 2.1, which sends to Mailpit locally |
| Identity provider | Staff sign-in by OIDC. Keycloak locally |
| Anthropic API, Bedrock | Claude models. Only the gateway calls them |
| Embeddings provider | Vectors and reranking for retrieval. Only the gateway calls it (Voyage AI, DESIGN.md §7.4) |
| Email (SES) | Inbound and outbound email channel. Mailpit locally |

---

## 2. Containers: services and data stores

### 2.1 Diagram

Everything inside the SolveStar boundary runs in the **customer's AWS account** (ADR-013); the vendor ships the software. Arrows point from caller to callee.

```mermaid
flowchart LR
    subgraph Clients
        WID[Chat widget<br/>in brand site]
        CON[Console<br/>browser]
    end

    subgraph SolveStar["SolveStar (customer's AWS account)"]
        WEB[web<br/>Next.js<br/>✅ widget 1.6 · console 2.6]
        API[api<br/>FastAPI<br/>✅ agent 1.5]
        GW[gateway<br/>FastAPI<br/>✅ 1.3]
        WK[worker<br/>Temporal workers<br/>✅ approvals, conversations, ingestion 2.4]
        PG[(Postgres + pgvector<br/>solvestar DB<br/>✅)]
        RD[(Redis<br/>✅ embedding cache)]
        TP[Temporal server<br/>✅ running, unused]
    end

    subgraph Customer["Customer systems"]
        COM[Commerce API<br/>✅ simulated]
        HD[Helpdesk<br/>✅ simulated 1.5]
        IDP[IdP<br/>✅ Keycloak, solvestar realm 2.6]
    end

    subgraph External
        ANT[Anthropic API]
        BR[Bedrock<br/>✅ fallback 4.4]
        EMB[Voyage AI<br/>embeddings, rerank<br/>✅ 1.4]
        SES[SES / Mailpit<br/>✅ inbound 3.1 · ✅ outbound 3.2]
    end

    WID -->|HTTPS, SSE| API
    CON --> WEB
    WEB -->|HTTPS| API
    SES -->|webhook| API
    HD -->|webhook, signed| API
    API -->|HTTPS| GW
    WK -->|HTTPS| GW
    API -->|adapters, HTTPS| COM
    API -->|adapter, HTTPS| HD
    WK -->|adapters, HTTPS| COM
    WK -->|adapter, HTTPS| HD
    WK -->|send| SES
    API -->|SQL| PG
    WK -->|SQL| PG
    GW -->|SQL: metering| PG
    API --> RD
    GW --> RD
    API -->|start, signal workflows| TP
    WK -->|poll tasks| TP
    TP -->|SQL| PG
    WEB -->|OIDC| IDP
    GW --> ANT
    GW --> BR
    GW --> EMB
```

### 2.2 Services

| Service | Responsibility | Status |
|---|---|---|
| `api` | Channel endpoints (chat SSE, email webhook), conversations, agent orchestrator, verification, policy and action execution, console and admin APIs. A modular monolith (§3) | ✅ `/healthz`, schema, tenant sync, retrieval (1.4), agent with order tools, verification, tickets, and a terminal chat (1.5); chat endpoints with SSE (1.6 part A); account verification (2.1); the action executor and write tools (2.3) |
| `gateway` | Every LLM and embedding call: route resolution, retries, fallbacks, circuit breakers, caching, budgets, metering (DESIGN.md §6, ADR-002) | ✅ generate, stream, retries, fallbacks, circuit breakers, metering (1.3); embed, rerank, embedding cache (1.4); service key, known tenants, route overrides, budgets, and rate limits per tenant (2.5) |
| `worker` | Temporal workflows: approvals, escalation timers, email conversations, KB ingestion, retention (DESIGN.md §11, ADR-004) | ✅ approvals, escalations, the conversation lifecycle, and KB ingestion (2.4); ⏳ the others |
| `web` | Chat widget bundle, demo storefronts, agent console, admin console, business dashboards | ✅ chat widget, `widget.js` loader, demo storefronts (1.6); console sign-in and read-only conversations (2.6 part A); escalation queue, live takeover, widget checks for replies (2.6 part B); approvals, widget theme, policy editing (2.6 part C); the business dashboard (4.2 part B) |
| `simulator` | Synthetic customer traffic with human-baseline labels, for shadow mode and demos | ⏳ 5.3 |
| `eastwind-mock` | **Not part of SolveStar.** Stands in for the customer's commerce system in development and demos | ✅ |

**Why this split:** most logic changes together and the chat path is latency-sensitive, so it lives in one service with in-process calls. The gateway is separate because every caller shares it and it has its own failure and scaling profile; the worker is separate because workflows are long-lived and retry-heavy (DESIGN.md §2.1, ADR-003).

### 2.3 Data stores

| Store | Holds | Used by | Status |
|---|---|---|---|
| Postgres (`solvestar` DB) with pgvector | Conversations, messages, AI decisions, audit, metering, knowledge base (versions, chunks, vectors), verifications, actions, approvals, and later rollout ([DATA_MODEL.md](DATA_MODEL.md)) | api, worker, gateway | ✅ migrations 0001–0009 |
| Postgres (Temporal's DBs) | Workflow state | Temporal server | ✅ running |
| Redis | Caches (embeddings, retrieval, rollout state), rate-limit buckets. Never the only copy of anything | api, gateway | ✅ gateway embedding cache (1.4) |
| Temporal server | Durable workflow execution | api (starts and signals), worker (executes) | ✅ approvals, conversations, and ingestion (2.4) |

### 2.4 Local development

`make up` starts the infrastructure in Docker; services run on the host with `make run-api`, `make run-gateway`, `make run-eastwind`.

| Component | Local address |
|---|---|
| api | http://localhost:8000 |
| gateway | http://localhost:8001 |
| eastwind-mock (commerce API) | http://localhost:8002 |
| Postgres | localhost:5432 (`solvestar`, `eastwind_commerce`, Temporal's DBs) |
| Redis | localhost:6379 |
| Temporal / UI | localhost:7233 / http://localhost:8080 |
| Keycloak (IdP) | http://localhost:8081 |
| Mailpit (email) | SMTP localhost:1025, UI http://localhost:8025 |
| OpenTelemetry Collector / Grafana (`make up-observability`) | OTLP localhost:4317 (gRPC), localhost:4318 (HTTP), metrics http://localhost:8889/metrics / http://localhost:3001 |
| Prometheus / Alertmanager (`make up-observability`) | http://localhost:9090 / http://localhost:9093 (alerts emailed to Mailpit) |
| Langfuse (`make up-observability`) | http://localhost:3002 (`admin@solvestar.local` / `solvestar-local`) |

---

## 3. Components inside `api`

Modules with enforced boundaries (DESIGN.md §2.2). Arrows show which module calls which.

```mermaid
flowchart TB
    subgraph api
        CH[channels<br/>chat SSE, email intake,<br/>normalized envelope<br/>✅ chat 1.6 · ✅ email intake 3.1]
        PR[privacy<br/>PII detection, masking<br/>✅ 2.7]
        CV[conversations<br/>state machine, persistence<br/>✅ 1.5, inside agent]
        RO[rollout<br/>stage, canary, flags<br/>⏳ 5.1]
        AG[agent<br/>triage, resolution loop,<br/>tools, prompts<br/>✅ 1.5]
        RT[retrieval<br/>ingestion, hybrid search, rerank<br/>✅ 1.4]
        ID[identity<br/>verification, staff auth<br/>✅ order level 1.5, account level 2.1,<br/>inside agent; staff auth (console sign-in) 2.6]
        AX[actions<br/>action executor<br/>✅ 2.3]
        PO[policy<br/>libs/policy, pure<br/>✅ 2.2]
        TN[tenants<br/>config load, sync<br/>✅]
        ADM[admin and console APIs<br/>✅ 2.6: sign-in checks, conversations, takeover, approvals, settings]
    end

    subgraph libs
        DOM[libs/domain<br/>models, ports<br/>✅]
        ADP[libs/adapters<br/>Eastwind adapter ✅<br/>helpdesk ✅ 1.5]
    end

    GW[gateway]
    PG[(Postgres)]

    CH --> PR --> CV
    CV --> RO
    CV --> AG
    AG -->|LLM calls| GW
    AG -->|search_knowledge_base| RT
    RT -->|embed query| GW
    RT --> PG
    AG -->|read tools| ADP
    AG -->|verification tools| ID
    AG -->|write tools| AX
    AX --> ID
    AX --> PO
    AX --> RO
    AX --> ADP
    AG -->|escalate_to_human| ADP
    CV --> PG
    AX --> PG
    ADM --> CV
    ADM --> RO
    ADM --> TN
    TN --> PG
    ADP -.implements.-> DOM
```

| Module | Responsibility | Key rule |
|---|---|---|
| `channels` | Convert chat and email to and from the normalized `InboundMessage` / `OutboundMessage` envelope; render replies per medium | The agent never sees channel-specific data |
| `privacy` | Detect PII: remove prohibited data before anything stores it or sends it to a model; mask emails and phone numbers where they aren't needed, and encrypt them where they're kept | Prohibited data (cards, government ids) is never stored or sent; personal data is encrypted at rest |
| `conversations` | Conversation and message persistence, lifecycle state machine ([FLOWS.md §2](FLOWS.md#2-conversation-lifecycle)) | State persisted after every agent step |
| `rollout` | Stage and canary bucket for tenant × intent | Decides whether replies and actions are live, assisted, or shadowed |
| `agent` | Triage, resolution tool-use loop, tool registry, prompt assembly, escalation rules, handoff summary | Every LLM call goes through the gateway; step limit and cost budget |
| `retrieval` | Hybrid vector and keyword search, rank fusion, reranking, citations | Always filtered by tenant and active KB version |
| `identity` | Customer verification (order, one-time code, signed token); staff OIDC | Order details never revealed before verification |
| `actions` | The single path for side effects: validation → verification → policy → mode → idempotency → adapter → audit | No side effect bypasses it |
| `policy` | Pure, deterministic rule evaluation (`allow`, `require_approval`, `deny`) | No I/O, no LLM; facts computed by code |
| `tenants` | Load tenant config files; sync to the `tenants` table | Config files are the source of truth |
| `admin` | Console and admin APIs: conversations, approvals, KB, policies, rollout | Role checks per endpoint and tenant |

**Ports and adapters** (`libs/domain`, `libs/adapters`, ADR-008): the core depends only on the ports (`CustomerService`, `OrderService`, `OrderActions`, `ProductService`, `HelpdeskService`, `NotificationService`). Each tenant is wired to adapters for its own systems. Replacing the Eastwind adapter with one for another commerce platform changes nothing else. A store with an MCP server can give the agent its own order tools (item 4.8, ADR-016): SolveStar is the MCP host, with a reviewed copy of the server's tools and its usual checks around every call (TOOLS.md).

---

## 4. Interactions

Every connection between components, with its contract and failure behaviour. Timeouts and retry figures are initial values from DESIGN.md and are tuned under load (item 4.7).

| # | From → To | Protocol | Sync / async | Auth | Timeout and retries | On failure | Status |
|---|---|---|---|---|---|---|---|
| 1 | Widget → api | HTTPS `POST /chat/messages`, reply stream over SSE; history every 5 s while escalated (2.6) | Sync, streaming | Widget key identifies tenant and sets the request's tenant scope; rate limits per store, per IP, and per conversation (2.5) | Widget reloads the conversation from the history endpoint; a repeated client message id gets 409 ([FLOWS.md](FLOWS.md#5-open-points-found-while-drawing-the-flows), open point 6) | Widget shows error and retry | ✅ 1.6 |
| 2 | SES → api | SNS-signed webhook; raw mail in S3 | Async | SNS signature check | SNS redelivers; dedup by `Message-ID` | Mail retained in S3; processed when api recovers | ✅ 3.1: `POST /webhooks/email/inbound` with the raw email, HMAC-signed; locally from `make email`; the SES and SNS adapter in front is 4.4 |
| 3 | web (console) → api | HTTPS JSON | Sync | OIDC token, role checks | Standard | Error shown to staff | ✅ 2.6: the Next.js server calls with the user's access token; role and store checked per endpoint (part A); takeover, replies, release (part B); approvals, policy, theme (part C) |
| 4 | api, worker → gateway | HTTPS JSON; SSE for streaming | Sync | Service key (`GATEWAY_API_KEY`, 2.5); per-service credentials in 4.4 | Per-attempt and time-to-first-token timeouts, set per route | `unavailable` (503), `budget_exceeded` and `rate_limited` (429) → escalate; `refused` and `max_tokens` outcomes handled by the caller | ✅ 1.3; tenancy 2.5 |
| 5 | gateway → Anthropic API | HTTPS (Anthropic SDK), streaming | Sync | API key (`.env` locally; Secrets Manager or identity federation in AWS) | Backoff with jitter on 429/5xx, honour `retry-after`; circuit breaker | Fall back per route (another model now, Bedrock from 4.4), then `unavailable` | ✅ 1.3 |
| 6 | gateway → Bedrock | HTTPS (AWS SDK) | Sync | IAM role | Same as 5 | Next fallback or `unavailable` | ✅ 4.4 part A |
| 7 | gateway → Voyage AI (embeddings, rerank) | HTTPS REST | Sync | API key (`.env` locally) | Per-attempt timeout; backoff on 429/5xx honouring `retry-after`; circuit breaker; embedding cache in front | Search degrades: keyword-only without embeddings, fused order without the reranker | ✅ 1.4 |
| 8 | api, worker → commerce API and help center (adapter) | HTTPS JSON, `/stores/<store>/…` | Sync | Scoped credential held by the adapter | Client timeout; retries only for reads and idempotent writes (`Idempotency-Key`); circuit breaker per adapter | `UpstreamError` → graceful escalation with context; a failed ingestion leaves the active KB version in place | ✅ reads (1.2), help-center articles (1.4), writes with `Idempotency-Key` and contract tests (2.3 part A); called by the executor (2.3 part B) |
| 8a | api, worker → the store's MCP server (order tools, for a store on MCP) | MCP over streamable HTTP, stateless, `/mcp` | Sync | Bearer token per store | Client timeout; the order changes carry idempotency keys, as over REST; the live tool list checked against the reviewed copy every 5 minutes | `UpstreamError` → "the order system is unavailable", as for the REST API; a tool not as reviewed isn't called (alert) | ✅ 4.8 |
| 9 | api, worker → helpdesk (adapter) | HTTPS JSON | Sync (escalation), async retry via worker | Scoped credential | Retries with idempotency on ticket creation | Escalation still recorded in SolveStar; ticket sync retried | ✅ 1.5 (simulated); durable retry and ticket status (polling) 2.4; console replies added to the ticket (2.6) |
| 9a | helpdesk → api | HTTPS `POST /webhooks/helpdesk/{tenant}` | Async | HMAC-SHA256 per tenant, with a timestamp (5 minutes) | The helpdesk retries (the simulated one 3 times) | The ticket is read at the next 15-minute poll | ✅ 2.6 part B: wakes the conversation's workflow |
| 10 | api, worker, gateway → Postgres | SQL (psycopg) | Sync | DB credential per service; api and worker statements filtered by tenant scope (2.5) | Connection pool, statement timeouts | Hard dependency: service unavailable; Multi-AZ failover in production | ✅ |
| 11 | api, gateway → Redis | RESP | Sync | Password / TLS in AWS | Short timeouts | Caches bypassed (cache errors are logged and treated as misses); chat rate limits and locks let requests through | ✅ gateway embedding cache (1.4); chat rate limits, turn locks, client message ids (1.6) |
| 12 | api → Temporal | gRPC (Temporal SDK) | Async (start, signal) | mTLS in AWS | SDK retries; 3 s timeout to start a workflow | Chat unaffected; an approval goes to the support team instead, and the conversation isn't followed after the turn | ✅ approvals and conversation signals (2.4); `ticket_changed` from helpdesk webhooks (2.6); approval decisions from the console (2.6) and `make approve` |
| 13 | worker → Temporal | gRPC, task polling | Async | mTLS in AWS | Activity retry policies | Workflows resume after recovery | ✅ 2.4 |
| 14 | worker → SES | HTTPS (AWS SDK) / SMTP to Mailpit locally | Async | IAM role | Workflow retries delivery | Alert after threshold | ✅ 3.2 part A: SMTP to Mailpit (the `EmailSender` port), retried with backoff for a day, then the conversation goes to the support team; SES in 4.4 |
| 15 | web → IdP | OIDC | Sync | OIDC client | Standard | Staff cannot sign in; customer chat unaffected | ✅ authorization code with PKCE, refresh, sign-out (2.6 part A); the api fetches the IdP's signing keys |
| 16 | All services → telemetry (OTel collector, Langfuse) | OTLP, HTTPS | Async | Internal | Buffered, dropped under pressure | Never blocks a request | ✅ 4.1, 4.2: traces, metrics, and logs over OTLP/HTTP to the collector; traces to Tempo without the model calls' payloads, the model calls to Langfuse with them (masked), logs to Loki; metrics scraped by Prometheus |

**Cross-cutting rules:**
- Only the gateway talks to model providers; only adapters talk to customer systems. Both hold their own credentials, which the model never sees.
- Every outbound call has a timeout. Retries happen only for idempotent operations or with idempotency keys, within retry budgets.
- Every request carries the tenant id and a trace id end to end.

---

## 5. Build status summary

| Component | Status | Item |
|---|---|---|
| Monorepo, tooling, local infrastructure, CI config | ✅ | 1.1 |
| Domain models and ports, Eastwind adapter (reads), simulated commerce API and data | ✅ | 1.2 |
| SolveStar schema (6 tables), tenant config and sync | ✅ | 1.2 |
| LLM gateway: routes, resilience, metering | ✅ | 1.3 |
| Knowledge base and retrieval, embeddings | ✅ | 1.4 |
| Agent, read tools, order-level verification, escalation, simulated helpdesk | ✅ | 1.5 |
| Chat channel (api) | ✅ | 1.6 part A |
| Chat widget and demo storefronts | ✅ | 1.6 part B |
| Eval framework: golden, adversarial, and triage suites, LLM judge, CI gate | ✅ | 1.7 |
| Account-level verification by one-time code | ✅ | 2.1 |
| Policy engine (library and tenant policies; called by actions from 2.3) | ✅ | 2.2 |
| Write actions: store side, action executor, the agent's write tools, `live` and `dry_run` per tenant | ✅ | 2.3 |
| Worker and approvals on Temporal | ✅ | 2.4 part A |
| Escalations and the conversation lifecycle on Temporal | ✅ | 2.4 part B1 |
| Ingestion workflow on Temporal | ✅ | 2.4 part B2 |
| Tenancy hardening: tenant scope in the data layer, tools and chat limits per tenant, isolation tests | ✅ | 2.5 part A |
| Gateway tenancy: service key, known tenants, route overrides, budgets, rate limits | ✅ | 2.5 part B |
| Console sign-in (Keycloak realm, OIDC), role and store checks in the api, read-only conversations | ✅ | 2.6 part A |
| Console: escalation queue, live takeover, helpdesk webhooks | ✅ | 2.6 part B |
| Console: approvals, widget theme, policies edited by admins | ✅ | 2.6 part C |
| PII: prohibited data (cards, IDs, passwords) removed before storage, models, tickets, and logs | ✅ | 2.7 part A |
| PII: personal data masked and encrypted | ✅ | 2.7 part B |
| Email channel: inbound, deduplicated and threaded | ✅ | 3.1 |
| Email channel: replies and the workflow | ✅ | 3.2 part A |
| Email channel: verifying senders (SPF, DKIM) | ✅ | 3.2 part B |
| Email evals: golden and adversarial email cases through the real email path | ✅ | 3.3 |
| Tracing: OpenTelemetry across the services, one trace per conversation turn, JSON logs with trace ids | ✅ | 4.1 part A |
| Metrics (DESIGN.md §16.2) and LLM traces in Langfuse, self-hosted | ✅ | 4.1 part B |
| Dashboards, SLOs, alerts with runbooks, logs in Loki | ✅ | 4.2 part A |
| Business dashboard in the console | ✅ | 4.2 part B |
| Container images (x86 and ARM) and the stack from images | ✅ | 4.3 part A |
| CI: images built, checked, scanned on every run; pushed from `main` to a registry | ✅ | 4.3 part B; to ECR: 4.4 part C |
| Bedrock as the fallback platform | ✅ | 4.4 part A |
| AWS: Terraform, demo, staging, and production profiles, created and destroyed on demand | ✅ | 4.4 part B |
| Deploying from CI: staging, smoke test, promotion to production | ✅ | 4.4 part C |
| Domain (appliedaieng.com) | ✅ | 4.5 part A |
| Observability on AWS (Grafana, alerts, traces, logs) | ✅ | 4.6 |
| Load and failure testing | 🔜 | 4.7 |
| A store's order tools from its MCP server, pinned and checked | ✅ | 4.8 |
| Rollout controls, shadow mode, simulator | ⏳ | Phase 5 |
| Email through SES (real mailboxes in and out) | ⏳ | 4.5 part B, last: after Phase 5 |
