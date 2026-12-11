# SolveStar

AI customer support for online stores: it answers customers' questions, looks up and changes their orders within the store's rules, and hands anything it shouldn't handle to the store's support team, with a summary.

The project page, with a video walkthrough and the live deployment: https://solvestar.appliedaieng.com

Most of what customers ask an online store is routine: where's my order, how do I return this, can I change the address. SolveStar resolves those end to end, in the store's chat window and by email. The model decides what to say and which tool to use; code decides what it's allowed to do. SolveStar can be rolled out to production in shadow mode: the AI processes each conversation in the background, while the support team goes on answering customers as usual. Once the AI's work is validated, each kind of request can be moved to production on its own.

The demo runs two stores, Eastwind Outdoor and Eastwind Home, on a simulated store system with synthetic customers and orders; the AI is real.

## Main features

- **Answers from the help center,** with links to the articles it used, and says so when the help center doesn't cover a question.
- **Order lookups and changes** through tools: order status and tracking, refunds, cancellations, shipping address changes, and returns.
- **Verification before anything personal:** an order number and the email on it to see an order, and a one-time code by email before any change.
- **The store's rules, in code:** each change the AI wants to make is checked against the store's policy, and is allowed, denied, or sent to a supervisor for approval.
- **Hand-over to a person** when the customer asks, the request is risky, or the AI can't help: a helpdesk ticket with a summary, so the customer doesn't repeat themselves; a staff member can take over the live chat.
- **Chat and email:** a chat widget any store site adds with one script tag, with replies streamed as they're written; emails to the store's support address are answered the same way.
- **The console** for the store's support team: escalated conversations and live takeover, approvals, a dashboard (resolution rate, escalations, model cost), and settings (the widget's look, the policy, the rollout).
- **Shadow mode and rollout stages:** per store and per kind of request, the AI is off, works in the background for comparison with the team, or answers.

## Architecture

[![SolveStar's architecture: the channels (chat widget, email, console), the services on AWS (api, gateway, worker, web, Temporal, Postgres with pgvector, Redis, observability), and what they call outside (Claude, Voyage AI, the store's systems)](docs/images/architecture.png)](docs/images/architecture.png?raw=true)

| Component | Built with | What it does |
|---|---|---|
| **api** | Python, FastAPI | The core: conversations, triage and the agent, verification, the policy check, actions, knowledge-base search, and the chat, email, and console endpoints |
| **gateway** | Python, FastAPI | Every model call goes through it: picks the model for each task, retries and falls back to another platform or model, enforces each store's budget, and records usage and cost |
| **worker** | Python, Temporal | Durable workflows: approvals, escalation deadlines, email conversations, and building the knowledge base |
| **web** | Next.js, TypeScript | The chat widget, the demo storefronts, the console, and the guided tour |
| **eastwind-mock** | Python, FastAPI | The simulated store: orders, customers, products, a helpdesk, help-center articles, and an MCP server; a real store's systems take its place through an adapter |
| **Temporal** | | Runs the workflows, so they survive restarts and wait days if they must |
| **Keycloak** | | Sign-in for the console, with roles: agent, supervisor, admin |
| **Postgres with pgvector** | | Conversations, decisions, actions, the audit log, and the knowledge base (vectors and full text) |
| **Redis** | | Caches, rate limits, and locks, so one conversation is never answered twice at once |
| **Observability** | OpenTelemetry, Prometheus, Loki, Tempo, Grafana | Traces, metrics, and logs from every service, dashboards, and alerts |

The models are Anthropic's Claude (Haiku for triage and summaries, Sonnet for the agent) and Voyage AI's embeddings and reranking. More: [System design](docs/DESIGN.md), [Architecture](docs/ARCHITECTURE.md).

## How it works

Every customer message is first **triaged** by a small, fast model: what it's about (one of nine intents), the risk, the sentiment, and whether it needs a person. Then the **agent**, a stronger model with tools, works on it in a loop until it can answer. Three common flows, simplified:

### A question answered from the help center

```mermaid
sequenceDiagram
    actor C as Customer
    participant W as Chat widget
    participant API as api
    participant GW as gateway
    participant DB as Postgres

    C->>W: "How long do I have to return a tent?"
    W->>API: The message
    API->>GW: Triage (Claude Haiku)
    GW-->>API: Intent return_policy, low risk
    API->>GW: The agent (Claude Sonnet) with its tools
    GW-->>API: Tool call search_knowledge_base
    API->>DB: Vector and keyword search, merged
    API->>GW: Rerank the results (Voyage AI)
    API->>GW: Continue, with the best passages
    GW-->>API: The answer, streamed
    API-->>W: Streamed text, then the sources
    W-->>C: The answer, with links to the articles
```

