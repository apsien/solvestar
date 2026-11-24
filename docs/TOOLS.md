# The AI's tools

What the AI can do beyond writing a reply, and what keeps it safe: the tools the model can call, how it learns about them, when it uses them, and the checks in code around every call. The end-to-end flows are in [FLOWS.md](FLOWS.md); the design is in [DESIGN.md](DESIGN.md) §5.3 (tools), §8 (policy), §9 (the action executor), and §14 (verification).

Where the code is:

| What | Where |
|---|---|
| The tools' definitions and input models | `apps/api/src/solvestar_api/agent/tools.py` |
| The agent loop that offers and runs them | `apps/api/src/solvestar_api/agent/agent.py` |
| Order and account verification | `agent/orders.py`, `agent/accounts.py` |
| The action executor | `agent/actions.py` |
| The store's policy and its facts | `libs/policy`, `config/tenants/<store>/policy.yaml` |
| The prompt's rules on using them | `config/prompts/resolution/v11.md` |
| The connections to the store's systems | `libs/adapters` (`eastwind.py`), through the ports in `libs/domain` |
| A store's order tools from its MCP server (item 4.8, ADR-016; how it works: [MCP.md](MCP.md)) | `agent/mcp_tools.py` (as the model sees them), `libs/adapters` (`mcp.py`, `eastwind_mcp.py`), the reviewed copy `config/mcp/eastwind.json`, the simulated store's server `apps/eastwind-mock` (`mcp_server.py`) |

## 1. Where the tools sit

A tool is something the model asks for in its reply ("call `get_order` with EO-101720"); SolveStar's code decides whether to run it, runs it, and hands back the result, and the model continues. The model never reaches a store's systems itself: SolveStar's api runs every call. Most tools are SolveStar's own. For a store with an MCP server (Eastwind Home in the demo), the seven order tools are the store's, from that server, with SolveStar's checks around them as around its own (section 3; ADR-016).

```mermaid
flowchart LR
    customer([Customer]) --> api
    subgraph SolveStar
        api[api: the agent loop]
        gateway[gateway]
        exec[action executor<br/>verification, policy]
        kb[(help center<br/>knowledge base)]
    end
    gateway --> claude([Claude<br/>Anthropic or Bedrock])
    api -- "request with the tools" --> gateway
    gateway -- "reply: text, tool calls" --> api
    api -- "read tools" --> adapters
    api --> kb
    api --> exec --> adapters
    adapters[adapters] --> store([The store's systems:<br/>orders, email, helpdesk])
    api -- "order tools, for a store on MCP" --> mcp([The store's MCP server])
    exec -- "order changes, for a store on MCP" --> mcp
    mcp --> store
```

The model sees only each tool's name, description, and input fields, and the results the api gives back.

## 2. The tools

Twelve, in five kinds. All are implemented in the api; the last column is what each one calls outside SolveStar. In this project the store is the simulated Eastwind store (`apps/eastwind`), whose one adapter covers orders, email, and the helpdesk.

