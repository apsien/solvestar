# ADR-012: Server-Sent Events for chat streaming

- **Status:** Proposed
- **Date:** 2026-11-16

## Context
Chat replies must stream token by token so the first words appear in under ~1.5 seconds. The client sends a message and receives a stream of events (text deltas, tool status, citations, done). Customer environments often include load balancers, proxies, and firewalls.

## Decision
Use **HTTP POST** to send a message and **Server-Sent Events (SSE)** to stream the response. Reconnection resumes from the last event id where possible.

**As built (1.6):** reconnection does not resume the stream. A turn runs to the end even if the browser disconnects, and the widget reloads the conversation from `GET /chat/conversations/<ref>/messages`; no event ids are stored.

**As built (2.6):** replies from a person who took over the chat don't use a separate SSE subscription: while the conversation is with the support team, the widget checks the same history endpoint every 5 seconds. It needs nothing kept open through proxies, and a few seconds is normal in a chat with a person. A stream can replace it if that delay matters.

## Alternatives considered
- **WebSockets:** bidirectional and flexible, but requires upgrade handling through proxies and load balancers, sticky connections, and custom reconnection logic. Our traffic is request/response with a streamed reply; we don't need server-initiated messages outside a turn (except for approvals and human replies, which can use a separate SSE subscription).
- **Long polling:** simple, but higher latency and more requests.

## Consequences
- **+** Plain HTTP: works through ALBs, CDNs, and corporate proxies with standard configuration.
- **+** Simple server implementation in FastAPI; easy to test.
- **+** Built-in browser reconnection semantics.
- **−** One-directional per connection; client-to-server messages are separate requests.
- **−** Browser connection limits per domain under HTTP/1.1 (not an issue with HTTP/2).

## Revisit when
- Voice or real-time co-browsing features need low-latency bidirectional streams.
