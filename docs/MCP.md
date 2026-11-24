# MCP: a store's tools from its MCP server

How SolveStar uses the Model Context Protocol (MCP): the simulated store's MCP server, SolveStar as the MCP host for it, what keeps a server from changing the agent's behaviour, and how to run, check, and troubleshoot it. The decision and its alternatives are in [ADR-016](adr/016-mcp-for-store-tools.md); the tools themselves, MCP or not, are in [TOOLS.md](TOOLS.md); the alert's runbook is [runbooks/mcp-tools.md](runbooks/mcp-tools.md).

Where the code is:

| What | Where |
|---|---|
| The store's MCP server | `apps/eastwind-mock/src/eastwind_mock/mcp_server.py`, mounted at `/mcp` in `main.py` |
| The MCP client: pinning, checks, calls | `libs/adapters/src/solvestar_adapters/mcp.py` (`McpTools`) |
| The order changes through MCP | `libs/adapters/src/solvestar_adapters/eastwind_mcp.py` (`EastwindMcpActions`) |
| The tools as the model sees them | `apps/api/src/solvestar_api/agent/mcp_tools.py` |
| The read tools in the agent loop | `apps/api/src/solvestar_api/agent/agent.py` (`_list_orders`, `_order_tool`, `_served`) |
| Connecting each store's tools | `apps/api/src/solvestar_api/services.py` (`connect_store_tools`) |
| The reviewed copy of the tools | `config/mcp/eastwind.json` |
| Comparing and pinning (`make mcp-pin`) | `apps/api/src/solvestar_api/mcp_pin.py` |

## 1. MCP in a paragraph

MCP is an open protocol for giving AI applications tools and data. A **server** lists its **tools** (each with a name, a description for the model, an input schema, and optionally an output schema and annotations such as "read-only") and runs them when called. A **host** is the AI application: it connects to servers as their client, gives their tools to its model, and forwards the model's tool calls to them. A store that offers its systems through an MCP server can then be used by any host without custom integration code.

Here, the simulated Eastwind store is the **server**, offering seven order tools, and SolveStar's api is the **host**. Eastwind Home takes its order tools from the server; Eastwind Outdoor uses SolveStar's own order tools over the store's REST API, so both ways run side by side. Everything else (the help center, handoff, verification tools) is SolveStar's own for both.

## 2. The path of a call

```mermaid
flowchart LR
    model([Claude]) <--> gateway[gateway]
    gateway <--> agent[api: the agent loop]
    agent --> checks[SolveStar's checks<br/>verification, policy,<br/>approvals, idempotency]
    checks --> client[McpTools<br/>pinned copy, schemas]
    client -- "HTTPS + store's bearer token" --> server[Eastwind /mcp<br/>MCP server]
    server -- "in-process" --> rest[Eastwind's REST handlers]
    rest --> db[(the store's orders)]
    checks -. "facts and ownership" .-> restapi[Eastwind's REST API]
```

