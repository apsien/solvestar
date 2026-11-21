"""Ports: the interfaces SolveStar's core uses to reach customer systems (ADR-008).

Each adapter is configured for one tenant's systems, so methods take no tenant argument.
Lookups return None when the record does not exist; adapters raise UpstreamError when
the customer system cannot answer.
"""

from datetime import datetime
from email.message import EmailMessage
from typing import Protocol

from solvestar_domain.models import (
    Address,
    Article,
    Customer,
    Money,
    Order,
    Product,
    Refund,
    Return,
    Ticket,
)


class CustomerService(Protocol):
    async def get_customer(self, customer_id: str) -> Customer | None: ...

    async def find_customer_by_email(self, email: str) -> Customer | None: ...


class OrderService(Protocol):
    async def get_order(self, order_id: str) -> Order | None: ...

    async def list_orders(self, customer_id: str, limit: int = 10) -> list[Order]:
        """Most recent first."""
        ...


class OrderActions(Protocol):
    """Changes to orders in the customer's commerce system. Each call carries an idempotency
    key: repeating a call with the same key returns the first call's result without acting
    again. Raises ActionRejected when the system refuses (the order has shipped, the items
    weren't delivered, more than is left to refund), and UpstreamError when it can't answer;
    after an UpstreamError the action may or may not have happened, so callers retry with
    the same key."""

    async def cancel_order(self, order_id: str, reason: str, idempotency_key: str) -> Order:
        """Cancels a processing order and refunds it in full."""
        ...

    async def update_shipping_address(
        self, order_id: str, address: Address, idempotency_key: str
    ) -> Order:
        """Changes where a processing order ships."""
        ...

    async def create_return(
        self, order_id: str, skus: list[str], reason: str, idempotency_key: str
    ) -> Return:
        """Starts a return of delivered items. `reason`: damaged, defective, wrong_item,
        changed_mind, or other."""
        ...

    async def issue_refund(
        self, order_id: str, amount: Money, reason: str, idempotency_key: str
    ) -> Refund: ...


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

    async def get_ticket(self, ticket_id: str) -> Ticket | None: ...

    async def set_status(self, ticket_id: str, status: str) -> None:
        """open, pending, or solved."""
        ...


class NotificationService(Protocol):
    """The customer's own messaging to its customers, such as its transactional email
    service. SolveStar asks for a message to be delivered to a customer; the customer's
    system picks the address on file, renders its own template, and sends it."""

    async def send_verification_code(
        self, customer_id: str, code: str, expires_at: datetime
    ) -> None: ...

    async def send_message(self, customer_id: str, subject: str, body: str) -> None:
        """A message about the customer's request, such as the outcome of an approval."""
        ...


class EmailSender(Protocol):
    """Sends the store's replies in an email conversation (item 3.2): SMTP to Mailpit
    locally, SES in AWS. Raises UpstreamError when the email can't be handed over, so it's
    tried again; the same email (its Message-ID) may then arrive twice, which mail clients
    show once."""

    async def send(self, email: EmailMessage) -> None: ...