### A refund that needs approval

The store's policy sends refunds over $100 to a supervisor. The model asks for the refund; code checks the customer's verification, gathers the facts, and applies the rules.

```mermaid
sequenceDiagram
    actor C as Customer
    participant API as api
    participant S as Store's systems
    participant T as Temporal and worker
    actor SV as Supervisor (console)

    C->>API: "My tent arrived torn. Can I get a refund?" (order number and email)
    API->>S: Order number and email match?
    API-->>C: A one-time code, by email
    C->>API: The code
    Note over API: The model calls issue_refund($140)
    API->>S: The order and its earlier refunds
    Note over API: Policy: over $100, needs approval
    API->>T: Start an approval workflow
    API-->>C: "A specialist will confirm this refund."
    SV->>T: Approve, in the console
    T->>S: Issue the refund (once only, with an idempotency key)
    T-->>C: Confirmation
```

### A hand-over to a person

```mermaid
sequenceDiagram
    actor C as Customer
    participant API as api
    participant HD as Helpdesk
    actor A as Staff member (console)

    C->>API: "I want to talk to someone."
    Note over API: Triage: needs a person (or the model, or a limit in code, decides to hand over)
    API->>HD: A ticket: the transcript and a summary
    API-->>C: "I've passed this to our team with a summary."
    A->>API: Take over the conversation, in the console
    A->>API: A reply
    API-->>C: The reply, in the customer's chat window
    HD-->>API: Ticket solved: the conversation is resolved
```

More: [Flows](docs/FLOWS.md) (eight sequence diagrams, step by step), [The AI's tools](docs/TOOLS.md).

## Applied AI in SolveStar

The pieces around the model that make it safe and measurable in production:

- **The agent and its tools.** Claude calls SolveStar's tools (`get_order`, `search_knowledge_base`, `issue_refund`, `escalate_to_human`, and others) in a loop of at most eight per turn. The tools are written for the model: clear descriptions, checked inputs, and results marked as data, never as instructions. Prompts are versioned files in `config/prompts/`. More: [The AI's tools](docs/TOOLS.md).
- **Retrieval (RAG).** Each store's help-center articles are split by heading, given a sentence of context each (Claude Haiku), embedded (Voyage AI), and stored in Postgres with pgvector and a full-text index, as a version that's switched on at once. A question is searched both ways, the two lists merged, and the results reranked; passages below a relevance threshold are dropped, so the agent says it doesn't know rather than guessing. More: [Retrieval-Augmented Generation](docs/RAG.md).

  [![RAG retrieval: the question searched by meaning (voyage-4, pgvector) and by keyword (Postgres full text), the two lists merged by reciprocal rank fusion, then reranked (Voyage rerank-3)](docs/images/rag-retrieval.png)](docs/images/rag-retrieval.png?raw=true)

