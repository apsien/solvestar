"""The load tests' data: each store's widget key, and orders with their customers' emails.

uv run python loadtest/data.py > loadtest/.data/stores.json

The orders come from the simulated stores' generator with its default seed and sizes, as
`make seed` loads them, so they exist wherever the stores were seeded that way.
"""

import json
import random
from datetime import UTC, datetime
from pathlib import Path

import yaml

from eastwind_mock.generator import generate

TENANTS_DIR = Path("config/tenants")
ORDERS_PER_STORE = 100


def main() -> None:
    stores = []
    for path in sorted(TENANTS_DIR.glob("*/tenant.yaml")):
        tenant = yaml.safe_load(path.read_text())
        dataset = generate(tenant["commerce"]["store"], now=datetime.now(UTC))
        emails = {customer["id"]: customer["email"] for customer in dataset.customers}
        orders = random.Random(7).sample(dataset.orders, ORDERS_PER_STORE)
        stores.append(
            {
                "tenant": tenant["id"],
                "widget_key": tenant["chat"]["widget_key"],
                "orders": [
                    {"id": order["id"], "email": emails[order["customer_id"]]} for order in orders
                ],
            }
        )
    print(json.dumps(stores, indent=1))


if __name__ == "__main__":
    main()
