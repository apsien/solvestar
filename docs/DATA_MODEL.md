# SolveStar: Data Model

| | |
|---|---|
| **Status** | Living document, updated when the schema changes |
| **Last updated** | 2026-11-18 |
| **Related** | [System Design §12](DESIGN.md#12-data-model), [Architecture](ARCHITECTURE.md), [Flows](FLOWS.md), [ADR-006](adr/006-postgres-pgvector.md), [ADR-007](adr/007-tenant-ready-design.md), [ADR-008](adr/008-ports-and-adapters.md) |

This document describes the databases SolveStar uses, every table built so far, how tables relate, and which tables arrive in later phases. Built tables are described from the code (`libs/db/src/solvestar_db/models.py`, `apps/eastwind-mock/src/eastwind_mock/schema.py`); planned tables follow DESIGN.md §12 and may change when their item is planned.

---

## 1. Two databases, two owners

| | `solvestar` | `eastwind_commerce` |
|---|---|---|
| **What it is** | SolveStar's own database, created when SolveStar is deployed | The customer's existing commerce system (orders, customers, products) |
| **In this repo** | Real schema, managed by Alembic migrations | Simulated by `apps/eastwind-mock` for development and demos |
| **Who owns the data** | The customer (runs in the customer's AWS account) | The customer |
| **Who owns the schema** | SolveStar (the vendor) | The customer |
| **How SolveStar reaches it** | Directly (SQLAlchemy) | **Only** through the commerce API, via the Eastwind adapter. Never by SQL |
| **Holds** | Conversations, messages, AI decisions, audit trail, and (later) knowledge base, actions, approvals, rollout state | Business records: orders, shipments, refunds, customers, products |

```mermaid
flowchart LR
    subgraph SolveStar
        API[api service]
        AD[Eastwind adapter]
        SDB[(solvestar<br/>Postgres)]
    end
    subgraph Eastwind["Eastwind (customer systems)"]
        EAPI[Commerce API<br/>simulated: eastwind-mock]
        EDB[(eastwind_commerce<br/>Postgres)]
    end
    API -->|SQL| SDB
    API --> AD -->|HTTPS, read-only today| EAPI --> EDB
```

SolveStar keeps **references** to customer records (`customers_ref.external_customer_id`, order ids in messages), never copies of them. Order details are fetched live through the adapter on each request, so they are always current and the customer's system stays the system of record.

Locally, both databases live in the same Postgres container for convenience. At a real customer they are separate systems.

---

## 2. `solvestar` database: built tables

Created by migrations `0001_initial_schema` (item 1.2), `0002_metering` (item 1.3), `0003_knowledge_base` (item 1.4), `0004_agent_messages` and `0005_order_verifications` (item 1.5), `0006_verifications` (item 2.1), `0007_actions` (item 2.3), `0008_approvals` and `0009_conversation_lifecycle` (item 2.4), `0010_console_settings` (item 2.6), `0011_encrypted_personal_data` (item 2.7), `0012_email_messages` (item 3.1), `0013_email_replies` and `0014_email_authentication` (item 3.2), `0015_email_trace_context` (item 4.1), `0016_shadow_mode` (item 5.1). The models live in `libs/db`, shared by the `api` and `gateway` services; migrations live in `apps/api`.

### 2.1 Entity relationship diagram

```mermaid
erDiagram
    tenants ||--o{ customers_ref : "has"
    tenants ||--o{ conversations : "has"
    tenants ||--o{ messages : "scopes"
    tenants ||--o{ ai_decisions : "scopes"
    tenants ||--o{ agent_messages : "scopes"
    tenants ||--o{ audit_events : "has"
    tenants ||--o{ metering : "billed to"
    customers_ref |o--o{ conversations : "identified in"
    conversations ||--o{ messages : "contains"
    conversations ||--o{ email_messages : "email thread"
    conversations ||--o{ ai_decisions : "records"
    conversations ||--o{ agent_messages : "model transcript"
    conversations ||--o{ order_verifications : "proves orders"
    conversations ||--o{ verifications : "one-time codes"
    conversations ||--o{ actions : "requests"
    actions ||--o| approvals : "may need"
    ai_decisions |o--o| metering : "call_id"
    tenants ||--o{ policies : "versions saved in the console"
    tenants ||--o{ rollout_stages : "stages set in the console"
    conversations |o--o| conversations : "shadow twin (shadow_of)"
    conversations ||--o{ shadow_messages : "AI's would-be replies"
    messages ||--o| shadow_messages : "answered in shadow"
    shadow_messages ||--o{ shadow_actions : "would-be actions"
    conversations ||--o| shadow_outcomes : "finished in shadow"

    tenants {
        string id PK "eastwind-outdoor"
        string name
        int config_version
        string status "active"
        timestamptz created_at
    }
    customers_ref {
        uuid id PK
        string tenant_id FK
        string external_customer_id "UK with tenant_id"
        string email_hash "indexed"
        string verification_state "none"
        timestamptz created_at
    }
    conversations {
        uuid id PK
        string tenant_id FK
        string channel "chat, email"
        string external_ref "UK with tenant_id, channel"
        uuid customer_ref_id FK "nullable"
        string status
        string intent "nullable"
        string stage "rollout stage"
        string assigned_to "nullable"
        string helpdesk_ticket_id "nullable"
        timestamptz started_at
        timestamptz closed_at "nullable"
    }
    email_messages {
        uuid id PK
        uuid conversation_id FK
        string tenant_id FK
        string direction "inbound, outbound"
        string message_id "UK with tenant_id"
        string thread_id
        string in_reply_to "nullable"
        jsonb references
        string subject
        bytea sender "encrypted"
        bytea recipient "encrypted, outbound"
        bytea body "encrypted"
        bool authenticated "nullable, inbound"
        jsonb removed
        jsonb attachments "file names"
        jsonb trace_context "nullable, inbound"
        timestamptz received_at
        timestamptz answered_at "nullable, inbound"
        string status "nullable, outbound"
        timestamptz sent_at "nullable"
    }
    messages {
        uuid id PK
        uuid conversation_id FK
        string tenant_id FK
        string role
        string body "emails, phones as placeholders"
        bytea pii_tokens "encrypted, nullable"
        timestamptz created_at
        string trace_id
    }
    order_verifications {
        uuid id PK
        uuid conversation_id FK "UK with order_id"
        string tenant_id FK
        string order_id
        timestamptz verified_at
    }
    verifications {
        uuid id PK
        uuid conversation_id FK
        string tenant_id FK
        string method "email_code"
        string target_hash
        string external_customer_id "nullable"
        string code_hash
        string status
        int attempts
        timestamptz expires_at
        timestamptz verified_at
        timestamptz created_at
    }
    actions {
        uuid id PK
        uuid conversation_id FK
        string tenant_id FK
        string tool
        string order_id
        bytea args "encrypted JSON"
        string idempotency_key UK
        string status
        string mode "live, dry_run"
        string policy_outcome "nullable"
        jsonb rule_ids
        int policy_version "nullable"
        jsonb result "nullable"
        string error_code "nullable"
        int attempts
        string approved_by "nullable"
        timestamptz created_at
        timestamptz updated_at
    }
    approvals {
        uuid id PK
        uuid action_id FK "UK"
        uuid conversation_id FK
        string tenant_id FK
        string workflow_id
        string status
        string decided_by "nullable"
        timestamptz decided_at "nullable"
        string note "nullable"
        timestamptz due_at
        string outcome_message "nullable"
        timestamptz model_told_at "nullable"
        timestamptz created_at
    }
    agent_messages {
        uuid id PK
        uuid conversation_id FK "UK with seq"
        string tenant_id FK
        int seq
        string role "user, assistant"
        bytea content "encrypted JSON: content blocks, as sent"
        timestamptz created_at
    }
    ai_decisions {
        uuid id PK
        uuid conversation_id FK
        string tenant_id FK
        string step
        string route
        string model
        uuid call_id "metering.id, no FK"
        jsonb triage "nullable"
        string prompt_version
        int input_tokens
        int output_tokens
        numeric cost_usd
        int latency_ms
        timestamptz created_at
        string trace_id
    }
    metering {
        uuid id PK "call_id"
        string tenant_id FK
        uuid conversation_id "no FK, indexed"
        string route
        string platform
        string model
        string outcome
        int attempts
        jsonb fallback_path
        int input_tokens
        int output_tokens
        int cache_creation_input_tokens
        int cache_read_input_tokens
        numeric cost_usd
        int latency_ms
        int ttft_ms "nullable"
        string provider_request_id
        string trace_id
        timestamptz created_at
    }
    audit_events {
        bigint id PK "identity"
        string tenant_id FK
        string actor
        string event
        string subject "nullable"
        jsonb details
        string trace_id
        timestamptz created_at
    }
```

**Cardinality:**
- A tenant has many customer references, conversations, audit events, and metering records. Every tenant-owned row carries `tenant_id`.
- A conversation belongs to one tenant and has many messages, AI decisions, and transcript entries (`agent_messages`).
- An AI decision matches at most one metering record, through `call_id`.
- A conversation is linked to **zero or one** customer reference: zero while the customer is anonymous, set once they are identified (for example by order number and email).
- A customer reference can appear in many conversations over time.

`messages`, `agent_messages`, and `ai_decisions` carry `tenant_id` as well as `conversation_id`, even though the tenant could be found through the conversation. This keeps every query tenant-scoped without a join (DESIGN.md §13) and makes per-tenant retention and deletion simple.

### 2.2 Tables

#### `tenants`
One row per brand SolveStar serves. Synced from `config/tenants/<id>/tenant.yaml` by `python -m solvestar_api.tenants.sync` (idempotent upsert). The YAML file is the source of truth; the row exists so other tables can reference the tenant with a foreign key.

| Column | Type | Notes |
|---|---|---|
| `id` | text, PK | Matches the config directory name, e.g. `eastwind-outdoor` |
| `name` | text | Display name, e.g. `Eastwind Outdoor` |
| `config_version` | integer | Version of the tenant config file, recorded so decisions can be traced to the config in force |
| `status` | text, default `active` | |
| `created_at` | timestamptz, default now | |
| `widget_color` | text, nullable | The chat widget's colour, `#rrggbb`, set by the store's admins in the console (2.6); not touched by the sync |
| `widget_logo_url` | text, nullable | The logo shown in the widget's header (2.6) |

Example: `('eastwind-outdoor', 'Eastwind Outdoor', 1, 'active', …)`

#### `customers_ref`
A **pointer** to a customer in the tenant's own systems. No profile data (name, address, phone) is copied; those are fetched through the adapter when needed.

| Column | Type | Notes |
|---|---|---|
| `id` | uuid, PK | |
| `tenant_id` | text, FK → `tenants.id`, indexed | |
| `external_customer_id` | text | The customer's id in the tenant's system, e.g. `EO-C100189`. Unique per tenant |
| `email_hash` | text, nullable, indexed | Hash of the normalized email, to find a returning customer without storing the address |
| `verification_state` | text, default `none` | Highest verification level reached: `none`, `order`, `account` (DESIGN.md §14.2). A record only: tools check `order_verifications` and `verifications`, so proof never carries over to another conversation |
| `created_at` | timestamptz | |

Constraint: `uq_customers_ref_tenant_id_external_customer_id` (`tenant_id`, `external_customer_id`).

#### `conversations`
One row per support conversation on any channel. SolveStar's working record; the helpdesk ticket is the business record (DESIGN.md §3.1).

| Column | Type | Notes |
|---|---|---|
| `id` | uuid, PK | |
| `tenant_id` | text, FK, indexed | |
| `channel` | text | `chat` or `email` (later `sms`, `whatsapp`, `voice`) |
| `external_ref` | text, nullable | Channel thread id: chat session id or email thread id |
| `customer_ref_id` | uuid, FK → `customers_ref.id`, nullable, indexed | Set once the customer is identified |
| `status` | text | Lifecycle state ([FLOWS.md §2](FLOWS.md#2-conversation-lifecycle)): `active` and `escalated` from item 1.5; `pending_approval`, `resolved`, `closed` from item 2.4 |
| `intent` | text, nullable | Latest specific triage intent, e.g. `order_status`; `other` (greetings, thanks) does not replace an earlier one |
| `stage` | text | Rollout stage applied to this conversation (item 5.1): `production` until its intent's stage sends it to the team, then `off` or `shadow`, which it keeps (a conversation with the team stays with it); `shadow` on a twin |
| `shadow_of` | uuid, FK → `conversations.id`, nullable, indexed | Set on a shadowed conversation's hidden **twin** (item 5.1), to the real conversation: the conversation in which the AI works it, holding the AI's own state (its verifications, codes, transcript, decisions, and costs) apart from the real one. Twins are never listed in the console or counted on the dashboard, and their verification attempts and codes don't count across conversations |
| `assigned_to` | text, nullable | The user name of the person who took over the escalated conversation's chat in the console; empty while it waits in the team's queue (2.6) |
| `helpdesk_ticket_id` | text, nullable | The conversation's ticket in the tenant's helpdesk: created at escalation (item 1.5), or when the AI resolved it (item 2.4); one per conversation |
| `started_at` | timestamptz | |
| `resolved_at` | timestamptz, nullable | When it was last resolved; the reopen window counts from here (item 2.4) |
| `closed_at` | timestamptz, nullable | Set when the reopen window passes (item 2.4) |

Constraints and indexes:
- `uq_conversations_open_thread` (unique on tenant, channel, and `external_ref` where `closed_at` is null; item 2.4, replacing `uq_conversations_tenant_id_channel_external_ref`): a chat session or email thread has one open conversation, so redelivered email or a reconnecting widget cannot create duplicates; after it's closed, the thread's next message starts a new one.
- `ix_conversations_tenant_id_status`: the console's "open conversations for this tenant" queries.

#### `messages`
Every message in a conversation, from any party.

| Column | Type | Notes |
|---|---|---|
| `id` | uuid, PK | |
| `conversation_id` | uuid, FK, indexed | |
| `tenant_id` | text, FK, indexed | |
| `role` | text | Who wrote it: `customer`, `assistant` (AI), `agent` (a person on the support team who took over the chat in the console, from item 2.6), `system` (notices such as a handoff) ([FLOWS.md §2](FLOWS.md#2-conversation-lifecycle)) |
| `body` | text | Message text. Prohibited data (card numbers, ID numbers, passwords) is removed before it's stored (item 2.7 part A), e.g. `Please charge [REDACTED_CARD]`. Emails and phone numbers are numbered placeholders (part B), e.g. `My email is [EMAIL_1]` |
| `pii_tokens` | bytea, nullable | The placeholders' values, `{"[EMAIL_1]": "…"}`, encrypted with `PII_ENCRYPTION_KEY`; null when there are none. Messages are always read with the values put back (the widget, the console, tickets, the model) |
| `created_at` | timestamptz | |
| `trace_id` | text, nullable | Links to the distributed trace for the turn (Phase 4) |

#### `email_messages`
An email in a conversation's thread (item 3.1, DESIGN.md §4.3): the customer's (inbound) and the store's replies (outbound, item 3.2), with what deduplication, threading, answering, and sending need. The email's text is also the conversation's message in `messages`; the raw email isn't kept (in AWS it stays in S3).

| Column | Type | Notes |
|---|---|---|
| `id` | uuid, PK | |
| `tenant_id` | text, FK, indexed | |
| `conversation_id` | uuid, FK, indexed | |
| `direction` | text | `inbound` or `outbound` (a reply the store sends, item 3.2) |
| `message_id` | text | Its `Message-ID`, or one made from a hash of the email when it has none. Unique per tenant (`uq_email_messages_tenant_id_message_id`), so a repeated delivery is stored once, even at the same moment |
| `thread_id` | text | The `Message-ID` of the thread's first email; the conversation's `external_ref` |
| `in_reply_to` | text, nullable | |
| `references` | jsonb | The `References` header's ids, oldest first |
| `subject` | text | |
| `sender` | bytea | `{"address": …, "name": …}`, encrypted with `PII_ENCRYPTION_KEY`; for a reply, the store's support address |
| `recipient` | bytea, nullable | A reply's recipient (the customer), encrypted |
| `body` | bytea, nullable | The text, encrypted: inbound, what the customer wrote (quoted in the reply); outbound, what's sent. Empty for emails stored before item 3.2 |
| `authenticated` | boolean, nullable | Inbound: the sender passed SPF and DKIM, as the delivery reported (item 3.2 part B); order verification by email needs it. Null for emails stored before |
| `removed` | jsonb | Inbound: the kinds of prohibited data removed from it, for the reply's notice |
| `attachments` | jsonb | File names; the attachments themselves aren't stored |
| `trace_context` | jsonb, nullable | Inbound: the trace it arrived in (W3C `traceparent`), which answering and sending its reply continue (item 4.1) |
| `received_at` | timestamptz | When it arrived, or a reply was written |
| `answered_at` | timestamptz, nullable | Inbound: when its reply was written (or when it was answered without one, as when a person has the conversation). Emails stored before item 3.2 were marked answered by the migration |
| `status` | text, nullable | Outbound: `pending` until sent, then `sent`; `failed` when sending gave up after a day |
| `sent_at` | timestamptz, nullable | |

#### `order_verifications`
Proof, within one conversation, that the customer placed an order: the order number and the order's email matched (item 1.5, DESIGN.md §14.2). The order tools check it in code before returning anything.

| Column | Type | Notes |
|---|---|---|
| `id` | uuid, PK | |
| `conversation_id` | uuid, FK | |
| `tenant_id` | text, FK, indexed | |
| `order_id` | text | The order's id in the tenant's system, e.g. `EO-101734` |
| `verified_at` | timestamptz | |

Constraint: `uq_order_verifications_conversation_id_order_id`. Failed attempts are not stored here; they are `verification.failed` audit events (order number only), and the third in a conversation hands it to the support team. Account-level verification is in `verifications`.

#### `verifications`
One-time codes for account-level verification, one row per code requested in a conversation (item 2.1, DESIGN.md §14.2). Only the latest code in a conversation counts; a verified one opens the customer's orders for that conversation, never another.

| Column | Type | Notes |
|---|---|---|
| `id` | uuid, PK | Also salts the code's hash |
| `conversation_id` | uuid, FK, indexed | |
| `tenant_id` | text, FK, indexed | |
| `method` | text | `email_code` |
| `target_hash` | text | SHA-256 of the normalized email address the customer gave; counts codes per address for the hourly limit |
| `external_customer_id` | text, nullable | The account the address belongs to. Empty when it is on no account: no code is sent, but the row exists so the conversation behaves the same either way |
| `code_hash` | text | SHA-256 of the row id and the code; the code itself is never stored |
| `status` | text | `pending`, `verified`, `expired`, `locked` (the fifth wrong code) |
| `attempts` | int, default 0 | Codes checked against this row |
| `expires_at` | timestamptz | 10 minutes after sending |
| `verified_at` | timestamptz, nullable | |
| `created_at` | timestamptz | |

Index: `ix_verifications_tenant_id_target_hash_created_at`, for the per-address limit. Sends, wrong codes, and successes are audit events (`verification.code_sent`, `verification.code_failed`, `verification.code_verified`) with neither the code nor the address.

#### `actions`
One row per change the agent asked the tenant's systems to make (item 2.3, DESIGN.md §9), by its idempotency key: the same request again in the conversation updates the row instead of adding one.

| Column | Type | Notes |
|---|---|---|
| `id` | uuid, PK | |
| `conversation_id` | uuid, FK, indexed | |
| `tenant_id` | text, FK, indexed | |
| `tool` | text | `cancel_order`, `update_shipping_address`, `create_return`, `issue_refund` |
| `order_id` | text | |
| `args` | bytea | The canonical arguments the key is computed from, as JSON encrypted with `PII_ENCRYPTION_KEY` (item 2.7), since they can hold a new address |
| `idempotency_key` | text, unique | `solvestar-` and the SHA-256 of the conversation id, tool, and canonical arguments; sent to the system as its `Idempotency-Key` |
| `status` | text | `denied` (by policy), `pending_approval` and `handed_over` (to the support team: approval needed, or `dry_run`), `succeeded`, `rejected` (the system refused), `failed` (no answer after retries; it may or may not have happened) |
| `mode` | text | The tenant's mode when it ran: `live` or `dry_run` |
| `policy_outcome` | text, nullable | `allow`, `require_approval`, or `deny` |
| `rule_ids` | jsonb, default `[]` | The policy rules that decided it |
| `policy_version` | integer, nullable | |
| `result` | jsonb, nullable | What the system returned (the order, return, or refund), for `succeeded` |
| `error_code` | text, nullable | The system's refusal code, or `no_answer` |
| `attempts` | integer, default 0 | Calls to the system, across every run of this key |
| `approved_by` | text, nullable | Who approved it, for an action that needed approval (item 2.4) |
| `created_at`, `updated_at` | timestamptz | |

A key that succeeded returns its stored result without calling the system again; any other status is checked again when the request is repeated, since verification or the order may have changed. Every run is also an audit event, `action.<status>`, with the tool, order, key, mode, policy outcome, rule ids, policy version, error code, and attempts.

#### `approvals`
A person's decision on an action the policy sends for approval, one per action (item 2.4, DESIGN.md §11). The action's `ApprovalWorkflow` waits for it, makes an approved change, and tells the customer; while it's `pending`, the conversation is `pending_approval`.

| Column | Type | Notes |
|---|---|---|
| `id` | uuid, PK | |
| `action_id` | uuid, FK, unique | |
| `conversation_id` | uuid, FK, indexed | |
| `tenant_id` | text, FK, indexed | |
| `workflow_id` | text | `approval-<id>`, the Temporal workflow |
| `status` | text | `pending`; `approved`, `rejected` (by a person); `expired` (no decision within the SLA); `not_started` (Temporal couldn't be reached, so it went to the support team) |
| `decided_by`, `decided_at` | text, timestamptz, nullable | `system` for `expired` |
| `note` | text, nullable | The person's note, told to the customer when rejected |
| `due_at` | timestamptz | When the SLA ends (`approvals.sla_hours` in `tenant.yaml`) |
| `outcome_message` | text, nullable | What the customer was told of the outcome (also a message in the conversation) |
| `model_told_at` | timestamptz, nullable | When the model was told the outcome, with the customer's next message |
| `created_at` | timestamptz | |

Audit events: `approval.requested`, `approval.approved`, `approval.rejected`, `approval.expired`, and `approval.email_failed`.

#### `rollout_stages`
A store's rollout stages (item 5.1, DESIGN.md §10), set by its admins in the console. The stage for a conversation is its intent's, else the store's default (`*`), else `production`.

| Column | Type | Notes |
|---|---|---|
| `tenant_id` | text, FK, PK | |
| `intent` | text, PK | A triage intent, or `*` for the store's default |
| `stage` | text | `off` (the team answers), `shadow` (the team answers; the AI's replies and actions are recorded), `production` (the AI answers) |
| `updated_by`, `updated_at` | text, timestamptz | Who set it, when |

Audit events: `rollout.stage_changed` (subject `rollout`, with the intent and the stage from and to), and `rollout.stage_applied` on a conversation sent to the team by its stage (with the stage, and the customer message shadow mode answers from).

#### `shadow_messages`
What the AI would have replied to each customer message in a shadowed conversation (item 5.1), never delivered.

| Column | Type | Notes |
|---|---|---|
| `id` | uuid, PK | |
| `tenant_id` | text, FK, indexed | |
| `conversation_id` | uuid, FK, indexed | The real conversation |
| `message_id` | uuid, FK → `messages.id`, unique | The customer's message it answers (once per message) |
| `body` | text | The reply, with emails and phone numbers as placeholders, as in `messages` |
| `pii_tokens` | bytea, nullable | Their values, encrypted |
| `handed_over` | boolean | It would have handed the conversation to a person |
| `handover_reason` | text, nullable | Why; or that its turn failed |
| `created_at` | timestamptz | |
| `trace_id` | text, nullable | The shadow turn's trace |

#### `shadow_actions`
Actions the AI would have taken in a shadowed conversation (item 5.1): validated and checked against verification and the policy as live, then not carried out.

| Column | Type | Notes |
|---|---|---|
| `id` | uuid, PK | |
| `tenant_id` | text, FK, indexed | |
| `conversation_id` | uuid, FK, indexed | The real conversation |
| `shadow_message_id` | uuid, FK, nullable, indexed | The reply it was part of; null until the turn's reply is recorded (a retried turn's unlinked actions are dropped) |
| `tool`, `order_id` | text | |
| `args` | bytea | Encrypted, as in `actions` |
| `policy_outcome` | text | `allow`, `require_approval`, `deny` |
| `rule_ids`, `policy_version` | jsonb, integer | The rules that decided it, and the policy's version |
| `created_at` | timestamptz | |

#### `shadow_outcomes`
A finished shadowed conversation (item 5.1 part B): what the staff member did, as they recorded it when finishing it in the console (the human baseline), what the AI would have done, and where they agreed (`agent/agreement.py`). Compared once, at finishing, so a later change to the rules doesn't change past results; finished again (the customer wrote again), the row is replaced. The console's shadow report reads it.

| Column | Type | Notes |
|---|---|---|
| `conversation_id` | uuid, FK, PK | The real conversation |
| `tenant_id` | text, FK, indexed | |
| `intent` | text | The staff member's |
| `action` | text | `none`, `issue_refund`, `cancel_order`, `update_shipping_address`, `create_return`, or `handed_on` |
| `order_id` | text, nullable | For a change |
| `amount` | numeric(12,2), nullable | For a refund |
| `finished_by`, `finished_at` | text, timestamptz | Who finished it, when |
| `ai_intent` | text, nullable | The AI's (its twin's latest triage) |
| `ai_action`, `ai_order_id`, `ai_amount` | text, text, numeric | Its last would-be change the policy allowed or sent for approval; `none` without one |
| `ai_handed_over` | boolean | It would have handed the conversation over |
| `intent_agrees`, `action_agrees`, `handover_agrees` | boolean | Each comparison: the same intent; the same change on the same order (a refund's amount within 5%), or neither changed anything; both handed over, or neither |
| `agrees` | boolean | All three: the figure against the 90% target |

Audit event: `shadow.finished` (by the staff member, with their intent, what they did, and the results), then `conversation.resolved`.

#### `policies`
Versions of a tenant's policy saved by its admins in the console (item 2.6, DESIGN.md §8). The policy in use is the higher version of the latest row here and the tenant's `config/tenants/<id>/policy.yaml`.

| Column | Type | Notes |
|---|---|---|
| `id` | uuid, PK | |
| `tenant_id` | text, FK, indexed | |
| `version` | integer | Unique per tenant; the next after the version in use when it was saved |
| `source` | text | The policy as the admin wrote it (YAML, in the policy file's format), with its `version:` line set to `version` |
| `created_by` | text | The admin's user name |
| `created_at` | timestamptz | |

Audit events: `policy.updated` (subject `policy`), and `widget.theme_updated` (subject `widget`) for the widget's look on `tenants`.

Removing prohibited data from a customer's message is audited as `pii.removed` on the conversation, with the kinds removed (`card`, `id`, `password`), never the values (item 2.7). In a conversation's audit details (a handoff's reason and summary, an error), emails and phone numbers are masked for good, as `[EMAIL]` and `[PHONE]`.

#### `agent_messages`
The resolution model's transcript (item 1.5): one row per model turn, as the Messages API `messages` list. `messages` holds what the customer saw; this holds what the model saw, including tool calls, tool results, and thinking blocks.

| Column | Type | Notes |
|---|---|---|
| `id` | uuid, PK | |
| `conversation_id` | uuid, FK | |
| `tenant_id` | text, FK, indexed | |
| `seq` | integer | Order within the conversation, from 1 |
| `role` | text | `user` (customer text or tool results) or `assistant` (the model's reply) |
| `content` | bytea | Content blocks exactly as sent or received, as JSON encrypted with `PII_ENCRYPTION_KEY` (item 2.7), e.g. `[{"type": "tool_use", "id": "toolu_…", "name": "search_knowledge_base", "input": {"query": "return window for used tents"}}]` |
| `created_at` | timestamptz | |

Constraint: `uq_agent_messages_conversation_id_seq`.

Rows are only appended, never edited: thinking blocks carry a signature that is valid only in the unchanged conversation that produced them, and an edited history also loses the prompt cache. A reply that stopped unfinished (refusal, `max_tokens`) is not stored, and every tool use is followed by its result, so the transcript can always be sent back to the model. Encrypted as a whole rather than masked: placeholders would change what's sent back.

Rows written before item 2.7 part B (in `agent_messages.content` and `actions.args`) stay plain JSON, and are read as they are; the migration couldn't encrypt them, having no key.

#### `ai_decisions`
One row per model call made for a conversation: the evidence for what the AI did, why, and what it cost.

| Column | Type | Notes |
|---|---|---|
| `id` | uuid, PK | |
| `conversation_id` | uuid, FK, indexed | |
| `tenant_id` | text, FK, indexed | |
| `step` | text | `triage`, `resolution` (one row per model call in the tool loop), or `handoff_summary` |
| `route` | text | Gateway route used, e.g. `triage`, `resolution` |
| `model` | text | Model that answered, e.g. `claude-haiku-5-5` (may differ from the route's primary after a fallback) |
| `call_id` | uuid, nullable | The gateway's call id, which is the call's `metering.id`. No foreign key: the gateway writes metering on its own schedule |
| `triage` | jsonb, nullable | Structured triage output: intent, confidence, risk, sentiment, language, needs_human, abusive |
| `prompt_version` | text | Version of the prompt file used |
| `input_tokens`, `output_tokens` | integer | Input includes cached tokens; `metering` has the cached and uncached split |
| `cost_usd` | numeric(12,6) | |
| `latency_ms` | integer | |
| `created_at` | timestamptz | |
| `trace_id` | text, nullable | |

Example: `step='triage', route='triage', model='claude-haiku-5-5', triage={"intent": "order_status", "confidence": 0.93, "risk": "low", "sentiment": "neutral", "language": "en", "needs_human": false}, input_tokens=812, output_tokens=64, cost_usd=0.001132, latency_ms=410`. (Illustrative values.)

#### `metering`
One row per call through the LLM gateway, written by the gateway (DESIGN.md §6.6): which model answered, how many attempts it took, and what it cost. The basis for cost dashboards, the gateway's budgets per tenant (2.5: today's and this month's spend is summed from it before each call), and SaaS billing.

| Column | Type | Notes |
|---|---|---|
| `id` | uuid, PK | The `call_id` the gateway returns to the caller; `ai_decisions.call_id` points here |
| `tenant_id` | text, FK | |
| `conversation_id` | uuid, nullable, indexed | No foreign key: the gateway also serves calls outside conversations (evals, KB ingestion) and must not depend on the api's write order |
| `route` | text | e.g. `triage`, `resolution` |
| `platform`, `model` | text | What finally answered, or the last target tried if none did |
| `outcome` | text | `ok`, `refused`, `max_tokens`, `unavailable` (every target failed), `error` (malformed request, or a stream that failed or was abandoned after output began) |
| `attempts` | integer | All attempts across the route's targets |
| `fallback_path` | jsonb, default `[]` | Each failed attempt in order: platform, model, error kind, HTTP status. Empty when the first attempt succeeded |
| `input_tokens`, `output_tokens` | integer | |
| `cache_creation_input_tokens`, `cache_read_input_tokens` | integer | Prompt-cache writes and reads, priced differently from regular input |
| `cost_usd` | numeric(12,6) | Computed from `config/gateway/pricing.yaml` |
| `latency_ms` | integer | Whole call, including retries and fallbacks |
| `ttft_ms` | integer, nullable | Time to first token, for streams |
| `provider_request_id` | text, nullable | The platform's request id, for support tickets with the provider |
| `trace_id` | text, nullable | |
| `created_at` | timestamptz | |

Index: `ix_metering_tenant_id_created_at`, for cost per tenant per period. Monthly partitioning (DESIGN.md §12) is deferred until volume warrants it.

Example: `route='resolution', model='claude-sonnet-5-5', outcome='ok', attempts=1, fallback_path=[], input_tokens=18, output_tokens=12, cost_usd=0.000156, latency_ms=1136, ttft_ms=610` (from a local test call).

`metering` and `ai_decisions` overlap on tokens and cost on purpose: `metering` is the gateway's billing record of every call, including failed ones and calls outside conversations; `ai_decisions` is the agent's record of why each call was made within a conversation.

#### `audit_events`
Append-only record of security- and business-relevant events: who did what, to what, and when.

| Column | Type | Notes |
|---|---|---|
| `id` | bigint, identity PK | Monotonic, so events have a total order |
| `tenant_id` | text, FK | |
| `actor` | text | `ai`, `system`, or a user id |
| `event` | text | e.g. `conversation.escalated`, `verification.succeeded`, `action.denied` |
| `subject` | text, nullable | What the event is about, e.g. a conversation id or order id |
| `details` | jsonb, default `{}` | Event data, e.g. policy rule ids, execution mode |
| `trace_id` | text, nullable | |
| `created_at` | timestamptz | |

Index: `ix_audit_events_tenant_id_created_at`, for "events for this tenant in this period".

**Append-only enforcement:** the migration installs the trigger `audit_events_append_only` (function of the same name), which raises `audit_events is append-only` on any `UPDATE` or `DELETE`. This holds even for code with full table privileges. Retention of audit events (deleting old rows) will need a separate, audited mechanism (for example partition drops) when retention is built.

### 2.3 Knowledge base

Help-center content, chunked and embedded for search (DESIGN.md §7). Each ingestion builds a new **KB version**; searches read only the tenant's active version, so a build in progress or a failed build is never served. Deleting a version deletes its documents and chunks (cascading foreign keys).

```mermaid
erDiagram
    tenants ||--o{ kb_versions : "builds"
    kb_versions ||--o{ kb_documents : "contains"
    kb_versions ||--o{ kb_chunks : "contains"
    kb_documents ||--o{ kb_chunks : "split into"
    tenants ||--o{ content_gaps : "has"
    kb_versions |o--o{ content_gaps : "searched"

    kb_versions {
        uuid id PK
        string tenant_id FK
        int version "UK with tenant_id"
        string status "building, active, retired, failed"
        string embedding_model "nullable until built"
        int document_count
        int chunk_count
        string error "nullable"
        timestamptz created_at
        timestamptz activated_at "nullable"
    }
    kb_documents {
        uuid id PK
        string tenant_id FK
        uuid kb_version_id FK
        string external_ref "UK with kb_version_id"
        string title
        string url
        string category "nullable"
        date source_updated "nullable"
        string content_hash
        timestamptz created_at
    }
    kb_chunks {
        uuid id PK
        string tenant_id FK
        uuid kb_version_id FK
        uuid document_id FK
        int ordinal
        string heading_path
        string text
        string context
        int token_count
        vector embedding "1024, HNSW cosine"
        tsvector tsv "generated, GIN"
    }
    content_gaps {
        uuid id PK
        string tenant_id FK
        string query
        uuid kb_version_id FK "nullable"
        float best_score "nullable"
        uuid conversation_id "no FK, nullable"
        timestamptz created_at
    }
```

#### `kb_versions`
One build of a tenant's knowledge base. Created as `building`; on success it becomes `active` and the previous active version `retired`, in one transaction. A build that fails is marked `failed` with its `error`. After each successful build, the two most recent retired versions are kept and older retired and failed versions are deleted.

Constraints: `uq_kb_versions_tenant_id_version`; `uq_kb_versions_tenant_id_active`, a partial unique index on `tenant_id` where `status = 'active'`, so a tenant can never have two active versions.

Example: `(tenant_id='eastwind-home', version=2, status='active', embedding_model='voyage-4', document_count=14, chunk_count=27)`.

#### `kb_documents`
An article as ingested into one version.

| Column | Type | Notes |
|---|---|---|
| `kb_version_id` | uuid, FK → `kb_versions.id`, cascade delete | |
| `external_ref` | text | The article's id in the source system, e.g. `return-policy`. Unique per version |
| `title`, `url` | text | Shown with search results and used for citations |
| `category` | text, nullable | e.g. `Returns and refunds` |
| `source_updated` | date, nullable | When the source says the article was last updated |
| `content_hash` | text | SHA-256 of title, URL, and body; unchanged articles reuse their chunks' context on re-ingestion |

#### `kb_chunks`
A heading section of an article, ready for search.

| Column | Type | Notes |
|---|---|---|
| `kb_version_id` | uuid, FK, cascade delete | Repeated from the document so searches filter without a join |
| `document_id` | uuid, FK → `kb_documents.id`, cascade delete, indexed | |
| `ordinal` | integer | Position within the document |
| `heading_path` | text | e.g. `Return policy > Return shipping` |
| `text` | text | The section's markdown |
| `context` | text | One sentence placing the section within its article, written by the `contextualize` route |
| `token_count` | integer | Estimated (about four characters per token) |
| `embedding` | vector(1024) | Of heading path, context, and text; HNSW index with cosine distance |
| `tsv` | tsvector, generated | Keyword index: heading path weighted highest, then context, then text; GIN index |

Index: `ix_kb_chunks_tenant_id_kb_version_id`.

#### `content_gaps`
A search that found nothing relevant, for the content-gaps report.

| Column | Type | Notes |
|---|---|---|
| `query` | text | The model's search, with emails and phone numbers masked as `[EMAIL]` and `[PHONE]` (item 2.7) |
| `kb_version_id` | uuid, FK, nullable, `SET NULL` on delete | Version searched |
| `best_score` | float, nullable | Highest reranker score among the candidates, to tell "nothing close" from "nearly" |
| `conversation_id` | uuid, nullable | No foreign key, as for `metering` |

Index: `ix_content_gaps_tenant_id_created_at`.

---

## 3. `solvestar` database: planned tables

From DESIGN.md §12, with the implementation item that adds each. Columns are indicative; each is designed when its item is planned. All carry `tenant_id` (tenant edges omitted from the diagram for readability).

```mermaid
erDiagram
    conversations ||--o{ feedback : "receives"
    eval_runs ||--o{ eval_results : "contains"

    conversations {
        uuid id PK
    }
```

| Table(s) | Purpose | Item |
|---|---|---|
| `eval_runs`, `eval_results` | Eval results per git SHA and prompt version. **Decided (1.7):** files for now (`evals/reports/<run>/results.json`, git-ignored; baselines committed in `evals/baselines/`); tables when the console shows eval history | 5.x |
| `outbox_emails` | Demo and test email outbox | 3.2 |
| `feature_flags`, canary % | Canary share per tenant × intent; feature flags (`rollout_stages`, `shadow_messages`, `shadow_actions`, and `shadow_outcomes`, the human baseline, were built in 5.1) | 5.2 |
| `feedback` | CSAT, thumbs, agent edits | Not yet scheduled |

The two open data-model points from [FLOWS.md §5](FLOWS.md#5-open-points-found-while-drawing-the-flows) were decided in item 1.5: order verification lives in `order_verifications`, and `status` and `role` values are listed with their tables above.

---

## 4. `eastwind_commerce` database (simulated customer system)

This schema belongs to the (simulated) customer, not to SolveStar. It is created directly from metadata by `make seed` (no migrations: reseeding rebuilds it), and SolveStar never queries it; it exists so the mock API has realistic data behind it. (The agent scenario runner, a test tool, reads it to pick real orders.) Amounts are integer cents. Both stores share the tables, separated by a `store` column (`outdoor`, `home`).

### 4.1 Entity relationship diagram

```mermaid
erDiagram
    customers ||--o{ orders : "places"
    orders ||--|{ order_lines : "contains"
    products ||--o{ order_lines : "sold as"
    orders ||--o{ fulfillments : "shipped in"
    fulfillments ||--|{ tracking_events : "tracked by"
    orders ||--o{ refunds : "refunded by"
    orders ||--o{ returns : "returned in"
    tickets ||--o{ ticket_comments : "has"

    products {
        string sku PK "EO-TNT-0101"
        string store "indexed"
        string name
        string category
        int price_cents
        bool final_sale
        int warranty_months
    }
    customers {
        string id PK "EO-C100189"
        string store "indexed"
        string email
        string first_name
        string last_name
        string phone "nullable"
        jsonb address "nullable"
        timestamptz created_at
    }
    orders {
        string id PK "EO-101734"
        string store "indexed"
        string customer_id FK "indexed"
        string status
        timestamptz placed_at
        int subtotal_cents
        int shipping_cents
        int tax_cents
        int total_cents
        jsonb shipping_address
        timestamptz cancelled_at "nullable"
    }
    order_lines {
        string order_id PK, FK
        int line_no PK
        string sku FK
        int quantity
        int unit_price_cents
    }
    fulfillments {
        string id PK "EO-101734-F1"
        string order_id FK "indexed"
        string carrier
        string tracking_number
        string status
        text_array skus
        timestamptz shipped_at "nullable"
        date estimated_delivery "nullable"
        timestamptz delivered_at "nullable"
    }
    tracking_events {
        string fulfillment_id PK, FK
        int seq PK
        timestamptz occurred_at
        string status
        string location "nullable"
        string description
    }
    refunds {
        string id PK "EO-100034-R1"
        string order_id FK "indexed"
        int amount_cents
        string reason
        timestamptz created_at
    }
    returns {
        string id PK "EO-100034-RT1"
        string order_id FK "indexed"
        text_array skus
        string reason
        string status "awaiting_item"
        int return_shipping_cents
        string label_url
        timestamptz created_at
    }
    idempotency_keys {
        string store PK
        string key PK
        string request_hash
        int status_code
        jsonb response
        timestamptz created_at
    }
    tickets {
        int id PK "identity, from 5001"
        string store
        string subject
        string body
        string status "open"
        string requester_email "nullable"
        string_array tags
        string idempotency_key UK "nullable"
        timestamptz created_at
    }
    ticket_comments {
        int id PK "identity"
        int ticket_id FK
        string author "customer"
        string body
        timestamptz created_at
    }
```

**Notes:**
- An order has one or more lines and zero or more fulfillments (none while processing or if cancelled; more than one for a partial shipment).
- `fulfillments.skus` lists which products a shipment carries. It is an array rather than a link table, matching how many commerce systems expose it.
- `tracking_events` are ordered by `seq` within a fulfillment.
- `tickets` and `ticket_comments` are Eastwind's helpdesk (item 1.5), empty after seeding. SolveStar creates a ticket when it hands a conversation to a person and adds the customer's later messages as comments. A repeated `idempotency_key` returns the existing ticket.
- `returns` (item 2.3) are returns started through the API, empty after seeding. Return shipping follows the return policy: free for damaged, defective, or wrong items, otherwise 695 (4900 when furniture is returned at Home).
- `idempotency_keys` (item 2.3) holds the stored response of each order change by its `Idempotency-Key`, per store: a repeated request gets that response instead of acting again, and the same key with a different request (by `request_hash`) is refused. A refused change stores nothing.
- Order status values: `processing`, `partially_shipped`, `shipped`, `delivered`, `cancelled`. Shipment and tracking status values: `label_created`, `in_transit`, `out_for_delivery`, `delivered`, `exception`.

### 4.2 Example: a lost-shipment order (planted scenario)

| Table | Row |
|---|---|
| `orders` | `EO-101734`, customer `EO-C100189`, `shipped`, subtotal 37485, shipping 0, tax 2999, total 40484 |
| `order_lines` | line 1: `EO-FTW-0402` × 2 at 10995; line 2: `EO-TNT-0501` × 1 at 15495 |
| `fulfillments` | `EO-101734-F1`, UPS, `in_transit`, both SKUs, estimated delivery long past, not delivered |
| `tracking_events` | 1 `label_created` Reno, NV → 2 `in_transit` (picked up) Reno, NV → 3 `in_transit` Louisville, KY, then no further updates |

Ids are stable for a given seed; dates are relative to the time of seeding.

### 4.3 From Eastwind's API to SolveStar's domain model

The mock API returns Eastwind's own JSON shape. The adapter (`libs/adapters/src/solvestar_adapters/eastwind.py`) maps it to SolveStar's domain models (`libs/domain/src/solvestar_domain/models.py`), so nothing else in SolveStar depends on Eastwind's schema (ADR-008).

| Eastwind (table → API field) | Domain model | Mapping |
|---|---|---|
| `customers` → customer object | `Customer` | `address` is exposed as `default_address` → `Address` |
| `products` → product object | `Product` | `price_cents` → `price: Money` |
| `orders` → order object | `Order` | `*_cents` → `Money` (cents ÷ 100 as `Decimal`, with currency) |
| `order_lines` + `products` → `line_items[]` | `OrderLine` | API joins product `name` and `final_sale` onto each line |
| `fulfillments` → `fulfillments[]` | `Shipment` | Renamed; status mapped to `ShipmentStatus` |
| `tracking_events` → `fulfillments[].tracking_events[]` | `TrackingEvent` | |
| `refunds` → `refunds[]` | `Refund` | `amount_cents` → `amount: Money` |
| `returns` → `returns[]` | `Return` | `return_shipping_cents` → `return_shipping: Money`; status mapped to `ReturnStatus` |

Error handling at the boundary: a missing record (HTTP 404) becomes `None` for reads; for order changes, the store's refusals (404, 409, 422) become `ActionRejected` with Eastwind's code, such as `order_not_cancellable`. Timeouts, connection errors, other non-200 responses, invalid JSON, and payloads that do not match the expected shape all become `UpstreamError`, which the agent turns into a graceful escalation ([FLOWS.md F7](FLOWS.md#f7-degraded-dependencies)).

Each tenant is configured with its adapter and store (`config/tenants/eastwind-outdoor/tenant.yaml`: `commerce: {adapter: eastwind, store: outdoor}`), and the adapter prefixes every request with `/stores/<store>`, so one tenant can never read another store's records.

---

## 5. Conventions

| Topic | Convention |
|---|---|
| Tenant scoping | Every tenant-owned row has `tenant_id`; every statement through a SolveStar session is filtered by the current tenant scope, and fails without one (`solvestar_db.scope`, 2.5); isolation tests in CI |
| Primary keys | UUID for SolveStar rows; identity `bigint` for `audit_events` (ordering); text for `tenants` (readable ids from config) |
| Status-like columns | Plain text validated in application code, so adding a value needs no migration |
| Timestamps | `timestamptz`, stored in UTC, defaulting to `now()` |
| Money | `numeric` in SolveStar (`cost_usd`); `Decimal` with currency in domain models; integer cents in Eastwind's system |
| Naming | Constraint and index names follow a fixed convention (`pk_`, `fk_`, `uq_`, `ix_`), so migrations are reproducible |
| Personal data | Not copied from customer systems; in message text, emails and phone numbers are placeholders with the values encrypted, and the model's transcript and action arguments are encrypted (item 2.7, ADR-015) |
| Migrations | Alembic, `apps/api/migrations/`; every migration upgrades and downgrades (tested); changes are backward compatible across one release: expand → migrate → contract (DESIGN.md §18) |
