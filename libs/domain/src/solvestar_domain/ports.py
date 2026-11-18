"""Ports: the interfaces SolveStar's core uses to reach customer systems (ADR-008).

Each adapter is configured for one tenant's systems, so methods take no tenant argument.
Lookups return None when the record does not exist; adapters raise UpstreamError when
the customer system cannot answer.
"""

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