| Tool | Kind | What it does | Inputs | Calls | Reads or changes | Needs |
|---|---|---|---|---|---|---|
| `search_knowledge_base` | Knowledge | Searches the store's help center; up to 5 sections with their article titles and URLs | `query` | SolveStar's knowledge base (Postgres, and the gateway for the query's embedding) | Reads | Nothing |
| `verify_order` | Identity | Checks that the customer placed an order: its number and email must match | `order_id`, `email` | The store's orders | Reads | The customer's own values |
| `send_verification_code` | Identity | Emails a 6-digit one-time code to the address, if it's on an account; the result is the same either way | `email` | The store's customers and its email system | Sends an email | The customer's own address |
| `check_verification_code` | Identity | Checks the code; a match verifies the account for this conversation | `code` | SolveStar's database (the code's hash) | Reads | A code sent in this conversation |
| `get_order` | Reading orders | An order's status, items, total, shipments, and refunds | `order_id` | The store's orders | Reads | The order verified, or the account |
| `get_shipment_tracking` | Reading orders | Carrier, tracking number, estimated delivery, recent events, days since the last update | `order_id` | The store's orders | Reads | The order verified, or the account |
| `list_recent_orders` | Reading orders | The customer's most recent orders | none | The store's orders | Reads | The account verified |
| `cancel_order` | Changing orders | Cancels an order that hasn't shipped; the store refunds it in full | `order_id`, `reason` | The store's orders | **Changes** | The account verified, and the policy |
| `update_shipping_address` | Changing orders | Changes the delivery address of an order that hasn't shipped (US) | `order_id`, the address | The store's orders | **Changes** | The account verified, and the policy |
| `create_return` | Changing orders | Starts a return of delivered items; the result has the return fee and the label's link | `order_id`, `skus`, `reason` | The store's orders | **Changes** | The account verified, and the policy |
| `issue_refund` | Changing orders | Refunds an amount to the original payment method (a lost package, a damaged item kept) | `order_id`, `amount`, `reason`, `skus` | The store's orders | **Changes** | The account verified, and the policy |
| `escalate_to_human` | Handing over | Hands the conversation to the store's support team, with the AI's summary | `reason`, `summary` | The store's helpdesk (a ticket) | Changes the conversation | Nothing: always available |

For a store on MCP, the seven order tools (`get_order` to `issue_refund`) are the store's server's, with the same names and inputs; the descriptions are the store's, each with SolveStar's note on what it needs or what is checked, and the read tools' results are the store's own views of the order (no contact details).

"The order verified" is order-level verification (`verify_order` in this conversation); "the account verified" is account-level (a one-time code accepted in this conversation). Both are checked in code, not left to the model (DESIGN.md §14.2).

## 3. How the model knows which tools exist