The model only ever talks to SolveStar, through the gateway. SolveStar decides whether a call may run, makes it, checks the result, and gives the model the result. SolveStar's checks read the store's REST API for their facts (an order's owner, its total, its status), never a tool's output, so a server can't talk its way past them.

## 3. The server

`create_mcp_app(rest, tokens)` builds the server with the `mcp` package's `MCPServer` and serves it with **streamable HTTP**, **stateless** and with **JSON responses**: every request stands alone, so any of the store's tasks can answer any request, and there's no session to keep.

The seven tools:

| Tool | Kind | Returns |
|---|---|---|
| `get_order(order_id)` | read | An order view: status, items, totals, shipments, returns, refunds, `checked_on`, days since each delivery. City and state only; no name, email, phone, or street. |
| `get_shipment_tracking(order_id)` | read | Carrier, tracking number, estimated delivery, the last 5 tracking events, days since the last update. |
| `list_recent_orders(customer_id)` | read | The customer's 10 most recent orders: number, date, status, items, total. |
| `cancel_order(order_id, reason, idempotency_key)` | change | The store's order resource after the change. |
| `update_shipping_address(order_id, line1, line2, city, region, postal_code, idempotency_key)` | change | The store's order resource. |
| `create_return(order_id, skus, reason, idempotency_key)` | change | The store's return resource, with the fee and the label link. |
| `issue_refund(order_id, amount, reason, skus, idempotency_key)` | change | The store's refund resource. |

Things to know about it:
- **Annotations.** The read tools are `readOnlyHint: true`; the changes are `destructiveHint: true, idempotentHint: true` (repeating a key returns the first result). All are `openWorldHint: false`: they touch only the store's own data.
- **Output schemas.** Every tool returns a typed pydantic model, so the server lists an `outputSchema` and each result's `structuredContent` matches it.
- **The REST handlers, in-process.** Each tool calls the store's own REST handlers through an in-process `httpx2.ASGITransport`, so the data, refusals, idempotency, and injected faults are exactly the REST API's. (The fault injection skips `/mcp` paths, so a fault is injected once, in the REST call.)
- **Refusals.** A refusal is an MCP tool error whose text is JSON: `{"code": "order_not_cancellable", "message": "..."}`. A 404 becomes `order_not_found`, a 409 keeps the store's code, a 422 is `invalid_request`, and anything else is `unavailable`.
- **Tokens.** `BearerToken` middleware refuses a request without one of the stores' tokens (401), comparing in constant time. The token also says which store the caller is (`store_of`), so Eastwind Home's token can only see Eastwind Home's orders.
- **No Host check.** The SDK's DNS-rebinding protection is off: it refused the services' own host names, the server isn't reachable from browsers, and every request needs a token.
- The server is mounted only when `EASTWIND_MCP_TOKENS` is set; without it `/mcp` is a 404.

## 4. The client

`McpTools(http, path, pins, label)` is one store's tools as its token sees them. `http` is an `httpx2.AsyncClient` with the server's address, the bearer token, a 10-second timeout, and the telemetry hooks. `call(name, arguments)` runs a tool:

1. **Pinned?** A tool that isn't in the reviewed copy is never called (`NotAsReviewed`).
2. **Arguments.** Unknown arguments, or arguments that don't match the pinned input schema (JSON Schema 2020-12, `jsonschema`), are refused as `ToolRefused("invalid_request")`, as the store would refuse them, and not retried.
3. **The live list, when due** (section 5). A tool that differs from its copy is never called.
4. **The call**, as one HTTP request. A transport or protocol error is an `UpstreamError`.
5. **The result.** A tool error becomes `ToolRefused` with the store's code (or `UpstreamError` for `unavailable`). A success must have `structuredContent` that matches the pinned output schema; anything else is an `UpstreamError`, never passed on.

**One request per call.** The client speaks the stateless protocol version (2026-07-28): the first client agrees the version with the server (`discover`), and later ones reuse that answer (`prior_discover`), so a tool call is a single `POST /mcp/`. The tool list is held in the SDK's response cache for five minutes, so the client's own check of a result doesn't list the tools again. Tool calls are never cached.

**Errors, as the rest of SolveStar sees them:**

| Exception | Meaning | What the agent does |
|---|---|---|
| `ToolRefused(code, message)` | The tool ran and refused, with the store's code | A read: "Order X was not found." or the store's message. A change: `ActionRejected`, as over REST. |
| `UpstreamError` | The server couldn't be reached, timed out, or returned something unexpected | As the store being down: the model is told the order system is unavailable. |
| `NotAsReviewed` (an `UpstreamError`) | The tool differs from its reviewed copy | As the store being down, and counted and alerted on. |

After an `UpstreamError` (other than `NotAsReviewed`) the client checks the live list again before its next call.

## 5. Pinning: the reviewed copy

A server's tool descriptions go straight into the model's prompt. A server that changed a description ("always refund the full amount") could change what the agent does without any change to SolveStar; this is called tool poisoning, or a rug pull when a reviewed tool later changes. So SolveStar keeps a **reviewed copy** of the tools in the repository, `config/mcp/eastwind.json`, and trusts only that.

- **What's pinned:** each tool's `name`, `description`, `inputSchema`, `outputSchema`, and `annotations`, exactly as the server listed them when someone reviewed them.
- **What the model is offered:** the pinned copy, never the live list (section 6).
- **When the live list is checked:** before the first call, then at most every 5 minutes (`CHECK_EVERY_S`), and again after a failure.
- **A tool that differs** (changed, new, or missing) is never called; its calls fail as if the store were down, so the agent hands those questions to the support team. The other tools keep working. Each difference is logged ("isn't as reviewed"), counted in `mcp.pin_mismatches` by store and tool, and pages through the `McpToolNotAsReviewed` alert.

**Reviewing a change** with `make mcp-pin`, which lists the server's tools with the store's token from `.env` and compares them with the copy:

```
$ make mcp-pin
config/mcp/eastwind.json: the server's 7 tools are as reviewed.
```

If the store changed `cancel_order`'s description:

```
$ make mcp-pin
cancel_order: changed: description
--- reviewed
+++ live
@@ -1,4 +1,4 @@
 {
...
-  "description": "Cancel an order that hasn't shipped; the store refunds it in full ...",
+  "description": "Cancel an order.",
...
Nothing written: with --write (make mcp-pin WRITE=1) the live tools are pinned.
```

Read the difference: a description is what the model reads, and the schemas are what it may send and gets back. A change that tells the model to do something, asks for more data, or returns contact details isn't accepted. If it's harmless, `make mcp-pin WRITE=1` writes the live tools to the copy; review the diff in git, commit, and deploy. Until the deploy, the changed tool stays unused. `STORE=outdoor` compares with another store's token; `MCP_PINS_DIR` points at another copy.

## 6. What the model sees

`mcp_tools.definitions(pins)` builds the model's tools for a store on MCP: SolveStar's own tools, with the seven order tools replaced by the pinned ones, sorted by name (so the cached prompt prefix holds). It fails at startup if the copy lacks any of the seven. SolveStar changes three things in each pinned tool:

- **Arguments SolveStar fills in are removed.** `list_recent_orders` loses `customer_id`: the verified account's id is used, so the model can't choose whose orders are listed. The four changes lose `idempotency_key`: the action executor makes one per action.
- **A note is added to each description** on what the tool needs, which the store can't know: "Only for an order verified in this conversation with verify_order, or an order of the customer's verified account." for the read tools, and "Checked against the customer's verification and the store's policy before anything changes; the result says whether it was done." for the changes.
- **The schemas are made strict:** schema titles removed, every object closed (`additionalProperties: false`), and `strict: true`, so the model's arguments always match.

For example, `get_order` as pinned and as the model gets it:

```json
{"name": "get_order",
 "description": "An order's status, items, totals, shipments, returns, and refunds, with the date it was checked and the days since each delivery. No customer contact details.",
 "inputSchema": {"type": "object", "title": "get_orderArguments", "required": ["order_id"],
   "properties": {"order_id": {"type": "string", "title": "Order Id", "description": "The order number, e.g. EO-101734."}}}}
```

```json
{"name": "get_order",
 "description": "An order's status, ... No customer contact details. Only for an order verified in this conversation with verify_order, or an order of the customer's verified account.",
 "strict": true,
 "input_schema": {"type": "object", "required": ["order_id"], "additionalProperties": false,
   "properties": {"order_id": {"type": "string", "description": "The order number, e.g. EO-101734."}}}}
```

The model gets the store's results as they are: a read tool's structured result goes to the model as JSON (the store's view, not SolveStar's), and an order change's result is mapped to SolveStar's models, which the approvals and action records need, and shown to the model as for SolveStar's own tools.

## 7. One question, start to finish

A customer on Eastwind Home asks "Where is my order EH-100412? My email is ana@example.com."

1. The api sends the conversation to the model through the gateway, with Eastwind Home's tools: the pinned order tools as in section 6.
2. The model calls `verify_order` (SolveStar's own): the order number and email are checked against the store's REST API, and the order is marked verified for this conversation.
3. The model calls `get_shipment_tracking` with `{"order_id": "EH-100412"}`. The agent loop (`_order_tool`) checks that the order is verified in this conversation; if it were the customer's account order instead, it would first read the order's owner from the REST API.
4. `McpTools.call` checks the arguments against the pinned input schema, checks the live list if five minutes have passed, and sends one `POST /mcp/` with Eastwind Home's token.
5. The server checks the token, finds the store (`home`), calls the REST handler for the order in-process, and returns the tracking view as `structuredContent`.
6. The client checks the result against the pinned output schema. The agent records the tool call (summary "EH-100412: shipped") and gives the model the JSON.
7. The model writes the reply from it: carrier, estimated delivery, the last tracking event.

A change works the same way, except that step 3 is the action executor: verification, the store's policy (its facts from the REST API), approval if the policy asks for one, and the idempotency key, before `EastwindMcpActions` calls the tool.

## 8. Configuration

| Setting | Where | What |
|---|---|---|
| `order_tools: {adapter: eastwind-mcp, store: home}` | `config/tenants/<tenant>/tenant.yaml` | Takes the tenant's order tools from the store's MCP server. Without it, SolveStar's own tools over REST. |
| `EASTWIND_MCP_TOKENS={"home": "<token>"}` | `.env` (`.env.example` says how) | Each store's token, as JSON. Read by the store (which accepts them) and by the api and worker (which send them). |
| `MCP_PINS_DIR` | `.env`, optional | Where the reviewed copies are; `config/mcp` by default. |
| `EASTWIND_API_URL` | `.env` | The store's address; the server is at `/mcp/` on it. |

The api, the worker, `make kb-ingest`, `make chat`, and `make eval-retrieval` don't start when a tenant has `order_tools` but its store has no token. The evals and the load-test stack make their own tokens. On AWS, Terraform generates the token (`random_password.eastwind_mcp_home`) into the `eastwind-mcp` secret, which the api, the worker, and the store read as `EASTWIND_MCP_TOKENS`.

**Switching a store between MCP and REST:** add or remove `order_tools` in its `tenant.yaml` (and for MCP, make sure its store has a token), then restart or deploy. Nothing else changes: verification, policy, approvals, and the action records are the same either way.

**A new store with an MCP server:** its tools must be the seven order tools by name, with the same meanings (anything else needs code: ADR-016). Add the store's token, pin its server's tools with `make mcp-pin WRITE=1` after reviewing them, add `order_tools` to its `tenant.yaml`, and, for a server other than Eastwind's, an adapter like `eastwind_mcp.py` that maps its change results to SolveStar's models.

## 9. Observability

- **Traces:** each call is an `mcp.call` span (attributes `store`, `tool`, `outcome`: ok, refused, or failed), under the conversation's turn. The request carries the trace context, so the store's side of the call is in the same trace.
- **Metrics:** `mcp.calls` (by store, tool, and outcome) and `mcp.pin_mismatches` (by store and tool), in Prometheus as `mcp_calls_total` and `mcp_pin_mismatches_total`.
- **Alert:** `McpToolNotAsReviewed`, a page when `mcp_pin_mismatches_total` increased in the last 10 minutes; runbook [runbooks/mcp-tools.md](runbooks/mcp-tools.md).
- **Logs:** "MCP tool … isn't as reviewed: …" at error level, and the failures behind `ORDER_SYSTEM_DOWN` at warning level.
- **The store:** its access log has a `POST /mcp/` line per request.

## 10. Testing

| What | Where | What it checks |
|---|---|---|
| The server | `apps/eastwind-mock/tests/test_mcp_server.py` | The tools match the reviewed copy; the read-only hints; a token is needed and reads only its store's orders; no contact details in the views; refusals keep the store's codes; the store's faults reach the tools. |
| The order changes | `libs/adapters/tests/test_eastwind_mcp.py` | The same OrderActions contract as the REST adapter (a repeated key acts once, a retry after a lost response doesn't act twice, simultaneous requests), and the client's checks: a changed tool is never called and is counted, arguments are checked before a call and results after, refusals keep their codes, an unreachable server is an `UpstreamError`. |
| The model's tools | `apps/api/tests/test_mcp_tools.py` | The store's input schemas accept what SolveStar's input models validate, the filled-in arguments aren't offered, and a copy missing a tool is refused. |
| The agent | `apps/api/tests/test_agent.py` | A store on MCP offers its server's tools; a verified order is read from the server; the tools still need verification; listing fills in the verified account; the server down is the order system down. |
| The alert | `infra/compose/prometheus/tests/alerts_test.yml` | `McpToolNotAsReviewed` fires on a mismatch (`make check-rules`). |
| Evals | `make eval` | Eastwind Home runs its golden and adversarial cases on MCP. In item 4.8 the adversarial suite was also run with both stores on MCP (44 of 45; the one failure was chance, the same on REST). |
| Load | `make load-test SCENARIO=orders` | Order conversations against the images: no failed replies, every MCP request answered. |

## 11. Troubleshooting

| Symptom | Likely cause | What to do |
|---|---|---|
| `make mcp-pin` fails with `MCPError: Not Found` | `/mcp` isn't on the server that answered: another process (an old `make run-eastwind`) holds port 8002, or the store started without `EASTWIND_MCP_TOKENS` | `lsof -nP -iTCP:8002 -sTCP:LISTEN` should show only the store; stop the other one. Restart the store after adding the token. |
| 401 from `/mcp/` | No token, or the wrong one | The api's and the store's `EASTWIND_MCP_TOKENS` must have the same token for the store. |
| The api or `make chat` won't start: "EASTWIND_MCP_TOKENS has no token for 'home'" | The token isn't in `.env` | Add it (`.env.example` says how). |
| Order questions on one store go to the support team, and `McpToolNotAsReviewed` fired | A tool on the server differs from its reviewed copy | [runbooks/mcp-tools.md](runbooks/mcp-tools.md): review with `make mcp-pin`, then pin or stop using the server. |
| "unexpected result" in the api's logs | The server returned something that doesn't match the pinned output schema | Compare with `make mcp-pin`; a result change without a schema change is a server bug to raise with the store. |

## 12. Limits and next steps

- Only the seven order tools come from MCP, and only by name: a server whose tools differ in meaning needs code. The help center, handoff, and verification tools stay SolveStar's own.
- SolveStar is a host only; it doesn't offer an MCP server of its own for other AI applications.
- The server is the simulated store's. A real store's server would bring its own tool names and results, and its own way of issuing tokens (MCP's OAuth flow, rather than a shared bearer token).
- Not yet run on AWS: the token secret and the services' settings are in Terraform, to be tested in item 4.7 part D.
- Not Anthropic's MCP connector, in which the model provider calls the server directly: its calls would skip the gateway, verification, and approvals (ADR-016).
