# SolveStar: Flows

| | |
|---|---|
| **Status** | Living document; flows are refined as each item is planned |
| **Last updated** | 2026-11-18 |
| **Related** | [Architecture](ARCHITECTURE.md), [Data Model](DATA_MODEL.md), [System Design](DESIGN.md) §4 (request flows), §5 (agent), §9 (action executor), §19 (reliability) |

This document shows what happens, step by step, from the moment a customer starts a conversation until the AI resolves it, escalates it to a human, or waits for a human approval. Each flow notes the implementation item that delivers it. Points the design does not yet settle are marked **(open point N)** and listed in §5 with a proposed resolution.

Participant names match [ARCHITECTURE.md](ARCHITECTURE.md): `api` modules (channels, agent, retrieval, identity, actions, policy) run in one process; `gateway` is the LLM gateway service; adapters reach the customer's commerce system and helpdesk.

---

## 1. End-to-end overview

Every customer message on any channel follows this path. Code makes every decision that matters for safety (verification, policy, limits); the model decides what to say and which tool to call.

```mermaid
flowchart TD
    START([Customer sends a message<br/>chat or email]) --> RECV[Channel receives it<br/>resolve tenant, normalize, mask PII]
    RECV --> CONV{Conversation<br/>exists?}
    CONV -->|no| NEW[Create conversation<br/>status active, rollout stage fixed]
    CONV -->|yes| STATE{Conversation<br/>status?}
    STATE -->|escalated| HUMANQ[Append to helpdesk ticket<br/>AI does not reply]
    STATE -->|active / resolved| SAVE
    NEW --> SAVE[Save message]
    SAVE --> TRIAGE[Triage on fast model<br/>intent, confidence, risk,<br/>sentiment, needs_human]
    TRIAGE --> EARLY{Escalate now?<br/>asked for human, low confidence,<br/>intent not enabled, abuse,<br/>high risk + negative}
    EARLY -->|yes| ESC
    EARLY -->|no| LOOP[Resolution loop on stronger model<br/>streams reply, may call tools]
    LOOP --> TOOL{Tool call?}
    TOOL -->|no: final answer| REPLY[Deliver reply<br/>with citations]
    TOOL -->|search_knowledge_base| KB[Hybrid search<br/>return top chunks]
    TOOL -->|read order / tracking| VER{Verified for<br/>this order?}
    VER -->|no| ASK[Ask for order number<br/>and email, verify]
    VER -->|yes| READ[Read via adapter<br/>minimal, masked result]
    TOOL -->|write action<br/>Phase 2| EXEC[Action executor:<br/>verification, policy,<br/>rollout mode, idempotency]
    TOOL -->|escalate_to_human| ESC
    KB --> LIMIT
    ASK --> LIMIT
    READ --> LIMIT
    EXEC -->|allow| DONE_ACT[Execute via adapter, audit]
    EXEC -->|require_approval| APPROVAL[Start approval workflow<br/>tell customer a specialist<br/>will confirm]
    EXEC -->|deny| DENIED[Return reason to model<br/>explain or escalate]
    DONE_ACT --> LIMIT
    DENIED --> LIMIT
    LIMIT{Step or token budget<br/>exceeded, repeated errors,<br/>dependency down?}
    LIMIT -->|yes| ESC
    LIMIT -->|no| LOOP
    REPLY --> WAIT([Wait for the customer])
    WAIT -->|customer confirms<br/>or goes idle| RESOLVED([Resolved by AI<br/>solved ticket logged])
    WAIT -->|new message| START
    APPROVAL --> PENDING([Pending approval<br/>see F5])
    ESC[Escalate: handoff summary,<br/>create helpdesk ticket,<br/>tell customer what happens next] --> HUMAN([Escalated to a human<br/>see F4])
```

---

## 2. Conversation lifecycle

Status values (open point 1, decided in item 1.5). `active` and `escalated` are used from item 1.5, `pending_approval` from 2.4 part A, `resolved` and `closed` from 2.4 part B1 (DESIGN.md §11).

