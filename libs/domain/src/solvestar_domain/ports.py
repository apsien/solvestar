"""Ports: the interfaces SolveStar's core uses to reach customer systems (ADR-008).

Each adapter is configured for one tenant's systems, so methods take no tenant argument.
Lookups return None when the record does not exist; adapters raise UpstreamError when
the customer system cannot answer.
"""

from datetime import datetime
from typing import Protocol

from solvestar_domain.models import Article, Customer, Order, Product


class CustomerService(Protocol):
    async def get_customer(self, customer_id: str) -> Customer | None: ...

    async def find_customer_by_email(self, email: str) -> Customer | None: ...


class OrderService(Protocol):
    async def get_order(self, order_id: str) -> Order | None: ...

    async def list_orders(self, customer_id: str, limit: int = 10) -> list[Order]:
        """Most recent first."""
        ...


class ProductService(Protocol):
    async def get_product(self, sku: str) -> Product | None: ...


class HelpCenter(Protocol):
    async def list_articles(self) -> list[Article]:
        """Every published article."""
        ...


class HelpdeskService(Protocol):
    """The customer's helpdesk, the system of record for support cases (DESIGN.md §3.1)."""

    async def create_ticket(
        self,
        subject: str,
        body: str,
        tags: list[str],
        requester_email: str | None,
        idempotency_key: str,
    ) -> str:
        """Creates a ticket and returns its id. Repeating a call with the same idempotency
        key returns the same ticket rather than creating another."""
        ...

    async def add_comment(self, ticket_id: str, body: str, author: str) -> None: ...


class NotificationService(Protocol):
    """The customer's own messaging to its customers, such as its transactional email
    service. SolveStar asks for a message to be delivered to a customer; the customer's
    system picks the address on file, renders its own template, and sends it."""

    async def send_verification_code(
        self, customer_id: str, code: str, expires_at: datetime
    ) -> None: ...