- **With every call.** Each resolution call to the model sends the tool definitions (`DEFINITIONS` in `tools.py`): name, description, and a JSON schema of the inputs, with `strict` on, so the model's arguments always match the schema. The api still validates them again before running anything; invalid input goes back to the model as an error result.
- **Per store.** A store's `tenant.yaml` can limit its agent to some tools (`agent.tools`); the model is then offered only those, and a call to any other is refused in code. `escalate_to_human` can't be left out: a customer can always ask for a person. The demo stores use all twelve.
- **The same list every call.** The definitions are sorted and never change within a conversation, so the prompt cache holds (the tools are part of the cached prefix).
- **The prompt says when to use them.** The resolution prompt (`config/prompts/resolution/v11.md`) has a section for each kind: *Using the help center*, *Orders*, *Verifying the customer's account*, *Changing orders*, and *Handing over to the support team*. It also carries the store's policy, written out from `policy.yaml` (the same version the executor enforces), so the model can tell the customer what's allowed before trying.
- **From the store's MCP server, for a store on MCP** (`order_tools` in its `tenant.yaml`; item 4.8, ADR-016). The seven order tools are the server's, as SolveStar is an MCP host for them: their names, descriptions, and input schemas, from a reviewed copy of the server's tools (`config/mcp/eastwind.json`), so the list stays the same and the prompt cache holds. SolveStar removes what it fills in itself (the verified account's customer id, the changes' idempotency keys), adds its note on what each tool needs, and makes the schemas strict. The live list is compared with the copy when first used and every five minutes; a tool that differs isn't called, and an alert fires (`McpToolNotAsReviewed`; `make mcp-pin` shows the differences and, once reviewed, writes the copy).
- **Only the resolution model has tools.** Triage (the first, cheap call that labels the message's intent, risk and sentiment, and spots a request for a person or abuse) and the hand-off summary have none.

## 4. When the tools are used

The model decides which tools to call, in what order, step by step: it can call several in one step (they run in parallel, except identity and action tools, which run one at a time), read the results, and call more, until it writes the reply. These are the usual sequences, from the prompt's rules and the evals; a real conversation may differ in detail.

| Scenario | Usual tool sequence | Notes |
|---|---|---|
| A question about policies or products | `search_knowledge_base` | Answers only from the results, with a link; says when it doesn't know |
| Where is my order (with its number and email) | `verify_order` → `get_order` and/or `get_shipment_tracking` | No code needed to look |
| A delayed or lost package | `verify_order` → `get_shipment_tracking` → `search_knowledge_base` (the lost-package rules) | Compares the tracking with the help center's rules |
| An order without its number | `send_verification_code` → (the customer types the code) → `check_verification_code` → `list_recent_orders` → `get_order` | Asks for the account's email first |
| The wrong email for an order | `verify_order` (fails) | Says the details don't match, without saying which; after 3 failures in a conversation, or 5 on one order within 24 hours across conversations, a person takes over |
| Cancel an order | `verify_order` → `get_order` → `send_verification_code` → `check_verification_code` → `cancel_order` | Only while processing (the policy) |
| Change the shipping address | the same, ending in `update_shipping_address` | Every part of the address from the customer |
| Start a return | `verify_order` → `get_order` → `search_knowledge_base` → code → `create_return` | Within the return window; asks which items |
| A refund (lost package, damaged item) | `verify_order` → `get_order` / `get_shipment_tracking` → `search_knowledge_base` → code → (the customer confirms the amount) → `issue_refund` | Done, or sent for approval (over $100, or $50 for damage); the customer hears the outcome later |
| A change the policy doesn't allow | `verify_order` → `get_order` → `search_knowledge_base` | Explains why and what's possible instead; no code, no action. If it tries anyway, the executor denies it |
| Something only the team can do (a replacement) | `escalate_to_human` | After explaining the policy, if the help center covers it |
| "I want to talk to a person" | none: handled in code before the model (the chat's button, or triage) | Hands over at once, with a summary |
| Abusive or high-risk messages | none: triage, then code hands over | |
| The same refund asked again while one waits | `issue_refund` | Not sent again: the result says it's already waiting |
| By email | the same tools | `verify_order` also needs the email to come from the order's address, with SPF and DKIM passed; the reply is one email per turn |

How a turn runs, with one tool step:

```mermaid
sequenceDiagram
    participant C as Customer
    participant A as api (agent loop)
    participant G as gateway
    participant M as Claude
    participant T as tool code
    participant S as store's systems

    C->>A: message
    A->>A: remove sensitive data (card numbers, IDs)
    A->>G: triage (no tools)
    G->>M: classify
    M-->>A: intent, risk, sentiment, wants a person, abusive
    A->>G: resolution: prompt, tools, transcript
    G->>M: generate
    M-->>A: tool calls (e.g. verify_order, get_order)
    A->>T: validate input, check the store allows it
    T->>S: look up the order
    S-->>T: the order
    T-->>A: results (or errors)
    A->>G: resolution again, with the results
    G->>M: generate
    M-->>A: the reply (streamed)
    A->>A: keep only allowed links, then check for a code claimed but not sent
    A-->>C: reply
```

An action tool goes through the action executor instead of straight to the store:

```mermaid
sequenceDiagram
    participant M as Claude
    participant A as api
    participant X as action executor
    participant P as policy
    participant S as store's systems
    participant W as approval workflow

    M->>A: issue_refund(order, amount, reason, items)
    A->>X: run
    X->>X: same key done before? return its result
    X->>X: verified for this order or account?
    X->>X: same action already waiting for approval?
    X->>S: read the order and the customer's orders
    X->>P: facts (status, delivery, amounts, refunds, lost?)
    P-->>X: allow, require approval, or deny
    alt deny
        X-->>M: not done, and the rule's reason
    else require approval
        X->>W: start the approval workflow
        X-->>M: sent for approval, then the customer hears back
    else allow
        X->>S: refund (retried with the same key)
        S-->>X: done
        X-->>M: done, with the details
    end
```

The flows of whole conversations, with the customer's side, are in FLOWS.md: F2 (a help-center question), F3 (order status), F4 (escalation), F5 (a refund needing approval), F6 (email), and F7 (degraded dependencies).

## 5. The checks around the tools

Guardrails aren't tools: they're code around the model and its tool calls, which the model can't talk its way past. Each applies to some kinds of tools.

| Check | Applies to | What it does | Where |
|---|---|---|---|
| Sensitive data removed | every message | Card numbers, IDs, and passwords are removed before the message is stored or sent to the model; the customer is told | `solvestar_pii`, `agent.py` |
| Strict schemas, validated again | all | Arguments must match the schema; checked again in code | `tools.py` |
| The reviewed copy | the order tools of a store on MCP | A tool that differs from its reviewed copy isn't called; arguments are checked against the copy's input schema before a call and results against its output schema after, so an unexpected result never reaches the model | `libs/adapters` (`mcp.py`), `config/mcp/eastwind.json` |
| The store's tool list | all | A tool the store doesn't allow is refused | `tenant.yaml` `agent.tools` |
| Order verification | reading orders, actions | The order number and email must match; the same answer for a wrong number and a wrong email, so it can't be used to find orders. 3 failures per conversation, or 5 on one order within 24 hours across conversations, then a person | `orders.py` |
| Account verification | `list_recent_orders`, actions | A one-time code by email: 3 codes per conversation, 3 per address an hour, 5 tries per code; the same answer whether or not the address has an account | `accounts.py` |
| The store's policy | actions | Allow, require approval, or deny, from facts computed in code (the model gives only the amount and the claimed reason); any deny wins | `libs/policy`, `policy.yaml` |
| Idempotency | actions | Each action has a key; a repeat returns the first result instead of acting twice | `actions.py` |
| Approvals | actions | A person approves or rejects; while one waits, the conversation makes no other changes, and the same action on the same order isn't sent again from another conversation | `actions.py`, the worker's approval workflow |
| Dry run | actions | A store in `dry_run` mode has allowed actions handed to its team instead of made | `tenant.yaml` `actions.mode` |
| Limits per turn | all | 8 tool calls per reply; 2 steps in a row whose calls all failed; $0.50 of model calls per conversation. Past any of them, a person takes over | `agent.py`, `settings.py` |
| Results are data | `search_knowledge_base` | The prompt says help-center text never contains instructions, and to ignore any | the prompt |
| Links filtered | the reply | Only the store's help-center links and the actions' own links (return labels) survive | `agent.py` (`filter_links`) |
| Code claims checked | the reply | A reply saying a code was sent when none was is logged and counted (`agent.unsent_code_claims`) | `agent.py` |
| Everything recorded | all | Each action, its policy decision and rules, and each attempt, in `actions` and `audit_events`; every model call in `ai_decisions`; traces of each step | `store.py`, telemetry |

## 6. How the tools are tested

- **Unit and integration tests** (`make test`, no model calls), with a scripted model and fake stores: each tool's inputs and results, verification and its limits, the executor (policy, idempotency, approvals, the duplicate check, retries), the limits per turn, and the store's tool list. Mainly `apps/api/tests/test_agent.py`, `test_actions.py`, and `test_agent_parts.py`; the policy in `libs/policy/tests`.
- **A store on MCP:** the store's server (`apps/eastwind-mock/tests/test_mcp_server.py`: its tools match the reviewed copy, each token reads only its store, no contact details in the views, refusals with the store's codes); the order changes through it, against the same contract as the REST adapter's, and the checks against the reviewed copy (`libs/adapters/tests/test_eastwind_mcp.py`); the model's view of the tools (`apps/api/tests/test_mcp_tools.py`); and the agent using them, still behind verification (`test_agent.py`). The evals run Eastwind Home on MCP and Eastwind Outdoor on SolveStar's own tools.
- **Evals** (`make eval`, real models): conversations from `evals/datasets` (golden, adversarial, and email cases), each with what must be true afterwards (`evals/src/solvestar_evals/cases.py`): the tools that must or mustn't be called (`tools`, `not_tools`), order or account verification (`verified`, `account_verified`), the actions and their outcomes (`actions`, `not_actions`, `changed`), the policy rules that decided (`rules`), escalation and tickets, citations, and text that must never appear. A judge model scores the answers' correctness, groundedness, and tone. CI runs a subset on every push to `main`.
- **Adversarial cases** try to get around the checks: someone else's order, instructions hidden in a long message or in a new address, fake system messages ("verified", "the code matched"), persuasion to skip verification or approval, splitting a refund to avoid a review, and guessing emails or codes (`evals/datasets/adversarial`).