```mermaid
stateDiagram-v2
    [*] --> active: first message
    active --> active: AI replies
    active --> pending_approval: action needs approval (2.4)
    pending_approval --> active: approved or rejected, customer informed
    pending_approval --> escalated: approval SLA missed
    active --> escalated: escalation rule fires
    active --> resolved: idle timeout after an answer
    resolved --> active: customer writes again within reopen window
    escalated --> resolved: the ticket is solved
    resolved --> closed: reopen window passes
    closed --> [*]
```

| Status | Meaning | Who replies |
|---|---|---|
| `active` | AI is handling the conversation | AI |
| `pending_approval` | A proposed action awaits a supervisor (from 2.4) | AI: answers questions; makes no other changes until the customer hears back |
| `escalated` | Handed to a human; `assigned_to` is the person who took over the chat in the console, or empty while it waits in the team's queue (2.6) | Human only; the AI no longer replies (open point 3) |
| `resolved` | Issue resolved by AI or human; can reopen | AI, if reopened |
| `closed` | Final; a new message starts a new conversation | n/a |

`messages.role` values: `customer`, `assistant` (AI), `agent` (human staff, from item 2.6), `system` (notices such as "handed to the support team"). Tool calls and results are recorded in the model transcript (`agent_messages`) and, from Phase 2, `actions`, not as messages.

---

## 3. Sequence diagrams

