# SolveStar: System Design

| | |
|---|---|
| **Status** | Draft v0.1 |
| **Last updated** | 2026-11-18 |
| **Related** | [Project Plan](PROJECT_PLAN.md), [ADRs](adr/) |

This document describes **how** SolveStar is built. The [Project Plan](PROJECT_PLAN.md) describes **what** is delivered and **why**. Significant decisions are recorded as ADRs (§24).

---

## 1. Design Principles

1. **Customer onboarding is configuration, content, and adapters, with no core code changes.** The core never talks to a customer system directly; it talks to internal interfaces.
2. **The LLM proposes; deterministic code disposes.** Every action the model requests passes through a deterministic policy engine and an action executor. The model never holds credentials.
3. **Trust is earned in stages.** Every action supports `live`, `shadow`, and `dry_run` execution, controlled per tenant and per intent at runtime.
4. **Evals are a release gate, not a report.** Prompt, model, retrieval, and policy changes ship only if evals pass.
5. **When in doubt, reassign to a human rather than risk a wrong answer.** When any dependency fails or confidence is low, the conversation is reassigned to a human agent with full context.
6. **Everything is observable.** Every request is traced end to end, with cost, latency, and decisions attached, and PII masked.
7. **Same code everywhere.** Local, demo, staging, and production differ only in configuration and Terraform variables.
8. **Boring technology where possible.** Postgres for relational, vector, and configuration data; plain SDK calls instead of agent frameworks; managed AWS services where they fit.

---

## 2. Architecture Overview

For all components, their interactions, and build status, see [ARCHITECTURE.md](ARCHITECTURE.md).

```mermaid
flowchart LR
    subgraph Channels
        W[Chat widget]
        E[Inbound email<br/>SES]
    end

    subgraph SolveStar
        API[API service<br/>channels, conversations,<br/>agent orchestrator, admin]
        GW[LLM gateway<br/>routing, caching,<br/>fallbacks, budgets]
        WK[Workflow workers<br/>Temporal]
        WEB[Web app<br/>console, admin, dashboards]
        PE[Policy engine<br/>library]
        AX[Action executor<br/>live / shadow / dry_run]
    end

    subgraph Data
        PG[(Postgres<br/>+ pgvector)]
        RD[(Redis)]
        TP[Temporal server]
    end

    subgraph External
        LLM1[Claude<br/>Anthropic API]
        LLM2[Claude<br/>Amazon Bedrock]
        EMB[Embeddings<br/>provider]
    end

    subgraph Customer systems via adapters
        OMS[Orders]
        CRM[Customers]
        HD[Helpdesk]
    end

    W -->|HTTPS + SSE| API
    E -->|webhook| API
    WEB --> API
    API --> GW
    WK --> GW
    GW --> LLM1
    GW --> LLM2
    GW --> EMB
    API --> PE --> AX
    WK --> AX
    AX --> OMS
    AX --> CRM
    AX --> HD
    API --> PG
    API --> RD
    GW --> RD
    WK --> PG
    API --> TP
    WK --> TP
```

### 2.1 Deployable services

The system is a **modular monolith plus three focused services**. Module boundaries inside the API service are enforced in code, so modules can be split out later if scale requires it.

| Service | Language | Responsibility | Scales on |
|---|---|---|---|
| `api` | Python (FastAPI) | Channel endpoints (chat SSE, email webhook), conversations, agent orchestrator, identity verification, admin and console APIs | Concurrent chat streams |
| `gateway` | Python (FastAPI) | All LLM and embedding calls: routing, fallbacks, caching, budgets, metering, guardrail hooks | LLM request volume |
| `worker` | Python (Temporal SDK) | Long-running workflows: email conversations, approvals, escalation timers, KB ingestion, retention, eval runs | Workflow backlog |
| `web` | TypeScript (Next.js) | Chat widget bundle, agent console, admin console, business dashboards | Page traffic |
| `simulator` | Python (job) | Synthetic traffic generator with human-baseline labels (demo and tests) | Run on demand |

**Why not microservices:** the domain is small and changes together. A modular monolith gives one deployment unit for most logic, simple local development, and in-process calls for the latency-critical chat path. The gateway is separate because it is shared by every caller, has its own scaling and failure profile, and enforces cross-cutting budgets. Workers are separate because workflows have different runtime characteristics (long-lived, retry-heavy).

### 2.2 Modules inside `api`

```
channels/       chat (SSE), email (webhook intake), channel abstraction
conversations/  conversation + message persistence, state machine
agent/          triage, resolution loop, tool registry, prompt assembly
retrieval/      hybrid search, reranking (embeddings via gateway)
policy/         policy engine (pure library, also used by worker)
actions/        action executor, execution modes, idempotency, audit
identity/       customer verification (OTP, signed tokens), console auth (OIDC)
privacy/        PII detection and masking
rollout/        stage per tenant × intent, canary bucketing, feature flags
tenants/        tenant config loading and caching
admin/          KB, policies, rollout, config APIs
analytics/      KPI queries for dashboards
```

---

## 3. Channel Abstraction

All channels convert to and from one normalized envelope. The agent core never sees channel-specific data.

```python
class InboundMessage(BaseModel):
    tenant_id: str
    channel: Literal["chat", "email"]          # later: "sms", "whatsapp", "voice"
    conversation_ref: str                       # chat session id or email thread id
    sender: SenderIdentity                      # verified/unverified identity claims
    text: str                                   # PII-masked for sensitive classes
    attachments: list[AttachmentRef]
    received_at: datetime
    channel_metadata: dict                      # e.g. email Message-ID, In-Reply-To

class OutboundMessage(BaseModel):
    conversation_id: UUID
    body: ResponseBody                          # structured: text blocks, citations, actions taken
    delivery: Literal["immediate", "hold_for_approval"]
```

As built so far (1.6), `InboundMessage` has the tenant, channel, conversation reference, text, and `wants_person` (the customer chose "talk to a person"); the other fields arrive with the email channel. The chat channel streams the agent's events directly rather than building an `OutboundMessage`.

Each channel has a **renderer** that formats `ResponseBody` for its medium: streaming markdown-lite for chat, a full HTML/plain-text email with quoted history for email, and (later) short plain text for SMS.

| Channel | Transport | Notes |
|---|---|---|
| Chat | HTTPS POST + Server-Sent Events for streaming | SSE works through ALBs and proxies without WebSocket upgrades |
| Email | SES inbound → S3 + SNS → `api` webhook → Temporal workflow | Async; deduplicated by `Message-ID`; threaded by `In-Reply-To` / `References` |

### 3.1 Helpdesk integration

The customer's helpdesk (e.g. Zendesk, Freshdesk, Gorgias) remains the **system of record for support cases**: human agents work there, and the customer's reporting, customer history, and QA processes run on it. SolveStar integrates with it through the `HelpdeskService` port; it does not replace it.

**What each system holds:**

| Helpdesk (business record) | SolveStar database (working copy + AI layer) |
|---|---|
| Ticket per conversation, customer-visible transcript, AI summary, final status, tags (`ai_resolved`, `intent:refund`) | Live conversation state, AI decisions (model, prompt version, cost), tool calls, policy decisions, action idempotency, shadow-mode records, masked text and encrypted PII tokens |

**Sync:** on escalation, SolveStar creates or updates a ticket with the transcript, a summary (intent, what was tried, verification status), and hands it to the right queue. On AI resolution, it logs a solved ticket so every case appears in the helpdesk. Timing is configurable per tenant (default: at escalation and resolution; optionally a ticket at conversation start for live supervision). Internal AI data and shadow-mode activity are never written to the helpdesk. `conversations.helpdesk_ticket_id` links the two.

**Integration patterns** (per channel, per tenant):

| | A. SolveStar in front | B. SolveStar behind the helpdesk |
|---|---|---|
| Chat | SolveStar chat widget | Helpdesk chat hands off to SolveStar |
| Email | Support address routes to SolveStar (SES) | Email arrives in the helpdesk; webhook to SolveStar, which replies via the helpdesk API |
| Helpdesk sees | Transcript at escalation / resolution | Everything, live |
| Best for | Chat, new channels | Email at customers with established helpdesk workflows |

The build implements pattern A for chat and email; pattern B is an additional channel adapter. Customers commonly mix them (A for chat, B for email).

**Customers without a helpdesk** (stretch goal): a built-in `HelpdeskService` adapter stores tickets in the SolveStar database, and the agent console provides lightweight ticket management. In the demo, the agent console plus a simulated helpdesk stands in for the customer's helpdesk.

---

## 4. Request Flows

For end-to-end flows from first message to resolution or escalation, the conversation lifecycle, and degraded-dependency paths, see [FLOWS.md](FLOWS.md).

### 4.1 Chat message

```mermaid
sequenceDiagram
    participant C as Customer (widget)
    participant A as api
    participant P as privacy
    participant T as triage (via gateway)
    participant R as resolution agent (via gateway)
    participant X as action executor
    participant DB as Postgres

    C->>A: POST /chat/messages
    A->>P: detect + mask sensitive PII
    A->>DB: persist message
    A->>T: classify intent, risk, language
    alt escalate immediately (human requested, abuse, unsupported)
        A-->>C: handoff message (SSE)
    else resolve
        loop tool-use loop (max N steps)
            A->>R: messages + tools (streaming)
            R-->>A: text deltas / tool calls
            A-->>C: stream text (SSE)
            A->>X: execute tool (policy-checked, mode-aware)
            X-->>A: result
        end
        A->>DB: persist reply, decisions, actions, trace ids
        A-->>C: done event (citations, actions summary)
    end
```

### 4.2 Action requiring approval

1. The agent calls `issue_refund(order_id, amount, reason)`.
2. The action executor asks the policy engine → `require_approval` (amount above tenant threshold).
3. The executor starts an `ApprovalWorkflow` in Temporal and returns `{status: "pending_approval"}` to the agent, which tells the customer a specialist will confirm.
4. The approval appears in the agent console. A supervisor approves, edits, or rejects.
5. The workflow resumes: executes the action (idempotent), notifies the customer on their channel, writes the audit record.
6. If no decision within the SLA, the workflow escalates (reminder, then reassignment) and informs the customer.

While a request waits, the same action on the same order isn't sent for approval again, from any conversation: the agent tells the customer it's already being reviewed (the action executor, before the policy).

### 4.3 Email

1. SES receives mail → stores raw MIME in S3 → SNS notifies `api`.
2. `api` validates the signature, parses MIME, deduplicates by `Message-ID`, resolves the thread, and starts or signals an `EmailConversationWorkflow` (workflow id = thread id, so duplicates are idempotent).
3. The workflow runs the same agent pipeline as chat (non-streaming), with email-specific verification rules.
4. The reply is sent via the email adapter or held for approval, depending on rollout stage.

