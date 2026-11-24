# ADR-016: A store's order tools from its MCP server, pinned and checked

- **Status:** Accepted
- **Date:** 2026-11-24

## Context
Stores increasingly offer their systems to AI agents through MCP (Model Context Protocol) servers: the server lists its tools (names, descriptions, input and output schemas), an AI application connects as the MCP host, gives those tools to its model, and forwards the model's calls. SolveStar reaches a store's systems through adapters (ADR-008) and gives the model its own tool definitions (`agent/tools.py`), with verification, policy, approvals, and idempotency in code around every call (ADR-005, ADR-009, ADR-014).

Taking tools from a server changes what is trusted. The server's descriptions go into the model's prompt, so a server can change what the model does without a change to SolveStar ("tool poisoning", or a "rug pull" when a reviewed tool later changes); its results go to the model too. And an agent that can refund money can't let a server decide what is checked before a call.

## Decision
A store can give its agent the store's MCP tools for orders (`order_tools` in its `tenant.yaml`; item 4.8). SolveStar is a standard MCP host for them, with these safeguards:

- **Pinned tools.** A reviewed copy of the server's tools (name, description, input and output schemas, annotations) is kept in the repository (`config/mcp/<server>.json`). The model is offered the reviewed copy; the live list is compared with it when first used and every five minutes, and a tool that differs, or isn't in the copy, is never called (its calls fail as if the store were down), logged, counted, and alerted on (`McpToolNotAsReviewed`). `make mcp-pin` shows the differences and writes the copy once someone has reviewed them.
- **SolveStar's checks first.** Only the seven order tools SolveStar knows can come from a server, by name, and each goes through the same input models and checks as SolveStar's own: verification, the store's tool list, and for changes the action executor (policy, approvals, dry run, idempotency). The policy's facts and the verification checks read the store's own API, never a tool's output.
- **What SolveStar fills in isn't the model's.** The verified account's customer id and the changes' idempotency keys are removed from what the model sees and supplied by SolveStar.
- **Results checked.** Arguments are checked against the pinned input schema before a call and results against the pinned output schema after; a result that doesn't match is an error, never passed on.
- **Authenticated.** Each store has its own bearer token for its server, which also says which store the caller is.
- **Not Anthropic's MCP connector,** in which the model provider calls the server directly: its calls would skip the gateway (ADR-002), verification, and approvals.

## Alternatives considered
- **MCP as a transport only:** SolveStar's own tool definitions, with the adapter calling the store over MCP instead of REST. Safe, but MCP then adds little over REST and isn't used as intended: nothing comes from the server.
- **The server's tools taken as they are, at run time:** what most MCP hosts do. A server could change the model's instructions or the data it returns unreviewed, and add tools the checks don't know.
- **The model provider's MCP connector:** the least code, but the calls bypass every check SolveStar makes.

## Consequences
- **+** A store's own tools, descriptions, and views reach the model in the standard way; a new store with an MCP server needs a reviewed copy and a token, not new tool code.
- **+** A changed server can't change the agent's behaviour unreviewed, and every call is checked by SolveStar as before.
- **−** A store's change to its tools takes a review and a deploy before the agent uses it; until then the changed tool is unused.
- **−** The seven order tools are fixed by name: a server whose tools differ in meaning needs code, not just a copy.

## Revisit when
- A store's server offers tools beyond orders worth giving the agent, or tools whose checks SolveStar can't express by name.
- MCP standardizes signed tool definitions, which could replace the reviewed copy.