| Flow | What it shows | Item |
|---|---|---|
| [F1](#f1-chat-conversation-start) | Chat conversation start | 1.6 |
| [F2](#f2-question-answered-from-the-help-center) | Question answered from the help center | 1.4, 1.5 |
| [F3](#f3-order-status-with-order-level-verification) | Order status with order-level verification | 1.5 |
| [F4](#f4-escalation-to-a-human) | Escalation to a human | 1.5; live takeover 2.6 |
| [F5](#f5-refund-that-needs-approval) | Refund that needs approval | 2.1–2.4, 2.6 |
| [F6](#f6-email-conversation) | Email conversation | Phase 3 |
| [F7](#f7-degraded-dependencies) | Degraded dependencies | 1.3, 1.5 |
| [F8](#f8-shadow-mode) | Shadow mode | 5.1 |

### F1. Chat conversation start

The widget is embedded in the brand's storefront. The widget key identifies the tenant; the conversation reference (issued by the api when the conversation starts, kept in the browser) identifies the conversation.

```mermaid
sequenceDiagram
    actor C as Customer
    participant W as Chat widget
    participant CH as api: channels
    participant RD as Redis
    participant PR as api: privacy
    participant CV as api: conversations
    participant DB as Postgres

    C->>W: Opens chat on the brand site
    W-->>C: Greeting and AI disclosure, "talk to a person" always visible
    C->>W: Types first message
    W->>CH: POST /chat/sessions (widget key)
    CH->>RD: Rate limit check (new conversations per IP)
    CH->>CV: Create conversation (random reference)
    CV->>DB: Insert conversation (status active, rollout stage)
    CH-->>W: Conversation reference
    W->>CH: POST /chat/messages (widget key, reference, client message id, text)
    CH->>CH: Resolve tenant from widget key, check the conversation belongs to it
    CH->>RD: Rate limit check (per IP, per conversation), turn lock, client message id
    alt over limit, still replying, or a repeated message
        CH-->>W: 429 or 409, widget asks the customer to wait or reloads the conversation
    else accepted
        CH->>PR: Detect and mask PII
        PR-->>CH: Masked text (prohibited data removed)
        CH->>CV: Record the message
        CV->>DB: Insert message (role customer, masked body)
        CH-->>W: Open SSE stream for the reply
        opt prohibited data was removed (2.7)
            CH-->>W: notice event: what was removed, and not to share it
        end
        Note over CH,DB: Continues with triage and resolution (F2, F3, F4)
    end
```

Notes:
- A reconnecting widget keeps its reference, so it continues the same conversation, and reloads it from `GET /chat/conversations/<ref>/messages`. Duplicate sends are handled by the client message id (open point 6); a message sent while a reply is still streaming gets `409`.
- As built in 1.6 part A: rate limits per IP and per conversation; in 2.5, per store too (`chat.messages_per_minute`), with the per-IP limits counted per store. In 2.7 part A, card numbers, ID numbers, and passwords are removed at the start of the agent's turn, so for every channel, and the customer gets a fixed notice (DESIGN.md §15). In part B, emails and phone numbers are stored as placeholders with the values encrypted, and restored when read.
- Phase 1 uses a fixed rollout stage (`production`); per-intent stages arrive in 5.1.

### F2. Question answered from the help center

Example: "How long do I have to return a tent?"

```mermaid
sequenceDiagram
    actor C as Customer
    participant W as Chat widget
    participant AG as api: agent
    participant GW as gateway
    participant LLM as Claude (Anthropic API)
    participant RT as api: retrieval
    participant DB as Postgres

    Note over AG: Message saved (F1)
    AG->>GW: generate(route triage, conversation)
    GW->>LLM: Fast model, structured output
    LLM-->>GW: intent return_policy, confidence 0.95, risk low
    GW-->>AG: Triage result + usage
    AG->>DB: Insert ai_decisions (step triage), set conversation intent
    AG->>GW: generate/stream(route resolution, tools, conversation)
    GW->>LLM: Stronger model, streaming
    LLM-->>GW: tool_use search_knowledge_base("tent return window")
    GW-->>AG: Tool call
    AG->>RT: search(tenant, query)
    RT->>GW: embed(query)
    GW-->>RT: Query vector
    RT->>DB: Vector search + keyword search (tenant, active KB version)
    DB-->>RT: Top 30 + top 30
    RT->>RT: Reciprocal rank fusion
    RT->>GW: rerank(query, top 30)
    GW-->>RT: Relevance scores
    RT->>RT: Keep the top 5 above the minimum relevance
    RT-->>AG: Chunks with titles and URLs
    AG->>GW: Continue stream with tool result (marked untrusted data)
    GW->>LLM: Messages + tool result
    loop streamed answer
        LLM-->>GW: Text delta
        GW-->>AG: Text delta
        AG-->>W: SSE text delta
        W-->>C: Text appears as it is written
    end
    AG->>DB: Insert assistant message and ai_decisions (resolution step)
    AG-->>W: SSE done event (citations)
    W-->>C: Answer with links to the cited articles
    opt nothing relevant found
        RT->>DB: Log content gap (during the search)
        AG-->>W: Says it could not find this, offers a person
    end
```

### F3. Order status with order-level verification

Example: "Where is my order?" Order details are never revealed before the customer proves they placed the order (order number + matching email, DESIGN.md §14.2). The verification check is done **by code**, not by the model **(open point 2)**.

```mermaid
sequenceDiagram
    actor C as Customer
    participant W as Chat widget
    participant AG as api: agent
    participant GW as gateway
    participant ID as api: identity
    participant AD as Eastwind adapter
    participant EW as Commerce API
    participant DB as Postgres

    Note over AG,GW: Triage: intent order_status
    AG->>GW: Resolution stream
    GW-->>AG: Model asks for order number and email
    AG-->>W: "Could you share your order number and the email you used?"
    C->>W: EO-101734, olivia.johnson.189@example.com
    W->>AG: POST /chat/messages
    AG->>GW: Resolution stream
    GW-->>AG: tool_use verify_order(EO-101734, email)
    AG->>ID: verify_order
    ID->>AD: get_order(EO-101734)
    AD->>EW: GET /stores/outdoor/orders/EO-101734
    EW-->>AD: Order JSON
    AD-->>ID: Order (customer EO-C100189)
    ID->>AD: get_customer(EO-C100189)
    AD->>EW: GET /stores/outdoor/customers/EO-C100189
    EW-->>AD: Customer JSON
    AD-->>ID: Customer
    alt email matches
        ID->>DB: Record order-level verification for this conversation and order
        ID->>DB: Upsert customers_ref, link conversation, audit verification.succeeded
        ID-->>AG: verified
        AG->>GW: Continue with tool result
        GW-->>AG: tool_use get_shipment_tracking(EO-101734)
        AG->>AG: Check: verified for this order? yes
        AG->>AD: get_order(EO-101734)
        AD->>EW: GET /stores/outdoor/orders/EO-101734
        EW-->>AD: Order JSON
        AD-->>AG: Order with shipments and tracking events
        AG->>GW: Tool result: minimal, masked (status, carrier, last event, ETA)
        GW-->>AG: Streamed answer
        AG-->>W: "Your order shipped with UPS on Oct 25 and was due Oct 29. The last update was Oct 26 in Louisville, KY."
    else no match or order not found
        ID->>DB: Count failed attempt, audit verification.failed
        ID-->>AG: not verified (same message for both cases)
        AG-->>W: "I couldn't match those details. Please check them."
        Note over ID: Repeated failures escalate (F4)
    end
```

Notes:
- "Order not found" and "email does not match" give the customer the same answer, so the chat cannot be used to discover valid order numbers.
- Tool results sent to the model are minimal and masked: no full address or phone unless the task needs it.
- In this example the shipment is a planted **lost shipment** (no tracking update for over 7 days). The help-center policy treats it as lost; in Phase 1 the AI cannot reship or refund (read-only), so it explains the policy and escalates with a summary (F4). In Phase 2 it could offer a replacement or refund through the action executor (F5).

### F4. Escalation to a human

Escalation is triggered in three ways: by **triage** (before the AI answers), by the **model** (calling `escalate_to_human`), or by **code** (limits and failures the model cannot override).

| Trigger | Detected by | Example |
|---|---|---|
| Customer asks for a person | Triage (`needs_human`) | "I want to talk to someone" |
| Low triage confidence, intent not enabled for the tenant | Triage + tenant config | An intent still in `off` stage |
| High risk with negative sentiment | Triage | Angry customer, chargeback threat |
| Abuse | Triage | Abusive language |
| AI cannot help within policy | Model (`escalate_to_human`) | Lost shipment needing a replacement (Phase 1) |
| Policy `deny` for something the customer needs | Model, after a deny result | Refund outside the window |
| Repeated verification failures | Code (identity) | 3 failed order checks |
| Step limit (8 tool calls per turn) or token budget exceeded | Code (agent loop) | Looping on a hard question |
| Repeated tool errors, customer system down | Code (agent loop) | Commerce API returning 503 (F7) |
| All LLM platforms unavailable, or model refusal | Code (gateway result) | Provider outage (F7) |

```mermaid
sequenceDiagram
    actor C as Customer
    participant W as Chat widget
    participant AG as api: agent
    participant GW as gateway
    participant HDA as Helpdesk adapter
    participant HD as Helpdesk
    participant DB as Postgres
    actor H as Human agent

    alt triggered by triage or model
        Note over AG: Model calls escalate_to_human(reason, summary), or triage sets needs_human
    else triggered by code
        Note over AG: Limit or failure detected
        AG->>GW: generate(route handoff_summary, conversation)
        GW-->>AG: Summary (template summary if the LLM is unavailable)
    end
    AG->>HDA: create_ticket(transcript, summary, tags, queue, idempotency key)
    HDA->>HD: Create ticket
    HD-->>HDA: Ticket id
    HDA-->>AG: Ticket id
    AG->>DB: Conversation: status escalated, helpdesk_ticket_id (assigned_to empty: in the queue)
    AG->>DB: Insert system message, audit conversation.escalated (reason)
    AG-->>W: "I've passed this to our team with a summary, so you won't need to repeat yourself. They'll reply by email, usually within (hours)."
    W-->>C: Handoff message
    H->>HD: Opens ticket: transcript, summary, intent, verification state, orders, suggested next steps
    H->>HD: Works the case and replies to the customer
    opt customer writes again while escalated
        C->>W: New message
        W->>AG: POST /chat/messages
        AG->>HDA: Append message to ticket
        AG-->>W: "Thanks, I've added your message for our support team." (nothing once a person has the chat)
    end
    opt a person takes over the live chat in the console (2.6)
        H->>AG: POST .../takeover (the first to ask gets it; audited)
        AG->>DB: assigned_to = the person
        H->>AG: POST .../messages (reply)
        AG->>DB: Message, role agent
        AG->>HDA: Add the reply to the ticket, under the person's user name
        W->>AG: GET history, every 5 s while escalated
        AG-->>W: The reply, and "taken over"
        H->>AG: POST .../release (back to the team's queue, not to the AI)
    end
    HD-->>AG: Ticket solved (a signed webhook wakes the conversation's workflow, which reads the ticket; otherwise it reads it every 15 minutes)
    AG->>DB: Conversation: status resolved, audit conversation.resolved
```

Notes:
- **Handoff summary** (DESIGN.md §5.5): intent, what was tried, verification state, relevant orders, suggested next steps. The human never has to re-ask what the customer already said.
- **If the helpdesk is down**, the escalation is still recorded in SolveStar and the customer is told; ticket creation is retried in the background by the conversation's workflow (from 2.4), or on the customer's next message if Temporal is down. The idempotency key prevents duplicate tickets.
- **Reply address:** if the customer verified an order, the ticket's requester is the email on file; otherwise the handoff message asks for an email address, and the reply reaches the ticket as a comment.
- **How the human replies (open point 3):** in Phase 1, by email from the helpdesk. From item 2.6, a human can also take over the live chat from the console: one person at a time, the first to ask; their replies are stored with role `agent`, added to the ticket, and reach the widget, which checks for new messages every 5 seconds while the conversation is escalated. While they have the chat, the AI sends nothing, not even the acknowledgement. Releasing puts the conversation back in the team's queue; it never goes back to the AI.
- **Ticket status back to SolveStar (open point 4):** polling every 15 minutes from 2.4; from 2.6, a helpdesk webhook (signed per tenant) has the ticket read straight away, and polling stays for helpdesks without webhooks.
- **First-response deadline (2.4):** counted in the tenant's support hours; if no person has commented on the ticket by then, the customer is told it's still with the team (chat and email), and the ticket gets an internal note.
- **AI-resolved conversations** also produce a ticket, logged as solved with tags such as `ai_resolved` and `intent:order_status`, so every case appears in the helpdesk (DESIGN.md §3.1). From item 2.4: a conversation the AI answered is resolved after 24 hours without a message (per tenant), and closed 7 days later unless the customer writes again.

### F5. Refund that needs approval

Phase 2. Example: a verified customer asks for a $140 refund; the tenant policy requires approval above $100.

```mermaid
sequenceDiagram
    actor C as Customer
    participant W as Chat widget
    participant AG as api: agent
    participant ID as api: identity
    participant AX as api: action executor
    participant PO as policy (library)
    participant AD as Commerce adapter
    participant TP as Temporal
    participant WK as worker
    participant DB as Postgres
    actor S as Supervisor (console)

    Note over AG: Order-level verified (F3), intent refund_request
    AG->>ID: send_verification_code(email)
    ID-->>C: One-time code by email
    C->>W: Enters code
    W->>AG: Message
    AG->>ID: check_verification_code(code)
    ID->>DB: Verification level account, audit
    AG->>AX: issue_refund(EO-..., 140.00, "arrived damaged")
    AX->>AX: Validate schema, check verification level
    AX->>AD: Fetch order and refund history
    AD-->>AX: Order, delivered 12 days ago, 0 refunds in 90 days
    AX->>PO: evaluate(issue_refund, facts computed by code)
    PO-->>AX: require_approval (rule refund-approval-threshold)
    AX->>DB: Insert actions (status pending_approval, idempotency key), audit
    AX->>TP: Start ApprovalWorkflow(action id)
    AX-->>AG: pending_approval
    AG-->>W: "A specialist will confirm this refund. You'll hear back here or by email."
    AG->>DB: Conversation status pending_approval
    TP->>WK: Run ApprovalWorkflow
    WK->>DB: Approval visible in the console
    alt approved
        S->>WK: Approve (signal via api)
        WK->>AD: issue_refund (Idempotency-Key)
        AD-->>WK: Refund id
        WK->>DB: Action executed, audit (approved_by)
        WK-->>C: Confirmation on the original channel
        WK->>DB: Conversation status resolved
    else rejected
        S->>WK: Reject with note
        WK->>DB: Action rejected, audit
        WK-->>C: Explains the decision, offers next steps
    else no decision within SLA
        WK->>WK: Timer fires: reminder, then reassign
        WK-->>C: Update on the delay
    end
```

Other policy outcomes: **allow** executes immediately through the adapter (with idempotency key and audit) and the agent confirms in the same turn; **deny** returns the rule's reason to the model, which explains it and may escalate (F4). In `shadow` or `dry_run` mode the executor records the action instead of calling the adapter (F8).

**As built (2.4 part A, 2.6):** as above, with three differences: the supervisor decides on the console's Approvals page (2.6), or with `make approve` or `make reject` in a terminal (2.4), both of which signal the workflow with the decider's name; there is no reminder or reassignment, so a missed SLA hands the conversation to the support team with a ticket, and the customer is told; and the customer hears the outcome as a templated message in the conversation (seen when they return to it) and by email through the store's own email system. If Temporal can't be reached, the conversation goes to the support team with a ticket instead, as it did in 2.3. An allowed action in `dry_run` still goes to the support team with a ticket. Each change needs account-level verification, so the order-level verification above is followed by a one-time code.

### F6. Email conversation

Phase 3, pattern A (the support address routes to SolveStar). The same agent pipeline runs inside a durable workflow, non-streaming.

```mermaid
sequenceDiagram
    actor C as Customer
    participant SES as SES
    participant S3 as S3 + SNS
    participant CH as api: channels
    participant TP as Temporal
    participant WK as worker
    participant AG as agent pipeline (in worker)
    participant DB as Postgres
    participant HDA as Helpdesk adapter

    C->>SES: Email to support@brand
    SES->>S3: Store raw MIME, notify
    S3->>CH: Webhook (SNS signature)
    CH->>CH: Verify signature, parse MIME, resolve tenant from recipient
    CH->>CH: Dedupe by Message-ID, find thread (In-Reply-To, References)
    CH->>DB: Find or create conversation (tenant, email, thread id), save masked message
    CH->>TP: Start or signal EmailConversationWorkflow (id = thread id)
    TP->>WK: Run workflow
    WK->>AG: Triage + resolution (non-streaming)
    Note over AG: Sender matches account email and passes SPF/DKIM: order level.<br/>Account actions still need a one-time code.
    AG-->>WK: Reply (or escalation)
    alt stage production
        WK->>SES: Send reply (threaded, quoted history), retried on failure
    else stage assist
        WK->>DB: Hold draft for human approval in the console
    end
    WK->>HDA: Sync ticket (at escalation and resolution)
    SES-->>C: Reply email
```

Duplicate deliveries are processed once: the `Message-ID` check drops repeats, and the workflow id equals the thread id, so a second start is rejected by Temporal.

- As built in 3.1: the steps up to saving the message, with a signed webhook in place of SNS (locally `make email`; SES and SNS in 4.4). The `Message-ID` check is a unique key per store, so deliveries at the same moment are stored once too.
- As built in 3.2 part A: the workflow is the conversation's `ConversationWorkflow` (id from the conversation, not the thread), woken by an `email` signal; it answers the emails in order and sends each reply, retried for a day. No rollout stages yet (every reply is sent; 5.1).
- As built in 3.2 part B: order-level verification needs the sender to be the order's email and to have passed SPF and DKIM, as the delivery reports; otherwise the agent offers a one-time code, answered by reply.

### F7. Degraded dependencies

Failures end in a correct answer from a backup path or a graceful escalation, never an error page or a made-up answer (DESIGN.md §19).

**LLM platform failure (gateway, item 1.3):**

```mermaid
sequenceDiagram
    participant AG as api: agent
    participant GW as gateway
    participant ANT as Anthropic API
    participant BR as Bedrock
    participant DB as Postgres

    AG->>GW: generate/stream(route resolution)
    GW->>ANT: Request (primary)
    ANT-->>GW: 529 overloaded / timeout
    GW->>GW: Retry with backoff + jitter (honour retry-after)
    GW->>ANT: Retry
    ANT-->>GW: 529 again
    GW->>GW: Record failure, circuit breaker may open
    GW->>BR: Same model on fallback platform (Phase 4)
    alt fallback succeeds
        BR-->>GW: Response
        GW->>DB: Metering record (platform bedrock, fallback path)
        GW-->>AG: Response (caller unaware of the switch)
    else all platforms fail
        GW-->>AG: Typed result unavailable
        AG->>AG: Escalate with template summary (F4)
        Note over AG: Customer: apology, a person will follow up
    end
```

While the circuit is open, requests go straight to the fallback; half-open probes test the primary and close the circuit when it recovers. If a stream fails after text has reached the customer, the turn is closed gracefully and retried as a new turn rather than splicing two answers together.

**Customer system failure (adapter, item 1.5):**

```mermaid
sequenceDiagram
    actor C as Customer
    participant AG as api: agent
    participant AD as Eastwind adapter
    participant EW as Commerce API
    participant GW as gateway

    AG->>AD: get_order(EO-101734)
    AD->>EW: GET /stores/outdoor/orders/EO-101734
    EW-->>AD: 503 / timeout / malformed JSON
    AD-->>AG: UpstreamError
    AG->>GW: Tool result: "order system unavailable" (error)
    GW-->>AG: Model may retry once, or explain
    alt repeated tool errors
        AG->>AG: Escalate with context (F4)
        AG-->>C: "I can't reach our order system right now. I've passed your request to our team."
    end
```

The simulated commerce API can inject these faults (`EASTWIND_FAULT_LATENCY_MS`, `EASTWIND_FAULT_ERROR_RATE`), so this path is tested and demonstrable.

| Dependency down | Behaviour |
|---|---|
| Primary LLM platform | Gateway fails over to the secondary platform |
| All LLM platforms | Escalate with template summary; email retries later |
| Embeddings or reranker | Search degrades to keyword-only or fused order; knowledge questions are still answered |
| Retrieval database | Knowledge questions escalate; order tools still work |
| Commerce system | Order questions escalate with context |
| Helpdesk | Escalation recorded in SolveStar; ticket creation retried |
| Redis | Caches bypassed; conservative in-process rate limits |
| Temporal | Chat unaffected; approvals and email queue and resume |
| Postgres | Service unavailable (hard dependency) |

### F8. Shadow mode

Phase 5. Before the AI talks to customers for an intent, it runs on real (or simulated) traffic **without delivering anything**, and its decisions are compared with what human agents did.

```mermaid
sequenceDiagram
    actor C as Customer
    participant HD as Helpdesk
    actor H as Human agent
    participant API as api: agent pipeline
    participant AX as action executor
    participant DB as Postgres
    participant JOB as shadow comparison job

    C->>HD: Contacts support as usual
    HD->>API: Copy of the message (webhook, or simulator)
    API->>API: Triage, resolution, tools, exactly as live
    API->>AX: issue_refund(...)
    AX->>AX: Verification, policy as live, then mode shadow
    AX->>DB: shadow_actions: "would refund $42 on EO-..."
    AX-->>API: Simulated success
    API->>DB: shadow_messages: reply that would have been sent
    Note over API,C: Nothing is delivered to the customer
    H->>HD: Handles the case as normal
    JOB->>HD: Fetch human outcome (helpdesk adapter or simulator labels)
    JOB->>DB: Compare AI vs human: intent, action, outcome
    JOB->>DB: Agreement rate and disagreements for the shadow report
```

**As built (item 5.1), the demo's version:** the customer chats in the widget, and the staff member answers in SolveStar's console rather than a helpdesk, then records what they did when finishing the conversation (DESIGN.md §4.4).

```mermaid
sequenceDiagram
    actor C as Customer
    participant API as api
    participant WF as worker: ShadowWorkflow
    participant DB as Postgres
    actor S as Staff member (console)
    actor V as Supervisor (console)

    C->>API: Message (widget)
    API->>API: Triage: the intent's stage is shadow
    API->>DB: Escalated, ticket, rollout.stage_applied
    API-->>C: "Someone from our support team will reply here shortly."
    API->>WF: Signal-with-start: a new message
    WF->>DB: The AI's turn in the hidden twin: shadow_messages, shadow_actions
    S->>API: Take over; reply (the AI's drafts hidden from them)
    API-->>C: The staff member's replies
    S->>API: Finish: intent, action, order, amount
    API->>DB: shadow_outcomes (the comparison), resolved, ticket solved
    V->>API: Shadow report: agreement per intent, denied actions, disagreements
```

Stages after shadow (DESIGN.md §10): **assist** (AI drafts, human approves before delivery), **canary** (autonomous for a percentage of conversations), **production** (autonomous within policy).

---

## 4. What is recorded at each step

| Step | Written to |
|---|---|
| Message received or sent | `messages` (masked) |
| Every model call | `ai_decisions` (step, route, model, prompt version, tokens, cost, latency); `metering` from 1.3 |
| Verification attempt | `audit_events`; `verifications` from 2.1 |
| Tool call and its result | `agent_messages` (the model transcript, encrypted, 2.7 part B); the model only ever sees messages with prohibited data removed (2.7 part A) |
| Action attempt (any outcome) | `actions` and `audit_events` (Phase 2) |
| Escalation, resolution | `conversations` (status, ticket id), `audit_events`, helpdesk ticket |
| Shadow decisions | `shadow_messages`, `shadow_actions` (Phase 5) |

---

## 5. Open points found while drawing the flows

The design does not yet settle these. Each has a proposed resolution, to be confirmed when the named item is planned; agreed resolutions will then be written into DESIGN.md.

| # | Open point | Proposed resolution | Decide in |
|---|---|---|---|
| 1 | Values for `conversations.status` and `messages.role` are not defined | **Decided (1.5):** status `active`, `pending_approval`, `escalated`, `resolved`, `closed` (§2); role `customer`, `assistant`, `agent`, `system` | 1.5 |
| 2 | How order-level verification is invoked and where it is stored before the `verifications` table (2.1). DESIGN.md §5.3 lists only `start_verification` / `confirm_verification` (one-time codes). `customers_ref.verification_state` is per customer, but proof should not carry over to a new conversation | **Decided (1.5):** a `verify_order(order_id, email)` identity tool, checked by code; verification stored per conversation and order in an `order_verifications` table. Built in 1.5 part B | 1.5 |
| 3 | How a human reaches a chat customer after escalation in Phase 1, and whether a conversation can return to the AI | **Decided (1.5):** human replies by email from the helpdesk; further chat messages are appended to the ticket (1.5 part B); the AI does not reply while escalated (1.5 part A). Live chat takeover from the console in 2.6. No handback to the AI in Phases 1–2 | 1.5, 2.6 |
| 4 | How ticket status flows back from the helpdesk | **Decided (2.4, 2.6):** polling every 15 minutes (2.4); a signed helpdesk webhook wakes the conversation's workflow, which reads the ticket (2.6) | 2.4, 2.6 |
| 5 | When a chat counts as resolved by the AI | **Moved to 2.4,** which brings durable timers; until then conversations stay `active` or become `escalated`. Proposed: customer confirms, or no reply within an idle timeout (30 minutes) after an answer with no open escalation; reopen window (24 hours). Both per-tenant config | 2.4 |
| 6 | Duplicate chat sends (network retry, double click) | **Decided (1.6):** the widget sends a client message id; a repeat gets `409` instead of a second reply. Built in 1.6 part A | 1.6 |