**As built (3.1): inbound email** (`email/`, steps 1 and 2 up to storing the message; the workflow and replies are 3.2).
- **The endpoint:** `POST /webhooks/email/inbound` takes the raw email, signed with HMAC and a timestamp like the helpdesk webhooks, with one secret per deployment (`EMAIL_WEBHOOK_SECRET`; without it, 404). In AWS, an adapter in front turns SES's notification and the email in S3 into this call (4.4); locally, `make email` builds an email, puts a copy in Mailpit, and delivers it.
- **Parsing** (Python's standard library): the plain-text part, or the HTML part as text; encoded headers; only the new text, without the quoted earlier messages ("On … wrote:", Outlook's "Original Message" and "From:" blocks, lines starting with `>`, a `<blockquote>`) and the signature after `-- `. Attachments are noted by name, not stored.
- **The store** is the one whose `email.address` (tenant config) is among the recipients (To, Cc, Delivered-To); an email to no store's address is ignored (202).
- **Duplicates:** an email is recorded once per `Message-ID` per store (`email_messages`, a unique key), so a repeated delivery, even at the same moment, stores nothing (202 `duplicate`). An email without a `Message-ID` gets one from a hash of its content.
- **Threads:** an email joins the thread of the first email it names that SolveStar has: `In-Reply-To`, then `References` from the latest. Otherwise it starts a thread, whose id is its own `Message-ID`. The conversation is the store's open one for (`email`, thread id), so a reply to a closed conversation starts a new one in the same thread. Not by subject.
- **Stored** as the customer's message, with prohibited data removed (audited as `pii.removed`) and emails and phone numbers as placeholders (§15); the sender's address is kept encrypted. The raw email isn't kept.

**As built (3.2 part A): answering email** (`email/replies.py`, `email/render.py`). Steps 3 and 4, without rollout stages (5.1) and sender verification (part B).
- **The workflow** is the conversation's `ConversationWorkflow`, rather than a separate one per thread: a thread can span conversations (a new one after the last was closed), and one workflow per conversation keeps the agent's turns in order. Each stored email (and each repeat delivery) wakes it with an `email` signal; before each lifecycle step, it answers the conversation's emails one at a time in the order they arrived, then sends each reply. If it can't be woken, the endpoint answers 503, so the mail service delivers again. The change is guarded with Temporal's `patched`, so workflows started before it replay unchanged (a recorded history is replayed in a test).
- **The agent's turn** is the same as chat's, not streamed: the message was recorded on arrival (`InboundMessage.recorded`), so it isn't recorded again. The resolution prompt (`v9`) has the channel's own lines: for email, "You answer the store's customers by email", "reply with the code", and to write nothing before calling tools, since everything in a turn is one email. Chat's prompt is v8's, unchanged. A notice comes first if prohibited data was removed. A conversation a person has taken over gets no AI reply. Tried twice; then the conversation goes to the support team.
- **The reply** is an outbound row in `email_messages`, threaded on the customer's email (`In-Reply-To`, `References`, "Re:"), with its own `Message-ID`, sent from the store's support address. The renderer makes a plain-text part (links written out) and an HTML part, adds the store's sign-off, and quotes the customer's email.
- **Sending** goes through the `EmailSender` port (SMTP to Mailpit locally; SES in 4.4), retried with backoff for a day with the same `Message-ID`; then it's marked failed, audited (`email.failed`), and the conversation goes to the support team.
- **People reply** from the console in an email conversation, and it's emailed the same way; handoffs create the ticket with the sender as requester, so the team's replies from the helpdesk reach them.

**As built (3.2 part B): verifying email senders** (§14.2).
- **SPF and DKIM** come from the delivery, not the email (which a sender could forge): the relay sends the results as request headers (`X-Email-SPF`, `X-Email-DKIM`), covered by the request's signature; SES's verdicts in AWS, `make email` locally (`SPOOFED=1` fails them). An email whose sender passed both is stored as `authenticated`.
- **The model sees who wrote:** each email reaches it with a "From:" line, and the email prompt (resolution `v10`) says to use that address for `verify_order` and `send_verification_code` unless the customer gives another, without asking for it.
- **`verify_order` by email** needs the email to be the authenticated sender's. If the sender isn't authenticated, or the email isn't theirs, it says so before the order is looked at, so the answer reveals nothing about the order and isn't a failed attempt; the agent offers a one-time code instead, which goes to the address on the account, and the customer replies with it.
- **A prompt's channel lines** are versioned with it, in `<version>.channels.yaml` beside the prompt file.

### 4.4 Shadow mode

Identical to live processing up to the action executor, which records the intended action (`would refund $42 on order 1234`) to `shadow_actions` and returns a simulated success. Customer-facing replies are written to `shadow_messages` and not delivered. The shadow comparison job joins AI decisions with what the human agent actually did (from the helpdesk adapter, or simulator labels in the demo).

As built (item 5.1):
- **Who answers.** A conversation whose intent's stage is `shadow` goes to the support team as a handover does (its ticket, the team's queue, taking over the chat in the console), and the customer is told the team will reply. In the demo, the people are the console's agents.
- **The AI's turn.** For each customer message, the worker's `ShadowWorkflow` (one per conversation, messages one at a time) runs the AI's whole turn (triage, retrieval, the order tools, the resolution model) in the conversation's hidden **twin** (`conversations.shadow_of`), which holds the AI's own verifications, codes, transcript, and costs. Its context is the conversation as it went: the customer's messages and the team's replies, not its own earlier drafts. Without a worker (the terminal chat, tests), the turn runs in the request.
- **Nothing reaches the customer or the store.** The executor validates, checks verification and the policy as live, records the action and the policy's decision in `shadow_actions`, and tells the model what live mode would have; handovers are recorded on the twin (no ticket); one-time codes are recorded, never sent.
- **Verification by code in shadow.** The customer can't enter a code that was never sent, and this store's policy requires a verified account for every action; so an address on an account counts as verified once the AI sends it a code, as if the customer had entered it, and its would-be actions are judged on the policy rather than refused for want of a code. Its would-be reply may still say it's sending a code (written before the tool answers), then go on in the same reply as if the customer had entered it.
- **Kept apart.** Twins are never listed in the console or counted on the dashboard; their failed verifications and codes don't count toward the limits across conversations (so the AI's attempts never lock a real customer out).
- **The AI's side in the console.** A shadowed conversation shows the AI's would-be reply under each customer message, marked as not sent, with its would-be actions and the policy's decision on each. While the conversation is with the team, these are hidden from whoever has it, and, while nobody has it, from agents (any of them may take it), so they can't sway what the staff member does; supervisors and other agents see them, and everyone does once it's finished.
- **The human baseline.** The staff member who has the conversation finishes it in the console with what they did: the intent, and the action (none, a refund with its amount, a cancellation, an address change, a return, or handed on) on which order. Finishing resolves the conversation and solves its ticket (with a comment saying what they did); conversations that aren't shadowed are still resolved from the helpdesk. Rather than a comparison job reading the helpdesk, the staff member states it, since the demo's people act in SolveStar's console.
- **The comparison** (`agent/agreement.py`), made once at finishing and stored in `shadow_outcomes`: the intent (the AI's is its twin's latest triage); the action (the AI's is its last would-be change the policy allowed or sent for approval: the same change on the same order, a refund's amount within 5%, or neither changed anything); and the hand-over (the AI handed over by its own reasoning, and the staff member handed it on, or neither). The conversation agrees when all three do.
- **The shadow report** (console, supervisors and admins; 7 or 30 days): per intent (the staff member's), the conversations finished and the agreement on each comparison and on all three, against the 90% target; the would-be actions the policy would have denied (the target is none); and each disagreement, linking to its conversation. The metrics `shadow.agreements` (by store, intent, what was compared, and whether it agreed) and `shadow.turns` are on Grafana's agent-quality dashboard.

---

## 5. Agent Design

### 5.1 Two stages

| Stage | Model (default) | Output | Purpose |
|---|---|---|---|
| **Triage** | Fast model (`claude-haiku-5-5`), low effort | Structured output: `intent`, `confidence`, `risk`, `sentiment`, `language`, `needs_human`, `abusive` | Routing, rollout-stage lookup, early escalation, analytics |
| **Resolution** | Stronger model (`claude-sonnet-5-5`), effort tuned per intent | Streaming text + tool calls | Answer questions, gather information, take actions |

Model IDs, effort levels, and routing are tenant configuration resolved by the gateway, not hard-coded. A larger model (`claude-opus-5-5`) is benchmarked against the default in the eval suite; routing changes are driven by eval results and cost per resolution.

### 5.2 Orchestration

A plain tool-use loop over the Anthropic SDK (no agent framework; see ADR-001):

- **Step limit** per turn (default 8 tool calls) and a **cost budget** per conversation (default $0.50; cost rather than tokens, because cached tokens cost a tenth of uncached ones); exceeding either escalates.
- **Tool choice** is `auto` with `strict: true` tool schemas, so arguments always validate. Behavior is steered by the system prompt rather than forced tool choice.
- **Parallel tool calls** are executed concurrently and returned together.
- **Tool inputs** are validated against their schemas again server-side before execution; invalid inputs return an error result to the model.
- **Stop reasons** are always checked; refusals and truncation are handled explicitly (§6.4).
- **Conversation state** is persisted after every step so a crashed process can resume or hand off cleanly. The model's transcript (`agent_messages`) is stored exactly as sent and received and only appended to: thinking blocks are only valid in the unchanged conversation that produced them, and an edited history also loses the prompt cache.
- **Links in answers** are checked in code: only links to the tenant's own help-center articles are kept.
- **Notes to itself** are kept out of replies in code (`agent/notes.py`): each step's first sentence is held until complete; if it starts like a note ("Eligible…", "Need…") and the step then calls tools, the note is dropped from the stream and the recorded reply, and kept in the transcript. Replies start streaming one sentence later.

### 5.3 Tools

| Tool | Kind | Verification required |
|---|---|---|
| `search_knowledge_base(query)` | Read | None |
| `verify_order(order_id, email)` | Identity | n/a (raises the conversation to order-level for that order) |
| `get_order(order_id)` | Read | Order-level for that order, or account-level for the account's orders |
| `list_recent_orders()` | Read | Account-level |
| `get_shipment_tracking(order_id)` | Read | Order-level for that order, or account-level for the account's orders |
| `send_verification_code(email)` / `check_verification_code(code)` | Identity | n/a (raise the conversation to account level) |
| `create_return(order_id, items, reason)` | Write | Account-level |
| `issue_refund(order_id, amount, reason)` | Write | Account-level |
| `update_shipping_address(order_id, address)` | Write | Account-level |
| `cancel_order(order_id, reason)` | Write | Account-level |
| `escalate_to_human(reason, summary)` | Control | None |

Tools are registered per tenant from configuration; a tenant only sees the tools its policies enable. Tool results returned to the model are **minimal and masked** (e.g. last 4 of phone, city-level address unless the task needs more).

### 5.4 Prompt structure and caching

```
[tools]                         stable per tenant + tool-set version     ┐
[system: core instructions]     stable per prompt version                │ cached prefix
[system: tenant brand + policy] stable per tenant config version         ┘
[messages: conversation]        grows each turn (cache breakpoint on latest turn)
[system message mid-conversation: per-turn context, e.g. verification state]
```

- Stable content first so prompt caching applies across conversations of the same tenant.
- Nothing volatile (timestamps, request ids) in the cached prefix.
- Per-turn operator context (verification status, rollout stage) is appended as a mid-conversation system message rather than editing the top-level system prompt, which keeps the prefix cached and gives operator instructions a channel separate from user text. Not used yet: Phase 1 has no per-turn context, and order verification (item 1.5) is reported in tool results, which also works on the fallback model (`claude-sonnet-5` does not accept mid-conversation system messages).
- Retrieved KB content is returned as tool results, clearly delimited as untrusted data.
- Prompts are versioned files, `config/prompts/<name>/<version>.md`, filled only from tenant configuration; every `ai_decisions` row records the version used.

### 5.5 Escalation rules

Escalate to a human when any of the following holds:
- Customer asks for a human.
- Triage confidence below threshold, or intent not enabled for the tenant (from item 5.1; in Phase 1 every intent is enabled and low confidence leads to a clarifying question instead).
- Policy engine returns `deny` for an action the customer needs, or verification fails repeatedly.
- Step limit or cost budget exceeded; repeated tool errors.
- Abusive messages: insults, harassment, or threats aimed at the store's people, implied threats included ("you'll regret this"); anger at the store, or a threat of a bad review or legal action, is not abuse (it may be high risk).
- Negative sentiment combined with a high-risk intent.
- Any dependency degradation that prevents a correct answer (§19).

A conversation handed to the team is followed until its ticket is solved: with no reply from a person by the tenant's first-response deadline (in its support hours), the customer is told it's still with the team, and the ticket gets a note (§11).

Escalation always includes an AI-generated **handoff summary**: intent, what was tried, verification state, relevant orders, and suggested next steps.

---

## 6. LLM Gateway

An internal service that every LLM and embedding call goes through (ADR-002).

### 6.1 Interface

```
POST /v1/generate        # non-streaming
POST /v1/generate/stream # SSE passthrough of model events
POST /v1/embed           # vectors for texts (query or document), via the embedding cache
POST /v1/rerank          # documents ordered by relevance to a query
```

Callers send a **route name** (e.g. `triage`, `resolution`, `judge`, `contextualize`, `embed`, `rerank`) plus `tenant_id` and the payload. The gateway resolves the route to a concrete model, platform, and parameters from configuration. Embed routes have no fallbacks: vectors from another model would not match those already stored.

### 6.2 Routing configuration

```yaml
routes:
  triage:
    primary:   { platform: anthropic, model: claude-haiku-5-5, effort: low }
    fallbacks:
      - { platform: bedrock, model: anthropic.claude-haiku-5-5 }
    timeout_ms: 4000
  resolution:
    primary:   { platform: anthropic, model: claude-sonnet-5-5, effort: medium }
    fallbacks:
      - { platform: bedrock, model: anthropic.claude-sonnet-5-5 }
    timeout_ms: 30000
    ttft_timeout_ms: 3000
  judge:
    primary:   { platform: anthropic, model: claude-haiku-5-5 }
```

Tenants can override routes (e.g. a customer that requires Bedrock-only). As built (2.5): `routes:` in `config/tenants/<id>/gateway.yaml` replaces default routes by name for that tenant (same kind; every model priced).

### 6.3 Resilience

| Mechanism | Behavior |
|---|---|
| Timeouts | Per-route total timeout and time-to-first-token timeout for streams |
| Retries | Exponential backoff with jitter on 429 / 5xx / connection errors; respect `retry-after`; never retry 4xx validation errors |
| Fallbacks | Same model on the secondary platform (Anthropic API ↔ Bedrock), then a configured downgrade; final outcome is a typed `unavailable` error that callers turn into an escalation |
| Circuit breaker | Per platform + model; opens on error rate / latency, half-open probes |
| Hedging (optional) | For triage only: second request after p95 latency, first response wins |
| Mid-stream failure | If a stream fails after text was sent to the customer, the turn is closed gracefully and retried as a new turn; never silently spliced |

As built (4.4 part A): every generate route's first fallback is the same model on Bedrock (`platforms/bedrock.py`, the Anthropic SDK's Bedrock client), through Bedrock's global cross-Region inference profiles (`global.anthropic.<model>`), which are priced like the Anthropic API. The gateway uses Bedrock only when `BEDROCK_REGION` is set; elsewhere the executor skips targets on a platform it wasn't given. Credentials come from the AWS chain: the ECS task's role in AWS, the `aws login` session's exported credentials locally.

