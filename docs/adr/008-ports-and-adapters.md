# ADR-008: Ports and adapters for customer systems

- **Status:** Accepted
- **Date:** 2026-11-16

## Context
Every customer has different systems of record: order management, customer database, helpdesk, email. Their schemas and APIs differ. The demo uses synthetic systems. Customer onboarding must not require changes to the core agent, policies, or workflows.

## Decision
Use a **ports-and-adapters** (hexagonal) architecture:
- The core depends only on internal interfaces (ports): `OrderService`, `CustomerService`, `HelpdeskService`, `EmailSender`, and so on, using our own domain models.
- **Adapters** implement the ports for a specific system: synthetic (demo/tests), Shopify, a customer's REST API, etc.
- Our own database schema (conversations, actions, audit, KB) is separate from customer systems and is deployed unchanged into each customer environment.
- Every adapter must pass a shared **contract test suite** (including idempotency for write operations).

## Alternatives considered
- **Direct integration in core code:** fastest for one customer, but every new customer becomes a fork.
- **Adopting the customer's schema:** couples our core to one customer's data model.
- **Direct database access to customer systems:** brittle, bypasses their business logic, and rarely approved by customer IT.

## Consequences
- **+** Customer onboarding = configuration + content + adapters; core unchanged.
- **+** Synthetic adapters let development and demos proceed with no customer systems.
- **+** Contract tests make adapter quality measurable.
- **−** Mapping layers to write and maintain per customer.
- **−** Domain models must be general enough for many customers without becoming vague.

## Revisit when
- Repeated customer needs reveal gaps in the port interfaces (extend the ports, not the core logic).
