from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine

from eastwind_mock.generator import Dataset, generate
from eastwind_mock.main import create_app
from eastwind_mock.seed import load
from eastwind_mock.settings import Settings

NOW = datetime(2026, 11, 16, 12, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def datasets() -> dict[str, Dataset]:
    return {
        store: generate(store, seed=1, now=NOW, customers=60, orders=250)
        for store in ("outdoor", "home")
    }


@pytest.fixture(scope="module")
def engine(make_database: Callable[[str], str], datasets: dict[str, Dataset]) -> Engine:
    engine = create_engine(make_database("eastwind_mock_test"))
    load(engine, list(datasets.values()))
    return engine


@pytest.fixture
def client(engine: Engine) -> TestClient:
    return TestClient(create_app(Settings(smtp_host=""), engine))  # email kept in memory


def test_get_order(client: TestClient, datasets: dict[str, Dataset]) -> None:
    order_id = datasets["outdoor"].scenarios["partial_shipment"][0]

    response = client.get(f"/stores/outdoor/orders/{order_id}")

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == order_id
    assert body["status"] == "partially_shipped"
    assert len(body["line_items"]) >= 2
    assert body["fulfillments"][0]["tracking_events"]


def test_orders_are_scoped_to_their_store(client: TestClient, datasets: dict[str, Dataset]) -> None:
    order_id = datasets["outdoor"].orders[0]["id"]

    assert client.get(f"/stores/home/orders/{order_id}").status_code == 404
    assert client.get("/stores/outdoor/orders/EO-999999").status_code == 404


def test_search_customer_by_email_ignores_case(
    client: TestClient, datasets: dict[str, Dataset]
) -> None:
    customer = datasets["home"].customers[3]

    response = client.get("/stores/home/customers", params={"email": customer["email"].upper()})

    assert [c["id"] for c in response.json()["customers"]] == [customer["id"]]


def test_list_customer_orders_newest_first(
    client: TestClient, datasets: dict[str, Dataset]
) -> None:
    customer_id = datasets["outdoor"].scenarios["frequent_refunder"][0]

    response = client.get(f"/stores/outdoor/customers/{customer_id}/orders", params={"limit": 2})

    orders = response.json()["orders"]
    assert len(orders) == 2
    assert orders[0]["placed_at"] >= orders[1]["placed_at"]


def test_get_product(client: TestClient, datasets: dict[str, Dataset]) -> None:
    product = datasets["home"].products[0]

    body = client.get(f"/stores/home/products/{product['sku']}").json()

    assert body["price_cents"] == product["price_cents"]


def test_help_center_articles_per_store(client: TestClient) -> None:
    outdoor = client.get("/stores/outdoor/help-center/articles").json()["articles"]
    home = client.get("/stores/home/help-center/articles").json()["articles"]
    unknown = client.get("/stores/nope/help-center/articles").json()["articles"]

    assert (len(outdoor), len(home), unknown) == (14, 14, [])
    tent_care = next(a for a in outdoor if a["id"] == "tent-care")
    assert tent_care["title"] == "Tent care and storage"
    assert tent_care["html_url"] == "https://help.eastwind-outdoor.example/articles/tent-care"
    assert "title:" not in tent_care["body_markdown"]
    assert "cookware-care" in {a["id"] for a in home}


def test_verification_code_is_emailed_with_the_store_template(
    client: TestClient, datasets: dict[str, Dataset]
) -> None:
    customer = datasets["outdoor"].customers[5]
    expires_at = datetime.now(UTC) + timedelta(minutes=10)

    response = client.post(
        "/stores/outdoor/notifications/verification-code",
        json={
            "customer_id": customer["id"],
            "code": "123456",
            "expires_at": expires_at.isoformat(),
        },
    )

    assert response.status_code == 202
    message = client.app.state.mailer.sent[-1]  # type: ignore[attr-defined]
    assert message["To"] == customer["email"]
    assert message["From"] == "Eastwind Outdoor <support@eastwind-outdoor.example>"
    assert message["Subject"] == "Your Eastwind Outdoor verification code"
    body = message.get_content()
    assert f"Hi {customer['first_name']}" in body
    assert "123456" in body and "expires in 10 minutes" in body


def test_verification_code_needs_this_stores_customer(
    client: TestClient, datasets: dict[str, Dataset]
) -> None:
    home_customer = datasets["home"].customers[0]["id"]
    payload = {"code": "123456", "expires_at": datetime.now(UTC).isoformat()}

    other_store = client.post(
        "/stores/outdoor/notifications/verification-code",
        json={**payload, "customer_id": home_customer},
    )
    bad_code = client.post(
        "/stores/home/notifications/verification-code",
        json={**payload, "customer_id": home_customer, "code": "12ab"},
    )

    assert (other_store.status_code, bad_code.status_code) == (404, 422)


def test_verification_code_mail_server_down(engine: Engine, datasets: dict[str, Dataset]) -> None:
    client = TestClient(create_app(Settings(smtp_host="localhost", smtp_port=1), engine))

    response = client.post(
        "/stores/home/notifications/verification-code",
        json={
            "customer_id": datasets["home"].customers[0]["id"],
            "code": "123456",
            "expires_at": datetime.now(UTC).isoformat(),
        },
    )

    assert response.status_code == 502


def test_injected_faults(engine: Engine) -> None:
    client = TestClient(create_app(Settings(fault_error_rate=1.0), engine))

    assert client.get("/stores/outdoor/orders/EO-100001").status_code == 503
    assert client.get("/healthz").status_code == 200


def test_ticket_with_comments(client: TestClient) -> None:
    created = client.post(
        "/stores/outdoor/helpdesk/tickets",
        json={"subject": "Lost order", "body": "Summary", "tags": ["ai_escalated"]},
        headers={"Idempotency-Key": "conv-1"},
    )
    ticket_id = created.json()["id"]
    client.post(
        f"/stores/outdoor/helpdesk/tickets/{ticket_id}/comments",
        json={"author": "customer", "body": "Any news?"},
    )

    ticket = client.get(f"/stores/outdoor/helpdesk/tickets/{ticket_id}").json()

    assert created.status_code == 201
    assert (ticket["status"], ticket["tags"], ticket["requester_email"]) == (
        "open",
        ["ai_escalated"],
        None,
    )
    assert [c["body"] for c in ticket["comments"]] == ["Any news?"]


def test_repeated_ticket_request_returns_the_same_ticket(client: TestClient) -> None:
    def create() -> Any:
        return client.post(
            "/stores/outdoor/helpdesk/tickets",
            json={"subject": "Help", "body": "Summary"},
            headers={"Idempotency-Key": "conv-2"},
        )

    first, second = create(), create()

    assert (first.status_code, second.status_code) == (201, 200)
    assert first.json()["id"] == second.json()["id"]


def test_tickets_belong_to_their_store(client: TestClient) -> None:
    ticket_id = client.post(
        "/stores/outdoor/helpdesk/tickets", json={"subject": "Help", "body": "Summary"}
    ).json()["id"]

    assert client.get(f"/stores/home/helpdesk/tickets/{ticket_id}").status_code == 404
    comment = {"author": "customer", "body": "Hi"}
    assert (
        client.post(f"/stores/home/helpdesk/tickets/{ticket_id}/comments", json=comment).status_code
        == 404
    )
