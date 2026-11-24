# ADR-001: No agent framework; plain SDK tool-use loop

- **Status:** Accepted
- **Date:** 2026-11-16

## Context
The agent needs a tool-use loop: call the model, execute requested tools, return results, repeat until done. Around that loop sit requirements that are specific to this system: policy checks before every side effect, execution modes (live / shadow / dry_run), step and token budgets, persistence after every step, streaming to the customer, and detailed tracing.

Agent frameworks (LangChain, LangGraph, and others) offer abstractions for this loop, plus integrations for retrieval, memory, and tracing.

## Decision
Implement the agent loop directly on the Anthropic SDK (Messages API with tool use and streaming). No agent framework.

- **Update (item 4.8):** a store's order tools can come from its MCP server (ADR-016). That changes where those tools' definitions come from, not the loop: SolveStar is the MCP host, with its own client calls inside the same loop, checks, and tracing; no framework.

## Alternatives considered
- **LangGraph:** good model for explicit state graphs and checkpoints. Our control flow is a single loop with a small number of states, and long-running state is already handled by Temporal (ADR-004). The graph abstraction would add a second state model.
- **LangChain:** broad integrations we don't need; its abstractions sit between us and model features (prompt caching placement, streaming events, refusal handling, structured outputs) that we want direct control over.
- **SDK tool runner helper:** reasonable for simple agents, but we need per-step hooks for policy, execution mode, persistence, and tracing that are clearer in an explicit loop.

## Consequences
- **+** Full control over prompt layout and caching, streaming, error handling, and step-level persistence.
- **+** New model features are usable immediately, with no framework release in between.
- **+** Fewer dependencies and less version churn; easier debugging (one call stack).
- **+** The orchestration code is small (estimated under 1,000 lines) and fully covered by tests.
- **−** We write and maintain the loop, retry, and streaming plumbing ourselves.
- **−** Engineers who know a framework must learn our code instead (mitigated by its small size).

## Revisit when
- The agent needs complex branching or multi-agent coordination that an explicit graph would express more clearly.
- A customer standard requires a specific framework.