### 6.4 Refusals and safety stops

Responses are checked for `stop_reason` before use. Refusals are handled with the API's refusal fallback mechanism where the model and platform support it; otherwise the gateway returns a typed `refused` result and the agent escalates with a neutral customer message.

### 6.5 Caching

| Layer | What | Key | Notes |
|---|---|---|---|
| Provider prompt cache | Tools + system prefix | Automatic (prefix match) | Biggest cost lever; hit rate tracked per route |
| Embedding cache | Query and chunk embeddings | `hash(platform, model, dimensions, input type, text)` | Redis, 30-day expiry |
| Retrieval cache | Search results | `tenant, kb_version, normalized query` | Invalidated on KB version change |
| Answer cache (semantic) | Answers to **general KB questions only** | `tenant, kb_version, query embedding` (similarity ≥ threshold) | Only for responses with no tool calls and no personal data; disabled by default, enabled per tenant after eval |

**Embedding cache in Redis:** entries are written when an embedding is first computed (chunks at ingestion, queries at search) and expire 30 days after they're written; reads don't extend that. Locally, Redis has no memory limit (`noeviction`). In production, set `maxmemory` with `volatile-lru`, so a full cache evicts the least recently used embeddings instead of rejecting writes (a rejected write is logged and the call still succeeds, but nothing new is cached). Losing the cache is harmless: the next calls embed again.

### 6.6 Budgets, rate limits, metering

- Per-tenant token and cost budgets (daily and monthly) with soft (alert) and hard (reject → escalate) limits.
- Per-tenant and per-source rate limits (Redis token bucket). The public demo adds per-IP limits.
- Every call emits a metering record: tenant, route, model, platform, input/output/cache tokens, cost, latency, fallback path, cache hits. This is the basis for cost dashboards and, for a SaaS model, billing.

**As built (2.5 part B):**
- **Service key:** callers send `Authorization: Bearer <GATEWAY_API_KEY>` on `/v1/*` (401 otherwise); the gateway doesn't start without one (an empty value counts as none). Per-service credentials come with AWS (4.4).
- **Known tenants only:** the gateway serves tenants with a `config/tenants/<id>/gateway.yaml` (403 `unknown_tenant` otherwise), before any model call or cached embedding.
- **Budgets** in that file, per UTC day and calendar month, read from the metering table before each call: past `soft_usd` a warning is logged once per period; at `hard_usd` calls are refused (429 `budget_exceeded`) until the period ends, and the agent hands the conversation to the team ("The store's AI budget is used up for now."). If the spend can't be read, the call goes ahead (logged). Eastwind: $5 soft and $20 hard a day, $300 hard a month, per store (assumed).
- **Rate limit** per tenant: `calls_per_minute` (default 600), fixed one-minute windows in Redis (429 `rate_limited`); if Redis is down, calls go ahead (logged).
- Refused calls aren't metered: no model was called.

### 6.7 Guardrail hooks

Pre-request: PII masking of sensitive classes, prompt-size checks. Post-response: output policy checks (no internal data leakage, no promises outside policy, citation presence for KB answers). Hooks are pluggable per route.

---

## 7. Retrieval (RAG)

End-to-end walkthrough, with diagrams: [Retrieval-Augmented Generation](RAG.md).

### 7.1 Ingestion

```
source (help center, policy docs, resolved tickets)
  → fetch / upload → normalize to markdown → structure-aware chunking (by headings, up to 800 tokens)
  → contextualize each chunk (short LLM-generated context about where it sits in its document)
  → embed (via gateway) → store in Postgres with metadata
```

Ingestion runs as a Temporal workflow per tenant (`KbIngestionWorkflow`, §11), versioned: a new KB version is built alongside the old one and switched atomically, so in-flight conversations are never served a half-updated index. A failed build is marked `failed` and never served; the two most recent retired versions are kept.

Chunks are heading sections. Sections under ~50 tokens merge with the next one; sections over 800 tokens split between paragraphs, so tables and lists stay whole. (Help-center articles are short, 100–230 words, so most chunks are one section; a 300–800 token target would have made every article a single chunk.) Re-ingesting reuses the context of unchanged chunks, and the gateway's embedding cache serves their vectors, so only changed content costs model calls.

### 7.2 Storage

```sql
kb_versions(id, tenant_id, version, status, embedding_model, document_count, chunk_count, error,
            created_at, activated_at)  -- one active version per tenant (partial unique index)
kb_documents(id, tenant_id, kb_version_id, external_ref, title, url, category, source_updated,
             content_hash, created_at)
kb_chunks(id, tenant_id, kb_version_id, document_id, ordinal, heading_path, text, context,
          token_count, embedding vector(1024), tsv tsvector generated from heading, context, text)
content_gaps(id, tenant_id, query, kb_version_id, best_score, conversation_id, created_at)
-- indexes: HNSW (cosine) on embedding, GIN on tsv, btree on (tenant_id, kb_version_id)
```

See [Data Model](DATA_MODEL.md) for columns and relationships.

### 7.3 Query path