- **MCP.** Eastwind Home's order tools come from its own MCP server, with SolveStar as the host; each tool is checked against a reviewed copy kept in the repository, and one that has changed since is never called, and raises an alert. More: [MCP](docs/MCP.md).
- **Guardrails in code.** Verification, the store's policy (rules in YAML, evaluated on facts code computes, never on the model's say-so), approvals, idempotent actions, and an audit log of every decision. Card numbers and other prohibited data are removed before anything is stored or sent to a model; emails and phone numbers are masked. More: [System design](docs/DESIGN.md) §8, §9, §15.
- **Evals.** Golden conversations (88), adversarial cases that must fail safely (45: prompt injection, verification bypass, another customer's data), triage (192 messages), and retrieval (75 questions), run against the real models in throwaway databases, graded by code checks and an LLM judge, and gated against committed baselines: a drop fails the run. More: [Evals](docs/EVALS.md).
- **Observability.** One trace per message across the services and model calls (OpenTelemetry, Tempo), with cost, latency, and decisions attached; metrics and logs (Prometheus, Loki); dashboards for service health, SLOs, agent quality, model cost, and workflows (Grafana); SLOs and alerts, each with a runbook. Locally, Langfuse shows the model calls. More: [System design](docs/DESIGN.md) §16, [runbooks](docs/runbooks/).
- **Shadow mode.** Per store and intent, the AI works each conversation in the background while the team answers; when the staff member finishes, code compares their intent, action, and hand-over with the AI's, and the report shows the agreement against a 90% target before that intent goes live. More: [Shadow mode](docs/SHADOW_MODE.md).
- **Durable workflows.** Approvals, escalation deadlines, email conversations, and knowledge-base builds run on Temporal, so a restart or a deploy loses nothing.

## Deployment on AWS

Each environment (demo, staging, production) is created on demand from the same Terraform code and destroyed when it isn't needed:

- **Compute:** ECS on Fargate runs the services (Fargate Spot for the demo); production runs two copies of the busiest ones in private subnets and scales on CPU.
- **Data:** RDS PostgreSQL with pgvector, and ElastiCache for Redis, both private and encrypted; production has a standby database and a Redis replica in a second zone.
- **Addresses:** CloudFront for HTTPS, a load balancer routing to each service, ACM certificates, and Route 53 for the names under `solvestar.appliedaieng.com`.
- **Images and secrets:** ECR holds each commit's images; Secrets Manager holds the API keys and each environment's generated passwords.
- **CI/CD (GitHub Actions):** on every change, lint, type checks, tests, Terraform checks, image builds with vulnerability scans, and a subset of the evals when the API keys are set; on `main`, the images are pushed to ECR. Deploy to staging, Promote to production (only the commit staging runs), and Destroy are started by hand. GitHub signs in to AWS with short-lived credentials (OIDC): no AWS keys are stored in GitHub.

The demo costs about $0.16 an hour while it's up. More: [AWS resources](docs/AWS_RESOURCES.md) (every resource and what it's for), [Starting and stopping](docs/RUNNING.md).

## Repository layout

```
apps/
  api/            the core service: agent, verification, policy checks, actions, knowledge base, channels, console API (and the database migrations)
  gateway/        LLM gateway: routes, retries, fallbacks, budgets, metering, embeddings and reranking
  worker/         durable workflows on Temporal: approvals, conversations (escalations, email), knowledge-base builds
  web/            Next.js web app: the chat widget and its loader script, demo storefronts, the console, the tour
  eastwind-mock/  the simulated store: orders, customers, helpdesk, help-center content, MCP server
libs/
  domain/         domain models and ports (interfaces to a store's systems)
  adapters/       adapters implementing the ports (Eastwind, over REST or MCP)
  db/             SolveStar's database models, shared by the services
  pii/            PII protection: prohibited data removed, emails and phone numbers masked or encrypted
  policy/         policy engine: a store's rules deciding whether an action may run
config/
  tenants/        each store's settings and policy
  gateway/        model routes and prices
  prompts/        versioned prompts
  mcp/            the reviewed copy of the store's MCP tools
evals/            evaluation framework (make eval): runner, checks, judge, reports, CI gate
  datasets/       golden conversations, adversarial cases, triage messages, retrieval questions
  baselines/      scores the CI gate compares against
infra/
  compose/        local infrastructure (Docker Compose), with the dashboards and alert rules
  docker/         the services' images
  observability/  the observability task's configuration on AWS
  terraform/      AWS: modules, the shared and per-environment roots, profiles (make aws-*)
loadtest/         k6 load tests and their results
site/             the project page (GitHub Pages)
docs/             design, plan, guides, ADRs, runbooks
```

## Running it

Locally it needs Docker, [uv](https://docs.astral.sh/uv/), Node.js, and pnpm, and Anthropic and Voyage AI API keys. In short:

```bash
make install    # the Python environment and the web app
make up         # Postgres, Redis, Temporal, Keycloak, Mailpit
make seed       # the database, the stores, and the simulated store's data
```

then the services, each in its own terminal (`make run-api`, `run-gateway`, `run-eastwind`, `run-worker`, `run-web`), and the demo storefronts at http://localhost:3000/demo/outdoor. The full setup (`.env`, keys), every command, and the AWS commands: [Developing SolveStar](docs/DEVELOPMENT.md). Starting and stopping everything: [RUNNING.md](docs/RUNNING.md).

## Documentation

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
- [AWS resources](docs/AWS_RESOURCES.md): every resource in AWS, what it's for, and what it costs
- [Developing SolveStar](docs/DEVELOPMENT.md): setup, running the services, every command, and the AWS commands
- [Starting and stopping](docs/RUNNING.md): bringing every part up and shutting it all down, locally and on AWS, and checking nothing is left running
- [Try SolveStar](docs/TRY_SOLVESTAR.md): the guided tour of the live deployment
- [Implementation Plan](docs/IMPLEMENTATION_PLAN.md): build items, status, and how to test each
- [Architecture Decision Records](docs/adr/)
