"""Create (or rebuild) the eastwind_commerce database with synthetic data for both stores.

uv run python -m eastwind_mock.seed [--seed 42] [--customers 500] [--orders 2000]
"""

import argparse
from datetime import UTC, datetime

from sqlalchemy import Engine, create_engine, make_url, text

from eastwind_mock import schema
from eastwind_mock.generator import STORES, Dataset, generate
from eastwind_mock.settings import Settings


def ensure_database(database_url: str) -> None:
    url = make_url(database_url)
    admin = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        exists = conn.execute(
            text("SELECT 1 FROM pg_database WHERE datname = :name"), {"name": url.database}
        ).first()
        if not exists:
            conn.execute(text(f'CREATE DATABASE "{url.database}"'))
    admin.dispose()


def load(engine: Engine, datasets: list[Dataset]) -> None:
    schema.metadata.drop_all(engine)
    schema.metadata.create_all(engine)
    tables = (
        "products",
        "customers",
        "orders",
        "order_lines",
        "fulfillments",
        "tracking_events",
        "refunds",
    )
    with engine.begin() as conn:
        for name in tables:
            rows = [row for dataset in datasets for row in getattr(dataset, name)]
            if rows:
                conn.execute(schema.metadata.tables[name].insert(), rows)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--customers", type=int, default=500)
    parser.add_argument("--orders", type=int, default=2000)
    args = parser.parse_args()

    settings = Settings()
    ensure_database(settings.database_url)
    now = datetime.now(UTC)
    datasets = [
        generate(store, seed=args.seed, now=now, customers=args.customers, orders=args.orders)
        for store in STORES
    ]
    engine = create_engine(settings.database_url)
    load(engine, datasets)
    engine.dispose()

    for store, dataset in zip(STORES, datasets, strict=True):
        print(
            f"{store}: {len(dataset.products)} products, {len(dataset.customers)} customers, "
            f"{len(dataset.orders)} orders, {len(dataset.refunds)} refunds"
        )


if __name__ == "__main__":
    main()