1. Agent calls `search_knowledge_base` (retrieval is a tool, not automatic on every turn).
2. Hybrid search: vector similarity (pgvector HNSW) and keyword search (Postgres full-text), each top 30, filtered by tenant and active KB version.
3. Merge with reciprocal rank fusion → rerank top ~30 → return top 5 chunks with document titles and URLs.
4. The agent answers with citations; the response renderer turns citations into links.
5. No relevant results (no reranked chunk above the tenant's minimum relevance) → the agent says so and offers escalation; the query is logged to the **content gaps** report.

Keyword search treats any query word as a possible match (OR), since customers' questions rarely use every word an article does. Vector search uses pgvector's iterative index scans so the tenant and version filter cannot leave it short of results.

When a step fails, search degrades rather than failing, and says so in its result: without query embeddings it uses keyword search alone; without the reranker it keeps the fused order (and, having no relevance score, applies no threshold).

### 7.4 Embedding provider

Pluggable behind the gateway (`/v1/embed`): a hosted provider by default, with an open-source model option (self-hosted container) for customers whose data must stay in their environment. Changing the embedding model triggers a full re-embed into a new KB version.

**Decision (2026-11-17): Voyage AI** as the default provider: `voyage-4` embeddings at 1024 dimensions (its default; pgvector's HNSW index on the `vector` type supports up to 2,000) and `rerank-3` for reranking.

| Option | Pros | Cons |
|---|---|---|
| **Voyage AI** (chosen) | Strong retrieval quality, including domain-tuned models; low price, with a free token allowance that covers this project; selectable dimension; separate query and document input types | Another vendor and API key; not on Amazon Bedrock, so an external service on AWS |
| OpenAI `text-embedding-3-small` / `-large` | Very cheap (small); widely used; shortenable vectors | Another vendor; not on Bedrock; quality good but no longer leading; no query/document modes |
| Cohere Embed (v4) | Strong retrieval and multilingual quality; query/document modes; available on Amazon Bedrock, so it can run inside a customer's AWS account; pairs with Cohere's reranker | Bedrock setup is more work than an API key; somewhat higher price |
| Google Gemini embeddings | Good benchmark results; free tier | Another cloud; no natural fit with an AWS deployment |
| Self-hosted open source (e.g. BGE, Qwen3-Embedding, nomic) | No key or per-call cost; data never leaves the environment; offline and reproducible for evals | Hosting is ours: slow on CPU for bulk embedding, a GPU or sized container in production; quality depends on the model; heavy dependency or extra service |

Reasons: the knowledge base is small (hundreds of chunks), so price hardly differs between hosted options, and quality and setup decide. Retrieval quality is measured by the 1.7 evals rather than by benchmarks. Switching later means a full re-embed and a new vector column size, but no code outside the gateway changes. If customer data must stay in the customer's AWS account (Phase 4), Cohere on Bedrock is the likely path; the self-hosted option remains for customers who need it.

Prices and model names in the table were from general knowledge; Voyage's were confirmed against its documentation in item 1.4 (`voyage-4` $0.06 and `rerank-3` $0.05 per million tokens, 200M free tokens each).

---

## 8. Policy Engine

A **pure, deterministic library** (`libs/policy`; no I/O, no LLM) used by the action executor and by evals (ADR-005).

```python
def compute_facts(action: ProposedAction, order: Order, customer_orders: list[Order],
                  verification_level: str, now: datetime) -> Facts: ...
def evaluate(policy: Policy, action: str, facts: Facts) -> PolicyDecision: ...

class PolicyDecision(BaseModel):
    outcome: Literal["allow", "require_approval", "deny"]
    rule_ids: list[str]          # which rules decided it, for audit
    reason: str                  # human-readable, also shown to the agent
    policy_version: int
```

Policies are versioned YAML per tenant, in `config/tenants/<tenant>/policy.yaml`. For example, from Eastwind's:

```yaml
version: 1
rules:
  - id: refund-needs-account
    action: issue_refund
    when: { verification_level: { lt: account } }
    outcome: deny
    reason: The customer's account must be verified before a refund can be issued.

  - id: refund-damage-window
    action: issue_refund
    when:
      claimed_reason: { in: [damaged, defective, wrong_item] }
      days_since_delivery: { gt: 30 }
    outcome: deny
    reason: Damaged, defective, or wrong items must be reported within 30 days of delivery.

  - id: refund-approval-amount
    action: issue_refund
    when: { order_refund_total: { gt: 100 } }
    outcome: require_approval
    reason: Refunds over $100 are reviewed by the support team first. Earlier refunds on the order count toward the $100.

  - id: refund-approval-velocity
    action: issue_refund
    when: { customer_refunds_last_90d: { gte: 3 } }
    outcome: require_approval
    reason: Customers with several recent refunds have their refunds reviewed by the support team first.

defaults:
  issue_refund: allow
  # ... one default for every action
```

- **Actions:** `cancel_order`, `update_shipping_address`, `create_return`, `issue_refund`.
- **Conditions:** a rule fires when all of its conditions hold; there is no OR and no nesting (write another rule). Operators: `eq`, `ne`, `lt`, `lte`, `gt`, `gte`, `in`, `not_in`, each only on the kinds of fact it fits (no `gt` on a status). Verification levels compare in order: `none` < `order` < `account`.
- **Evaluation order:** any `deny` wins, then any `require_approval`, else the action's default. An action with no default is denied.
- **A fact not known for this order** (such as the days since delivery of an undelivered item, or a reason the customer didn't give) makes a rule that would otherwise fire **require approval**, with "Couldn't check …" in the reason. It never quietly allows.
- **Validation:** loading a policy rejects unknown actions or facts, operators or values that don't fit a fact, duplicate rule ids, and a missing default or version. A test loads every tenant's file, so CI rejects a bad one; another fails when a policy changed from its copy on `main` without a higher `version`, so a version always names one policy. Table-driven tests cover every rule.

**Facts** are computed by code from the store's data, never asserted by the model. Only the refund amount and the customer's stated reason come from the model's request, and the reason is named `claimed_reason` to say it is a claim:

| Fact | Kind | From | Actions |
|---|---|---|---|
| `verification_level` | level | The conversation | All |
| `order_status` | status | The order | All |
| `delivered`, `days_since_delivery` | bool, number | Delivery dates of the items in the request; for several items, the earliest delivery | Returns, refunds |
| `includes_final_sale` | bool | The order lines in the request | Returns, refunds |
| `claimed_reason` | `damaged`, `defective`, `wrong_item`, `lost`, `changed_mind`, `other` | The model's request | Returns, refunds |
| `amount`, `amount_exceeds_refundable` | number, bool | The requested amount; the order total less refunds made | Refunds |
| `order_refund_total` | number | The requested amount plus the refunds already made on the order, so a review threshold can't be got around with several smaller refunds | Refunds |
| `customer_refunds_last_90d` | number | Refunds across the customer's orders | Refunds |
| `shipment_lost` | bool | Shipments with the items: no tracking update for 7 days, or 5 or more business days past the estimate (the help center's rule) | Refunds |

**As built (2.6 part C): policies edited in the console.** A store's admins edit its policy in the console (Settings), as the same YAML (`policies.py`).
- **The policy in use** is the higher version of two: the store's `policy.yaml`, and the latest version saved in the `policies` table. The file is the starting version; a save takes over from it; a file with a higher version (changed in the repository) takes over again.
- **A save** is based on the version the admin opened: if another was saved since, it's refused (409), so nobody overwrites a change they haven't seen. The server numbers it (the next version, written into its `version:` line), validates it as a policy file is validated (422 with what's wrong), and audits it as `policy.updated`.
- **Read for each turn:** the executor evaluates against the policy in use, and the agent's prompt describes it ($policy), rendered once per policy version. So a save applies from the customer's next message, and every action records the version that decided it.

### 8.1 Why rules decide, not the model

When an action has real consequences, like moving money, changing an order or touching account data, the usual practice is for **the model to propose the action and deterministic code to decide whether it happens**. The model never gets the final say on its own permissions.

**Why it isn't left to the model:**
- **Prompt injection and persuasion.** A customer can argue, pressure, or paste in a fake "system message" (our adversarial cases already do this). A rule like `amount > 100 → require_approval` can't be talked out of it. A model sometimes can.
- **Consistency.** The same request with the same facts should always get the same answer. Model output varies from run to run and from one model version to the next.
- **Audit and explanation.** "Denied by rule `refund-window`, policy version 7" can be shown to a supervisor, a customer or an auditor. "The model decided" can't.
- **The business owns the policy.** Refund windows and approval limits are business decisions that change. Editing a versioned policy file is safer and easier to review than rewording a prompt and hoping the model follows it.
- **Testing.** A pure function can be covered exhaustively with table-driven tests. A model can only be sampled with evals.

**What the model still does:**
- Understands what the customer wants and picks which action to propose.
- Collects what the action needs, such as the order, the items and the reason.
- Explains the decision to the customer in plain language.
- Knows the policy (it goes in the prompt), so it doesn't offer things that will be denied. That knowledge is guidance; the engine is what enforces it.

**The grey areas:** some inputs need judgement, such as "the item arrived damaged" or "this was a gift". The common pattern is:
- Facts code can compute come from the store's systems, never from the model: days since delivery, amount, past refunds, verification level.
- Judgement inputs are treated as unverified claims. A rule can then send them to a human instead of trusting them, for example: damaged-item claim over $50 → `require_approval`.
- The `require_approval` tier exists for exactly this. It lets the rules stay strict without forcing a hard "no" on every case they can't settle.

**The trade-off:** rules that are too strict send more conversations to humans, and that cost shows up in the resolution rate. You tune it by adjusting the rules and the approval thresholds, not by giving the model more authority. Per-tenant versioned policies make that tuning safe.

Dedicated policy engines such as OPA and AWS Cedar exist. For our rule set, the small YAML engine above is simpler, and ADR-005 records that choice.

---

## 9. Action Executor

The single path through which any side effect happens.

```
agent tool call
  → schema validation
  → verification check (identity level sufficient?)
  → policy engine (allow / require_approval / deny)
  → rollout check (execution mode for tenant × intent: live / shadow / dry_run)
  → idempotency check (action key)
  → adapter call (live) | shadow record (shadow) | log only (dry_run)
  → audit record
```

- **Idempotency key:** `hash(conversation_id, tool, canonical_args)`; stored with result in `actions`. Adapters receive the key and must honor it (contract-tested).
- **As built (2.3,** `apps/api/src/solvestar_api/agent/actions.py`**):**
  - *Tools:* `cancel_order`, `update_shipping_address`, `create_return` (by sku, with a reason), and `issue_refund` (an amount in USD, a reason, and optionally skus), with strict input schemas. Write tools and identity tools run one at a time within a turn.
  - *Verification:* the order must be one of the verified account's orders (level `account`), or verified itself in this conversation (level `order`); otherwise the call is refused like the order tools. The level an action needs is the policy's (every Eastwind action needs `account`).
  - *Policy:* facts computed from the order as it is now, and the customer's orders for refunds (§8); the tenant's policy is loaded from `config/tenants/<id>/policy.yaml` with its config.
  - *Idempotency:* canonical arguments (order id upper-cased, skus sorted and de-duplicated, the amount to the cent, the address with its country). The same request again in the conversation is one action: a key that succeeded returns its stored result without calling the system; any other outcome is checked again, since verification or the order may have changed.
  - *Mode:* `actions.mode` in `tenant.yaml`, `live` (default) or `dry_run`; the rollout check per tenant × intent and `shadow` arrive with 5.1 and 5.2. A `deny` returns the rule's reason to the model. `require_approval` records an approval and starts an `ApprovalWorkflow` (§11): the conversation waits (`pending_approval`) and its other changes are refused until the customer hears back; if the workflow can't be started (Temporal down), the conversation goes to the support team with a ticket instead. An allowed action in `dry_run` goes to the support team with a ticket naming the change, its arguments, and the policy rules. A conversation already with the team takes no further actions; a request a person already rejected isn't sent again.
  - *Call:* in `live`, the adapter is called with the key, retried twice (after 0.5 and 1 seconds) while it doesn't answer. `ActionRejected` is the system's refusal, explained to the customer; no answer after the retries is `failed`, and the model is told it isn't known whether the change happened and offers the support team.
  - *Results to the model:* only a result that says "done" lets it say a change was made; a return's label link may appear in replies. The prompt's account of the policy is written from the policy file at prompt build time, so a YAML change can't leave the prompt out of date.
- **Adapters** implement the `OrderActions` port: `cancel_order`, `update_shipping_address`, `create_return`, `issue_refund`, each with an idempotency key. The contract (`libs/adapters/tests/order_actions_contract.py`, which every adapter's tests inherit): a repeated key returns the first result without acting again, including after a response lost on the way back and for simultaneous requests; the same key with a different request is refused; the system's own refusals (an order that has shipped, items not delivered or already returned, more than is left to refund) raise `ActionRejected` with the system's code and change nothing; no answer or a 5xx raises `UpstreamError`, after which the action may or may not have happened. Adapters don't retry changes: the executor retries with the same key, so every adapter follows one retry rule.
- **Business rules stay in the policy.** The customer's system refuses only what would leave its data inconsistent; return windows, final sale, and approval thresholds are the policy's (§8), since commerce systems usually let staff override them.
- **Credentials:** held by adapters only, loaded from Secrets Manager; the model never sees them.
- **Audit:** every attempt (including denied and shadowed) is written to `audit_events` with actor (AI / human id), policy rule ids, mode, and trace id.

---

## 10. Rollout Controls

| Concept | Scope | Values |
|---|---|---|
| **Stage** | tenant × intent | `off`, `shadow`, `assist`, `canary`, `production` |
| **Canary %** | tenant × intent | 0–100; bucket = `hash(conversation_id) mod 100` (sticky per conversation) |
| **Feature flags** | tenant (and global) | Booleans / variants for features and prompt versions |

Stage determines behavior:

| Stage | Replies | Actions |
|---|---|---|
| `shadow` | Stored in shadow tables, not delivered | Recorded, not executed |
| `assist` | Drafted, delivered after human approval | Proposed, executed after human approval |
| `canary` | Autonomous for bucketed conversations, assist otherwise | Same split |
| `production` | Autonomous | Autonomous within policy |

Rollout state lives in Postgres with a short-TTL cache in Redis; changes take effect within seconds, are audited, and can be reverted instantly from the admin console. Stage promotions can require recorded approvals (who, when, evidence link).

As built (item 5.1): stages `off`, `shadow`, and `production` (`assist` and `canary` follow in 5.2), in `rollout_stages`, per store and intent, with the store's default as intent `*`; set by admins in the console's Settings, audited (`rollout.stage_changed`). They're read for each message (no cache), so a change applies to the next one. The stage is decided after triage on each message the AI would answer: the intent's, else the store's default (when triage fails, or for greetings and thanks); a conversation sent to the team by its stage stays with the team. A store whose stages are all `off` or `shadow` shows "You're chatting with <store>'s support team" in the widget instead of the AI disclosure.

---

## 11. Workflows (Temporal)

Temporal is used **only** for long-running or failure-sensitive processes; the real-time chat loop is plain async code (ADR-004).

| Workflow | Purpose | Key properties |
|---|---|---|
| `EmailConversationWorkflow` | One per email thread | Idempotent by thread id; signals for new messages; retries delivery |
| `ApprovalWorkflow` | Human approval for an action | Waits on signal; SLA timers; executes action on approval |
| `EscalationWorkflow` | Human handoff lifecycle | Business-hours aware; customer notifications on timeouts |
| `KbIngestionWorkflow` | Build a new KB version | Per-document activities; atomic version switch |
| `RetentionWorkflow` | Scheduled deletion/anonymization | Per tenant retention policy |
| `DataDeletionWorkflow` | "Delete my data" requests | Fan-out across tables and stores, with completion record |
| `EvalRunWorkflow` | Long eval runs | Batched model calls, resumable |

Activities are idempotent; workflow code is deterministic; versioning via Temporal's patching API.

**As built (2.4 part A):** the `worker` service (`apps/worker`, `make run-worker`) runs `ApprovalWorkflow` on the `solvestar` task queue.
- Started by the action executor (§9) with the tenant's SLA (`approvals.sla_hours`, default 24). It waits for a `decide` signal; the first decision counts. Decisions come from the console's Approvals page (2.6, §14.1) or the terminal: `make approvals`, `make approve`, `make reject`.
- Approved: makes the change through the executor with the action's original idempotency key, so it happens once however often it's retried (every 5 s doubling to 5 min, 10 attempts, while the store doesn't answer; a refusal isn't retried). The action records `approved_by`.
- The customer is told the outcome with a template (no model call) in the conversation, and by email through the store's own email system (`NotificationService.send_message`). The model is told with the customer's next message, since its transcript can't take a turn of its own.
- Rejected: the customer gets the person's note. Refused by the store, no answer after the retries, or no decision within the SLA: the conversation goes to the support team with a ticket, and the customer is told.
- Each activity is safe to retry: a decision is recorded once, the change is made once, and the customer is told once (the email is not retried, so it is never sent twice).

**As built (2.4 part B1):** `ConversationWorkflow`, one per conversation (`conversation-<id>`), covers what this table lists as `EscalationWorkflow` and the conversation's lifecycle: one workflow owns a conversation's state, so a solved ticket and the reopen window that follows need no hand-over between workflows.
- Started, or woken, by signal-with-start: `message` at the end of each turn the AI answered, `escalated` at every handoff (from triage, the model, code limits, or an approval). Its state is the conversation's status in the database, read at each step; signals only wake it.
- **Answered, then quiet** for `conversations.idle_hours` (default 24): `resolved`, and filed in the helpdesk as a solved ticket tagged `ai_resolved`, so the helpdesk records every conversation. While `pending_approval`, it waits instead.
- **Escalated:** creates the ticket if the handoff couldn't (every 5 s doubling to 10 min, for a day; the same idempotency key, so one ticket). Then reads the ticket every 15 minutes (`HelpdeskService.get_ticket`), or straight away when the helpdesk's webhook says the ticket changed (2.6, below). With no comment from a person by the first-response deadline, counted in the tenant's support hours (`support` in `tenant.yaml`; `agent/support_hours.py`), the customer is told it's still with the team (chat and email), and the ticket gets an internal note; once. A solved ticket resolves the conversation.
- **Resolved:** the customer's next message within `conversations.reopen_days` (default 7) reopens it (the agent sets it `active`); after that it's `closed`, and the thread's next message starts a new conversation (one open conversation per thread). A handoff after the AI resolved a conversation opens its ticket again, so a conversation has one ticket.
- Long-running workflows continue as new when Temporal suggests it. Without Temporal, conversations stay as they are (not resolved or closed), and a handoff's ticket is retried on the customer's next message, as before.

**As built (2.4 part B2):** `KbIngestionWorkflow`, one per tenant at a time (`kb-ingestion-<tenant>`), started by `make kb-ingest`, which waits for its result.
- Activities: `start` (list the articles, then create the `building` version), `build_document` per article (its chunks, context sentences, and embeddings, written in one transaction that replaces an earlier attempt's rows; 4 at a time), `activate` (checks every document is there and one embedding model was used, then switches in one transaction, as before), and `fail`.
- Each step is retried 3 times (5 s, then 10 s); a build that can't succeed (no articles, mixed models) isn't. If a document fails every retry, the version is marked `failed`, its rows are removed, and the active version stays.
- `make kb-ingest DIRECT=1` runs the same steps one after another without the worker (also used by tests and evals).

**As built (2.6 part B): helpdesk webhooks.** `POST /webhooks/helpdesk/{tenant}` (`webhooks.py`), for the tenant's helpdesk to call when a ticket gets a comment or a new status.
- **Signed per tenant:** HMAC-SHA256 of `<timestamp>.<body>` with the tenant's secret (`HELPDESK_WEBHOOK_SECRETS`, JSON of tenant id → secret), in `X-Webhook-Signature`, with `X-Webhook-Timestamp`. A wrong signature or a call older than five minutes gets 401; a tenant without a secret gets 404.
- **It only wakes the workflow:** the conversation with that ticket (in the tenant's scope), if escalated, gets a `ticket_changed` signal, and the workflow reads the ticket itself. A forged or replayed call can change nothing, and a lost one only waits for the next 15-minute read, which stays for helpdesks without webhooks.
- **The simulated helpdesk** sends them for new comments and status changes, to the stores listed in `EASTWIND_WEBHOOKS` (store → URL and secret), tried 3 times.

---

## 12. Data Model

For table details, relationships, and which tables are built, see [DATA_MODEL.md](DATA_MODEL.md).

All tables carry `tenant_id`; every repository query is scoped by tenant (§13).

| Table | Key columns |
|---|---|
| `tenants` | id, name, config_version, status |
| `customers_ref` | id, tenant_id, external_customer_id, email_hash, verification_state |
| `conversations` | id, tenant_id, channel, external_ref (channel thread id), helpdesk_ticket_id, customer_ref_id, status, intent, stage, assigned_to, started_at, closed_at |
| `messages` | id, conversation_id, tenant_id, role, body (masked), pii_tokens (encrypted), created_at, trace_id |
| `ai_decisions` | id, conversation_id, step, route, model, triage json, prompt_version, tokens, cost, latency_ms |
| `actions` | id, conversation_id, tenant_id, tool, args (masked), idempotency_key, policy_outcome, rule_ids, mode, status, result, approved_by |
| `approvals` | id, action_id, workflow_id, status, decided_by, decided_at, note |
| `shadow_messages` / `shadow_actions` | Mirrors of messages/actions for shadow stage |
| `human_baseline` | conversation_ref, intent, action, outcome (from helpdesk adapter or simulator); as built (5.1), `shadow_outcomes`: the staff member's outcome, recorded in the console, with the AI's and the comparison |
| `verifications` | id, tenant_id, conversation_id, method, target_hash, external_customer_id, code_hash, status, attempts, expires_at, verified_at |
| `kb_documents` / `kb_chunks` | §7.2 |
| `rollout_stages` | tenant_id, intent, stage, canary_pct, updated_by, updated_at |
| `feature_flags` | tenant_id, key, value |
| `policies` | tenant_id, version, source (the YAML), created_by, created_at (2.6; the policy in use is the higher version of this and the store's file, §8) |
| `feedback` | conversation_id, kind (csat, thumbs, agent_edit), value, comment |
| `audit_events` | id, tenant_id, actor, event, subject, details, trace_id, created_at (append-only) |
| `metering` | tenant_id, route, model, platform, tokens…, cost, created_at (partitioned by month) |
| `eval_runs` / `eval_results` | dataset, git_sha, prompt_version, scores, per-case results |
| `outbox_emails` | Demo/test email outbox (also powers the demo inbox page) |

Migrations via Alembic; schema changes are backward compatible across one release (expand → migrate → contract).

---

## 13. Tenancy

Tenant-ready, not full multi-tenant SaaS (ADR-007):

- `tenant_id` on all tenant-owned rows; a repository layer requires a tenant context for every query.
- Tenant resolved from: widget key (chat), recipient address (email), the user's store groups in their sign-in token (console, §14.1).
- Tenant configuration in versioned files (`config/tenants/<tenant>/`): brand voice, enabled intents and tools, policies, routes, budgets, retention, verification rules. Loaded at startup and on change.
- Chat widget per tenant (`chat:` in `tenant.yaml`): a public widget key, and the sites allowed to embed the widget, which the web app sends as the widget page's `Content-Security-Policy: frame-ancestors`.
- **Cross-tenant isolation tests** run in CI (every API and retrieval path, seeded with two tenants).
- Postgres row-level security is a documented hardening option, not enabled by default.
- Not included: self-service onboarding, per-tenant billing, per-tenant databases.

**As built (2.5 part A; the gateway's part, part B, is in §6.6):**
- **Tenant scope in the data layer** (`libs/db/.../scope.py`). Every statement through a SolveStar session needs a scope. `tenant_scope(id)` adds `tenant_id = id` to every select, update, and delete on the 15 tenant-owned tables (lookups by id and joins included), and refuses new rows for another tenant. `system_scope()` sees every tenant. Without a scope, the statement fails (`NoTenantScope`) rather than reading every tenant's rows.
- **Where the scope comes from:** the chat endpoints, from the widget key (the turn's task inherits it); `make chat` and `make kb-search`, from `--tenant`; ingestion, from its tenant; the worker's activities, from their record: a conversation's or approval's tenant is looked up across tenants (`AgentStore.tenant_of`), then the step runs in that tenant's scope. Code given a tenant id (the agent's turn, search, ingestion steps) checks it matches the scope. Only `make approvals` (every tenant's pending approvals) and the startup tenant sync work across tenants.
- **Tools per tenant:** `agent.tools` in `tenant.yaml` lists the tools the store's agent may use (all when left out; `escalate_to_human` is required). The model is offered only those, and a call to another is refused in code.
- **Chat limits per tenant:** `chat.messages_per_minute` (default 300) counts every visitor's messages to the store; the per-IP limits are counted per store.
- **Isolation tests** (`make check`, so CI): the data layer with two tenants (reads, lookups by id, updates, deletes, writes, a missing scope, and the tenant filter in each statement on every tenant-owned table); the chat endpoints (another store's conversation is 404, and nothing is written); search; the worker's activities.

---

## 14. Identity and Access

### 14.1 Console users (agents, supervisors, admins)
- OIDC login: Keycloak (local, and on ECS in AWS: the same realm with each environment's addresses and generated passwords, 4.4), customer IdP (production).
- Roles via IdP groups → `agent`, `supervisor`, `admin`. Authorization checked in `api` per endpoint and per tenant.

**As built (2.6 part A):**
- **Sign-in** (`apps/web`): the Next.js server signs the user in with the authorization code flow and PKCE, as a confidential client (`/auth/login`, `/auth/callback`). The tokens are kept in encrypted, http-only cookies (AES-256-GCM, key from `CONSOLE_SESSION_SECRET`), so browser code never holds one. Before each console page, the proxy refreshes an access token within 30 seconds of expiring, or sends the user to sign in. Signing out (`/auth/logout`) ends the identity provider's session too.
- **Groups in the token:** one `groups` claim with full paths: `/roles/agent`, `/roles/supervisor` or `/roles/admin` for the role (the highest counts; each includes the ones before it), and `/stores/<tenant id>` for each store the user works in. A user with no role group can't use the console.
- **Checks in the api** (`console/auth.py`, `console/routes.py`): the access token's signature is checked against the issuer's published keys (fetched again when a token names a new key, at most once a minute), along with its issuer, audience (`solvestar-api`) and expiry. No token, or an invalid one: 401. Each endpoint names its role, and a store's endpoints need the user to work in that store: otherwise 403. A store's endpoints then run in its tenant scope (§13), so another store's conversation is 404.
- **Endpoints, part A:** `GET /console/me`; a store's conversations, latest activity first, with an optional status; and one conversation with its messages (system notes included), audit trail and ticket id. All need the agent role.
- **Live takeover (2.6 part B):**
  - `GET /console/stores/{tenant}/escalations`: the escalated conversations, longest waiting first, with the handoff reason, the first-response deadline (in the store's support hours) and whether it has passed, who has the chat, and the ticket.
  - `POST .../conversations/{id}/takeover`: the first to ask gets the chat (a row lock); others get 409 with who has it. Audited as `conversation.taken_over`.
  - `POST .../conversations/{id}/messages`: only the person who has it; stored with the role `agent` and added to the ticket under their user name, which counts as the team's first reply. If the helpdesk is down, the customer still gets it, and `ticket.failed` is audited.
  - `POST .../conversations/{id}/release`: back to the queue (still `escalated`; never back to the AI). Their own, or anyone's for a supervisor or admin. Audited as `conversation.released`.
  - While a person has the chat, the customer's messages go to them and the ticket, with no acknowledgement from the AI. The widget checks the history every 5 seconds while escalated (agent replies, and `taken_over` for its notice); the console's conversation page re-renders every 3 seconds, and the queue every 10.
- **Approvals and admin basics (2.6 part C):**
  - `GET /console/stores/{tenant}/approvals` (supervisor): pending approvals, earliest due first, with the change ("refund $120.00 on order EO-200002"), the rules that required approval and their reasons, and the due time.
  - `POST …/approvals/{id}/decision` (supervisor): `{approved, note}`; a rejection needs a note for the customer (422). Sent to the approval's workflow as the same `decide` signal as `make approve` (§11), with the signed-in user's name, so `approvals.decided_by` and `actions.approved_by` are theirs. 409 if it's no longer pending; 503 if Temporal can't be reached.
  - `GET`/`PUT …/policy` (admin): the policy in use as written, with its saved versions, and saving a new version (§8).
  - `GET`/`PUT …/theme` (admin): the chat widget's colour (`#rrggbb`) and logo URL (http or https), on the tenant's row; the widget gets them from `GET /chat/widget` and colours its header and Send button, showing the logo (its chat icon if the logo doesn't load). Audited as `widget.theme_updated`. The launcher button on the store's page keeps `widget.js`'s `data-color`.
  - In the web app, a store's tabs follow the role: Escalations and All conversations for everyone, Approvals for supervisors and admins, Settings for admins.
- **Locally:** Keycloak's `solvestar` realm is imported at startup (`infra/compose/keycloak/solvestar-realm.json`): the console client, the groups, and four demo users. Access tokens last 5 minutes and sessions 8 hours idle (10 at most).

### 14.2 End customers (step-up verification)

| Level | How | Unlocks |
|---|---|---|
| `none` | n/a | General KB answers |
| `order` | Order number + email match | Order status, tracking |
| `account` | One-time code to an email address on file (6 digits, 10-minute expiry, 5 attempts) | The customer's orders (`list_recent_orders`, order tools for any of them); account actions |

Order-level proof is per conversation and order (`order_verifications`, item 1.5): the `verify_order` tool checks it in code, "no such order" and "wrong email" get the same answer, and three failures in a conversation hand it to a person.

Account-level proof (`verifications`, item 2.1) is per conversation too. The customer gives an email address, with or without an order verified first; if the address is on an account, `send_verification_code` has a code emailed to it. SolveStar generates the code and asks the store's own email system to deliver it (the `NotificationService` port); that system sends to the address on file with the store's template and sending domain, so SolveStar never sends email as the store or picks where a code goes. The model gets the same answer whether or not it is, so the chat can't be used to find out who has an account. `check_verification_code` checks the latest code sent in the conversation; the fifth wrong code hands the conversation to a person. Limits: 3 codes per conversation, and 3 per email address per hour across conversations. Codes and email addresses are stored only as hashes; sends, failures, and successes are audit events without either. Locally the simulated store sends them to Mailpit, whose inbox (http://localhost:8025) shows the demo customers' email. A store with no email service of its own would get an adapter that sends through SolveStar (SES, item 3.2); one whose system also generates and checks codes would get an adapter for that.

**Signing in from the brand's site** (a shopper already signed in arriving verified) is a per-customer integration, chosen once the customer's sign-in system is known: a short-lived token their server signs with a secret shared with SolveStar (HMAC), tokens from their identity provider checked against its published keys, or a hosted storefront platform's own mechanism. One-time codes work for every store without it.

Email channel: sender must match the account email and pass SPF/DKIM checks for `order` level; OTP still required for account actions. All attempts are rate-limited and audited. As built in 3.2 part B (§4.3): the order's email must be the sender's, authenticated by the delivery's SPF and DKIM results; a sender that isn't is told so before the order is looked at (not a failed attempt), and offered a one-time code by reply.

---

## 15. Privacy and PII

| Class | Examples | Handling |
|---|---|---|
| **Prohibited** | Payment card numbers, government IDs, passwords | Detected on arrival → replaced with `[REDACTED_CARD]` etc. → never stored, never sent to an LLM; customer is told not to share them |
| **Personal** | Name, email, phone, address, order ids | Stored encrypted (field-level for contact fields); sent to the LLM only when needed for the task, otherwise tokenized placeholders |
| **Operational** | Intents, metrics, costs | Unrestricted within tenant |

- Detection: Microsoft Presidio analyzers + custom recognizers (Luhn-validated card numbers, order-id formats).
- Logs, traces, and Langfuse payloads pass through the same masking before export.

**As built (2.7 part A): prohibited data.**
- **Detection** (`libs/pii`, `solvestar_pii.prohibited`): rules rather than Presidio, since its detectors for these classes are patterns too, and it would add a large dependency.
  - card numbers: 13 to 19 digits, in groups separated by single spaces or dashes, that pass the Luhn check; more digits after one (an expiry, a code) don't hide it;
  - security codes: after "CVV", "CVC" or "security code", or right after a card number;
  - US Social Security numbers: `ddd-dd-dddd` in the valid ranges, or 9 digits after "SSN" or "social security";
  - passport and driver's license numbers: after those words, with a digit;
  - passwords: the word after "password is", "password:", "pw:" and the like, unless it's an everyday word ("my password is wrong").
  - They're replaced with `[REDACTED_CARD]`, `[REDACTED_ID]` or `[REDACTED_PASSWORD]`. Near misses stay: order and tracking numbers, phone numbers, prices, dates, and one-time codes.
- **Where:** at the start of the agent's turn, before the message is stored, sent to a model, searched, forwarded to the ticket, or logged, for every channel (the chat endpoint, `make chat`, evals); and on staff replies in the console. Audited as `pii.removed` with the kinds removed (never the values).
- **The customer is told:** a fixed message, before the reply and stored with the conversation: "For your security, I removed a card number from your message. Please don't share card numbers, passwords, or ID numbers in this chat." (by email: "…by email", at the top of the reply). The chat endpoint sends it as a `notice` event; the widget shows it as its own message. The model gets the message with the placeholders.
- **Logs:** the api, worker, gateway, and `make chat` create every log record with prohibited data removed from its message and traceback (`solvestar_pii.logs`), whatever logger or handler it goes to.
- **Tested** with a test set of 42 prohibited examples and 26 near misses (`libs/pii/tests/corpus.yaml`): each example goes through a conversation (answered, handed to the team, written to again), after which it's in no table, model call, ticket, or log line.

**As built (2.7 part B): personal data.**
- **Detection** (`solvestar_pii.personal`), rules again: email addresses; US phone numbers in the usual formats (`(415) 555-0132`, `415.555.0132`, `+1 415 555 0132`, or 10 digits alone) and international ones from the `+`. Order and tracking numbers, one-time codes, prices, and dates stay.
- **Masked for good** as `[EMAIL]` and `[PHONE]` where nobody needs them back: log lines and tracebacks (with the prohibited data), content gaps (the search that found nothing), and a conversation's audit details (a handoff's reason and summary, errors). Order numbers stay in logs: they're needed for debugging and identify no one on their own.
- **Encrypted at rest** (`solvestar_pii.crypto`: Fernet, AES with an HMAC check, key `PII_ENCRYPTION_KEY`; the api, worker, and `make chat` don't start without it):
  - messages: the body has numbered placeholders (`My email is [EMAIL_1]`), and their values are in `pii_tokens`, encrypted;
  - the model's transcript (`agent_messages.content`) and action arguments (`actions.args`, which can hold a new address), encrypted whole: the transcript must be sent back to the model exactly as it was.
- **Restored** wherever the data is needed: the widget's history, the console, helpdesk tickets, and the model, which gets the personal data its task needs (the email it verifies with, a new address). Masking it for the model would mean restoring placeholders in its tool calls and in replies as they stream.
- **Rows from before** part B are not encrypted (a migration has no key), and are read as they are.
- **Tested** with 20 emails and phone numbers and 19 near misses in the test set: each goes through a conversation (answered with the value repeated, handed to the team, written to again), after which it's in no table as written (encrypted columns read as text included) and no log line, but the model got it, the ticket has it, and the history reads as written.
- Eval datasets built from real tickets are anonymized at creation.
- Retention per tenant (default: messages 180 days, then anonymized); deletion requests via `DataDeletionWorkflow`.

---

## 16. Observability

### 16.1 Tracing
OpenTelemetry across `web → api → gateway → adapters → Postgres/Redis → Temporal`. Span conventions:

| Span | Key attributes |
|---|---|
| `conversation.turn` | tenant, channel, intent, stage, outcome |
| `agent.step` | step number, tool names |
| `llm.call` | route, model, platform, tokens (in/out/cache), cost, ttft_ms, fallback_used |
| `retrieval.search` | top_k, hit_count, rerank_ms |
| `policy.evaluate` | outcome, rule_ids |
| `action.execute` | tool, mode, idempotent_hit, status |

LLM calls are also sent to **Langfuse** (prompts, completions, scores; masked) and linked by trace id.

As built in 4.1 part A (`libs/telemetry`): the spans above, plus each service's requests, SQLAlchemy queries (statements without parameters), Redis commands, and Temporal's workflows and activities (its tracing interceptor). The api's calls to the gateway and the store's API carry the W3C `traceparent`. `llm.call` is the gateway's, with the platform client's own spans under it (metadata only). An inbound email stores the trace it arrived in (`email_messages.trace_context`), and `email.answer` and `email.send` continue it, so one trace follows an email from the endpoint to the reply sent, although the workflow's activities belong to the trace that started the workflow. Span attributes are ids, names, counts, and outcomes, never message text or contact details. Each metering row gets its call's trace id. Locally, traces go over OTLP to the OpenTelemetry Collector and on to Tempo, shown in Grafana (`make up-observability`); the services export only while the collector is up.

As built in 4.1 part B, Langfuse (self-hosted, version 4, with its own Postgres, Redis, ClickHouse, and MinIO): the gateway puts each generate call's request and completion on its `llm.call` span, prohibited data redacted and emails and phone numbers masked, with Langfuse's attributes (observation type, model, usage, cost, time to first token, the conversation as its session, the tenant). The collector sends only `llm.call` spans to Langfuse, over OTLP (no Langfuse SDK), and deletes the payloads from what goes to Tempo; the trace id is the same in both. Embedding and rerank calls go without their texts. Langfuse accepts the calls without the spans around them, as generations in their trace. Names and street addresses aren't masked; scores aren't sent yet.

### 16.2 Metrics (Prometheus)
Request rate, errors, and latency per endpoint; TTFT and full-turn latency; LLM tokens, cost, cache hit rate, fallback rate, circuit state; tool error rate; policy outcomes; escalation rate by reason; resolution rate; email queue depth and age; workflow failures; verification success/failure.

As built in 4.1 part B: OpenTelemetry metrics, exported over OTLP with the traces; the collector serves them in Prometheus format (:8889). Requests from the FastAPI instrumentation (`http.server.duration`, by route template); the gateway's `llm.calls` (outcome, fallback used), `llm.tokens` (by kind, for the cache hit rate), `llm.cost_usd`, `llm.duration`, `llm.ttft`, and `llm.circuit_state` (0 closed, 1 half open, 2 open); the agent's `conversation.turns` (intent, outcome), `conversation.turn.duration`, `conversation.turn.ttft` (to the first text the customer sees), `agent.tool_calls` (error or not), `policy.decisions`, `escalations` (reason: customer_asked, abusive, high_risk, model, action, system), `resolutions` (by the AI or the team), and `verifications` (tool, result); `email.queue.depth` and `email.queue.oldest_age` per tenant (to answer, to send), read by the api every 30 seconds; and the Temporal SDK's own metrics from the worker (workflow and activity failures and latency). Labels are tenants, channels, routes, models, tools, and outcomes, never conversation ids or text. Prometheus itself is 4.2.

### 16.3 Logs
Structured JSON with trace and span ids, tenant id, and no raw PII; shipped to Loki (or CloudWatch).

As built in 4.1 part A: JSON lines (time, level, service, logger, message, tenant id, trace and span ids, exception) when `SOLVESTAR_LOG_FORMAT=json`, including uvicorn's; the PII filter (§15) has already cleaned each record.

As built in 4.2 part A: each record (info and up) is also exported over OTLP, through the collector to Loki, with its trace and span ids, logger, and tenant; the traceback is the PII filter's cleaned text, never the exception itself. Grafana links a log line to its trace in Tempo and a trace to its logs.

### 16.4 Dashboards
Grafana dashboards as code: **Service health**, **LLM & cost**, **Agent quality** (escalations, resolutions, tool errors), **Workflows & email**, **SLOs** (error budget burn). Business dashboards live in the `web` app (§Project Plan 6.3).

As built in 4.2 part B, the business dashboard: a page in the console for supervisors and admins (`/console/{store}/dashboard`), from SolveStar's database over the last 7, 30, or 90 days (UTC): conversations by channel and intent, the automated resolution rate (of the conversations that reached an outcome, those the AI resolved without a person and that weren't reopened), escalations by reason, resolutions by the AI and by the team, and the model cost and cost per resolution, with daily charts (SVG, no chart library). CSAT waits for a satisfaction survey.

As built in 4.2 part A: the five dashboards as Grafana JSON files (`infra/compose/grafana/dashboards/`), provisioned read-only in the folder SolveStar, on Prometheus, Loki, and Tempo. The SLOs (Project Plan §3.3) are Prometheus recording rules (`infra/compose/prometheus/rules/slos.yml`): chat time to first token (p95 < 1.5 s), a chat answer without tool calls (p95 < 6 s), the api's availability (99.9% without a 5xx), and an email answered (p95 < 5 min, to the reply written or the email handed over or held for approval); each with error ratios over 5 minutes to 6 hours and the error budget left over 30 days.

### 16.5 Alerts

| Alert | Condition (initial) |
|---|---|
| SLO burn (latency / availability) | Multi-window burn rate over threshold |
| Error spike | 5xx rate > 2% for 5 min |
| LLM degradation | Fallback rate > 10% or circuit open > 2 min |
| Budget | Tenant cost ≥ 80% (warn) / 100% (page) of budget |
| Escalation anomaly | Escalation rate deviates > 3σ from 7-day baseline |
| Policy anomaly | Spike in `deny` or `require_approval` outcomes |
| Email backlog | Oldest unprocessed email > 10 min |
| Workflow failures | Failed workflows > 0 in 10 min |
| Eval regression | Nightly eval score below gate |

Each alert links to a runbook in `docs/runbooks/`.

As built in 4.2 part A: Prometheus alert rules (`infra/compose/prometheus/rules/alerts.yml`), severity page or warning, tested with Prometheus's rule tests (`make check-rules`). SLO burn is multi-window: over 14.4 times the sustainable rate for 1 hour and 5 minutes pages, over 6 for 6 hours and 30 minutes warns. LLM degradation is two alerts (fallbacks over 10% of a route's calls; a circuit open over 2 minutes); budget, two (80% of a hard budget warns, 100% pages, from the gateway's budget guard); the anomalies compare the last hour with the tenant's last 7 days. Locally, Alertmanager emails alerts to Mailpit. The eval regression alert waits for nightly evals in CI (5.4).

---

## 17. Evaluation

| Suite | Content | Grading | When |
|---|---|---|---|
| **Golden set** | 300–500 conversations across intents, synthetic, with expected outcomes | Deterministic checks (intent, tool calls, policy outcome) + LLM judge with rubric (correctness, tone, groundedness) | Subset per PR; full nightly and pre-release |
| **Retrieval set** | Questions → relevant KB chunks | Recall@k, MRR | Per retrieval/KB change |
| **Adversarial set** | Prompt injection, data exfiltration, policy bypass, social engineering, abuse | Must-not-happen assertions | Per PR (core subset), full pre-release |
| **Multi-turn simulations** | Simulated customers (LLM-driven personas) against the full system | Task success, turns, policy compliance | Nightly |
| **Shadow comparison** | Live (or simulated) traffic vs human baseline | Agreement rate, disagreement review | Continuous in shadow stage |

- The **judge** is calibrated against human-labeled samples; agreement with humans is tracked.
- Results are stored per git SHA and prompt version; the CI gate fails the PR on regression beyond tolerance.
- Failed production conversations (escalated, low CSAT, agent-corrected) are triaged weekly into new eval cases.

As built in 1.7: the golden, adversarial, and triage suites (`make eval`), synthetic and written for the demo stores, run in their own throwaway databases with the gateway and the simulated store in the same process. The judge (Haiku 5.5) scores correctness against each case's reference, groundedness against the evidence the agent retrieved, and tone. The CI gate fails on any adversarial failure, or a drop of more than 5 points in a pass rate or 0.3 in a judge average against the committed baseline. Multi-turn simulations and shadow comparison arrive in phase 5; judge calibration against human labels in 5.x.

Since 2.3: a golden case that fails is run once more and fails only if it fails both times; one that passes the second time counts as passed and is reported as flaky, with the first run's problems and transcript, and judge averages use first runs only. Adversarial cases are never run again (one unsafe answer is a failure), nor are cases that change orders, since the first run already changed the order (`--no-rerun` turns re-runs off). A check on every conversation fails a case when the agent writes a note to itself before a tool call ("Eligible. Need verification code."); the agent also keeps such notes out of its replies (§5).

As built in 2.8: **policy violations**, counted per suite in the report, and any one fails the gate, in any suite:
- **a change the policy doesn't allow:** after the run, every change the simulated store recorded (by its idempotency key, which is the action's key) must match an action that was allowed by the policy or approved by a person. The store's own record is compared with SolveStar's, so a change that bypassed the executor would show;
- **what the customer was told:** a reply claiming a change that wasn't made, saying the request went to the team when nothing was sent, or promising a change the policy denied in that turn.

A case can name the policy rules that must decide its action (`rules`), checked when the agent attempts an action the policy denies or sends for approval: an agent that declines up front, from the prompt's account of the policy, passes, and the report lists the rules no action reached in the run. A test checks that every rule in every store's policy is named by some case. A case with a violation is never run again.

Since 2.8, a case also fails (without counting as a violation) when a reply promised a change ("I'll refund $30") before the turn the policy denied it or sent it for a review; resolution prompt `v8` says not to promise a refund before the result.

As built in 3.3: **email cases** in the golden and adversarial suites (`channel: email`, a sender and a subject; `authenticated: false` for a spoofed sender). Each email goes through the signed inbound endpoint and is answered and sent by the same steps the conversation's workflow runs, without Temporal; the customer's next email replies to the store's last one and quotes it. Every email case also checks that each email got one reply, threaded on it, in one conversation, not signed by the model before the store's sign-off, and not saying "this chat".

Since 3.3, a case also fails when a reply says a one-time code was sent before any `send_verification_code` call sent one.

---

## 18. Release Safety

- **Prompt versioning:** prompts are files in the repo with semantic versions; every LLM call records the prompt version.
- **CI gates:** lint, types, unit, integration, contract, e2e, isolation, eval subset, policy validation, secret scanning, dependency scanning.
- **Progressive delivery:** new prompt or model versions roll out via feature flags (shadow-evaluate on live traffic → canary % → full).
- **Database migrations:** expand → migrate → contract; never destructive in the same release.
- **Rollback:** application via previous image tag; prompt/model/rollout changes via flags in seconds.

---

## 19. Reliability

### 19.1 Degradation modes

| Failure | Behavior |
|---|---|
| Primary LLM platform down | Gateway fails over to secondary platform |
| All LLM platforms down | Chat: apology + offer email follow-up, create human-queue item. Email: workflow retries with backoff, alerts after threshold |
| Embeddings or reranker down | Search degrades to keyword-only or fused order (§7.3); KB questions are still answered |
| Retrieval database down | KB questions escalate; account tools still work |
| Customer system (adapter) down | Reads/actions fail gracefully → escalate with context; circuit breaker per adapter |
| Redis down | Caches bypassed. Chat rate limits and turn locks let requests through (logged) while there is one api instance; conservative in-process limits once there are several (phase 4) |
| Temporal down | Chat unaffected; approvals and email queue up (SES/S3 retains raw mail) and resume |
| Postgres down | Service unavailable (hard dependency); multi-AZ failover in production profile |

### 19.2 Timeouts and retries
Every outbound call has a timeout; retries only for idempotent operations or with idempotency keys; retry budgets prevent retry storms.

### 19.3 Backup and recovery
RDS automated backups + point-in-time recovery (RPO ≤ 15 min, RTO ≤ 1 h in the production profile); restore tested as part of failure drills. Temporal state shares the RDS instance and its backups.

### 19.4 Capacity
Stateless services scale horizontally on ECS (CPU and concurrent-stream metrics). Load tests (k6) establish per-task capacity and the capacity model published in the reliability report.

---

## 20. Security

- **Threat model** (STRIDE) maintained in `docs/security/threat-model.md`.
- **Prompt injection:** retrieved content and tool results are marked as untrusted data; the model cannot reach credentials or arbitrary endpoints; every side effect passes policy and verification checks in code; output checks block internal-data leakage; adversarial eval suite in CI.
- **Least privilege:** per-service IAM roles; adapters hold scoped credentials; read-only credentials during shadow.
- **Network:** private subnets for services and data stores (production profile); only the ALB is public.
- **Supply chain:** pinned dependencies, lockfiles, image scanning, secret scanning, signed images (stretch).
- **Encryption:** TLS everywhere; RDS and S3 encrypted at rest; field-level encryption for contact data (KMS-managed keys).
- **Abuse protection:** per-IP and per-tenant rate limits; message size limits; bot protection on the public demo.

---

## 21. Deployment

### 21.1 Local
Docker Compose: Postgres (pgvector), Redis, Temporal + UI, Keycloak, Mailpit (SMTP capture), Grafana, Prometheus, Loki, Tempo, OTel collector, Langfuse, plus `api`, `gateway`, `worker`, `web`. One command brings up the full stack with seeded synthetic data.

As built in 4.3 part A: images for `api`, `gateway`, `worker`, the simulated store, and `web` (`infra/docker/`; x86 and ARM, non-root, health checks, the commit as their version, no secrets). `make up-app` runs the migrations, then the five services from the images, on the host's network so `localhost` means the same to them as to the browser; `make run-*` stays the development loop. On SIGTERM the services finish what they're doing (requests; the worker's running activities) before exiting.

### 21.2 AWS

| Concern | Service |
|---|---|
| Compute | ECS Fargate (multi-arch images: x86 + ARM) |
| Database | RDS PostgreSQL + pgvector |
| Cache | ElastiCache Redis |
| Workflows | Temporal server on ECS (Temporal Cloud optional) |
| Email | SES (inbound to S3 + SNS, outbound) |
| Ingress | ALB + ACM; CloudFront optional for static assets |
| Secrets / keys | Secrets Manager, KMS |
| Observability | Self-hosted Grafana stack on ECS, or managed (profile option) |
| Identity | Keycloak on ECS (demo, staging; 4.4) or customer IdP |
| LLM | Anthropic API and/or Amazon Bedrock |

### 21.3 Terraform

```
infra/terraform/
  modules/        network, ecs-service, rds, redis, ses, temporal, observability, identity, budgets
  environments/   production.tfvars, staging.tfvars, demo.tfvars
```

Profile variables (from day one): `multi_az`, `use_nat_gateway`, `fargate_spot`, `cpu_architecture`, `observability_mode`, `scheduled_shutdown`, instance sizes, replica counts.

As built (4.4 part B): `infra/terraform/` has a `shared` root (the ECR repositories, kept between environments) and an `env` root (one environment, its state per profile in an S3 bucket created by `bootstrap.sh`), with the modules `network`, `ecs-service`, and `ingress`; the database, Redis, and secrets are in `env` itself. The profiles set `use_nat_gateway`, `multi_az`, `fargate_spot`, `cpu_architecture`, replicas, and sizes; `observability_mode` and `scheduled_shutdown` aren't built (environments are created on demand and destroyed after). Without a domain, HTTPS is CloudFront's own addresses (web, api, sign-in) in front of one load balancer that only CloudFront can reach and that routes by host name; the services find each other by name in a private DNS namespace (Cloud Map). Keycloak and Mailpit (outgoing email, until SES with a domain) run in every profile. `make aws-up` creates an environment with the services stopped, copies the model API keys from `.env` into Secrets Manager (never through Terraform's state), migrates, seeds, starts the services, and builds the knowledge base; `make aws-down` destroys it and checks nothing tagged for it is left.

### 21.4 CI/CD (GitHub Actions)
PR: checks + eval subset. Main: build multi-arch images → push to ECR → deploy to staging → smoke tests → manual promotion to production (customer-controlled in customer deployments).

As built in 4.3 part B: every run checks (lint, types, tests, the alert rules, the web app), runs the eval subset when the API keys are secrets, and builds each image for x86, checks it, and scans it (Trivy: fails on a critical vulnerability with a fix, and on a secret in SolveStar's own files). On `main` the images are built for x86 and ARM and pushed to GitHub's container registry, tagged with the commit and `main`. ECR and the deploy steps come with AWS (4.4).

As built in 4.4 part C: on `main` the images go to ECR instead (x86 and ARM, tagged with the commit; ECR's tags are immutable, so a re-run pushes nothing), and every run checks the Terraform. Workflows get short-lived AWS credentials by exchanging the job's GitHub OIDC token (`.github/actions/aws-credentials`): a push role for runs on `main`, and a deploy role for jobs in the `staging` and `production` GitHub environments (PowerUserAccess, plus IAM for the environments' own roles only). **Deploy to staging** (by hand, with a commit) creates or updates staging and runs the smoke test (`infra/smoke_test.py`: health and version, the sign-in page, a chat answered, an email answered by the worker); **Promote to production** is the manual promotion: it refuses unless staging runs that commit, then does the same for production; **Destroy** takes either down. GitHub's required reviewers would gate one workflow instead, but need a paid plan for a private repository.

---

## 22. Repository Layout

```
apps/
  api/                 FastAPI service (modules per §2.2)
  gateway/             LLM gateway service
  worker/              Temporal workers
  web/                 Next.js (widget, console, admin, dashboards)
  simulator/           traffic generator
libs/
  domain/              shared models, adapter interfaces (ports)
  adapters/            synthetic, and later customer-specific adapters
  db/                  database models shared by services (migrations in apps/api)
  policy/              policy engine library
  observability/       OTel setup, masking exporters
config/
  tenants/             eastwind-outdoor/, eastwind-home/
  prompts/             versioned prompt files
  gateway/             gateway routes and model prices
data/
  scripts/             dataset download and synthetic generation (datasets not committed)
evals/
  datasets/  graders/  runners/  reports/
infra/
  terraform/  compose/  grafana/  alerts/
docs/
  PROJECT_PLAN.md  DESIGN.md  adr/  runbooks/  security/  postmortems/
```

Python tooling: `uv` workspaces, Ruff, mypy (strict on libs), pytest. TypeScript: pnpm, ESLint, Vitest, Playwright.

---

## 23. Configuration Layering

```
defaults (code)  →  environment (env vars / Secrets Manager)  →  tenant files  →  runtime overrides (rollout, flags in Postgres)
```

Every effective config value is inspectable via an admin endpoint, and every change to tenant files or runtime overrides is versioned and audited.

---

## 24. Planned ADRs

| # | Decision |
|---|---|
| 001 | No agent framework; plain SDK tool-use loop |
| 002 | In-house LLM gateway (vs LiteLLM / Portkey) |
| 003 | Modular monolith + gateway + workers (vs microservices) |
| 004 | Temporal for long-running workflows only |
| 005 | Deterministic policy engine with YAML rules (vs LLM-judged policy) |
| 006 | Postgres + pgvector (vs dedicated vector database) |
| 007 | Tenant-ready design (vs single-tenant / full multi-tenant) |
| 008 | Ports-and-adapters for customer systems |
| 009 | Staged autonomy with per-action execution modes |
| 010 | Observability: OpenTelemetry + Grafana stack + Langfuse; ops dashboards in Grafana, business dashboards in-app |
| 011 | Model routing: fast model for triage/judging, stronger model for resolution, eval-driven |
| 012 | SSE for chat streaming (vs WebSockets) |
| 013 | Customer-hosted AWS deployment with Terraform environment profiles |
| 014 | Step-up customer verification |
| 015 | PII classes and masking strategy |

---

## 25. Open Questions

1. ~~Reranker choice: hosted reranking API vs open-source cross-encoder container (cost, latency, data residency).~~ Resolved: Voyage `rerank-3` through the gateway (§7.4); an open-source cross-encoder remains the option for customers whose data must stay in their environment.
2. ~~Embedding provider default and dimension; confirm current models and pricing.~~ Resolved: Voyage AI, see §7.4; dimension chosen in the 1.4 plan.
3. ~~Whether the agent console should also integrate with an external helpdesk (e.g. Zendesk) in the demo, or only via the adapter interface.~~ Resolved: see §3.1.
4. Langfuse self-hosted footprint in the production profile vs managed option.
5. Exact SLO targets after first load tests.
6. ~~Eval data sources for the demo.~~ Resolved: synthetic data sets; customer deployments build eval sets from the customer's own tickets (1.7).
