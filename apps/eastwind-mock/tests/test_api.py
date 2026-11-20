from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine

from eastwind_mock.generator import Dataset, generate
from eastwind_mock.main import create_app
from eastwind_mock.seed import load
from eastwind_mock.settings import Settings, Webhook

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


def test_a_message_is_emailed_to_the_customer_with_the_store_template(
    client: TestClient, datasets: dict[str, Dataset]
) -> None:
    customer = datasets["home"].customers[3]
    body = {"customer_id": customer["id"], "subject": "About your order", "body": "Approved."}

    response = client.post("/stores/home/notifications/message", json=body)
    other_store = client.post("/stores/outdoor/notifications/message", json=body)
    empty = client.post("/stores/home/notifications/message", json={**body, "body": ""})

    assert (response.status_code, other_store.status_code, empty.status_code) == (202, 404, 422)
    message = client.app.state.mailer.sent[-1]  # type: ignore[attr-defined]
    assert message["To"] == customer["email"]
    assert message["From"] == "Eastwind Home <support@eastwind-home.example>"
    assert message["Subject"] == "About your order"
    assert message.get_content().startswith(f"Hi {customer['first_name']},\n\nApproved.")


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


def test_a_person_solves_a_ticket(client: TestClient) -> None:
    created = client.post(
        "/stores/home/helpdesk/tickets", json={"subject": "Lost rug", "body": "Summary"}
    ).json()
    path = f"/stores/home/helpdesk/tickets/{created['id']}"

    client.post(f"{path}/comments", json={"author": "agent", "body": "We've reshipped it."})
    solved = client.patch(path, json={"status": "solved"})
    unknown = client.patch(path, json={"status": "deleted"})
    other_store = client.patch(
        f"/stores/outdoor/helpdesk/tickets/{created['id']}", json={"status": "open"}
    )

    assert solved.status_code == 200 and solved.json()["status"] == "solved"
    assert [c["author"] for c in solved.json()["comments"]] == ["agent"]
    assert (unknown.status_code, other_store.status_code) == (422, 404)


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


def test_a_tickets_changes_are_sent_to_its_stores_webhook(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[tuple[str, dict[str, str]]] = []
    monkeypatch.setattr(
        "eastwind_mock.main._send_webhook", lambda hook, payload: sent.append((hook.url, payload))
    )
    hook = Webhook(url="http://solvestar.test/webhooks/helpdesk/eastwind-home", secret="s")
    client = TestClient(create_app(Settings(smtp_host="", webhooks={"home": hook}), engine))
    home = client.post("/stores/home/helpdesk/tickets", json={"subject": "Rug", "body": "S"})
    outdoor = client.post("/stores/outdoor/helpdesk/tickets", json={"subject": "Tent", "body": "S"})
    path = f"/stores/home/helpdesk/tickets/{home.json()['id']}"

    client.post(f"{path}/comments", json={"author": "agent", "body": "We've reshipped it."})
    client.patch(path, json={"status": "solved"})
    client.patch(
        f"/stores/outdoor/helpdesk/tickets/{outdoor.json()['id']}", json={"status": "solved"}
    )

    ticket_id = str(home.json()["id"])
    assert sent == [  # nothing for creating it (SolveStar did), nothing for Outdoor (no webhook)
        (hook.url, {"ticket_id": ticket_id, "event": "comment.added"}),
        (hook.url, {"ticket_id": ticket_id, "event": "ticket.status_changed"}),
    ]


# Order changes

TAKEN: set[str] = set()  # orders a test has changed


def _delivered(dataset: Dataset, category: str | None = None) -> str:
    """A delivered order, not refunded and not changed by another test, with an item of
    `category` if given."""
    refunded = {r["order_id"] for r in dataset.refunds}
    products = {p["sku"]: p for p in dataset.products}
    for order in dataset.orders:
        categories = {products[line["sku"]]["category"] for line in _lines(dataset, order["id"])}
        if (
            order["status"] == "delivered"
            and order["id"] not in refunded | TAKEN
            and (category is None or category in categories)
        ):
            TAKEN.add(order["id"])
            return str(order["id"])
    raise LookupError(category)


def _lines(dataset: Dataset, order_id: str) -> list[dict[str, Any]]:
    return [line for line in dataset.order_lines if line["order_id"] == order_id]


def test_cancel_refunds_the_order_in_full(client: TestClient, datasets: dict[str, Dataset]) -> None:
    order_id = datasets["outdoor"].scenarios["processing"][0]

    response = client.post(
        f"/stores/outdoor/orders/{order_id}/cancel",
        json={"reason": "ordered the wrong size"},
        headers={"Idempotency-Key": "cancel-1"},
    )

    assert response.status_code == 200
    order = response.json()
    assert order["status"] == "cancelled"
    [refund] = order["refunds"]
    assert refund["amount_cents"] == order["total_cents"]
    assert refund["reason"] == "order cancelled: ordered the wrong size"
    assert refund["id"] == f"{order_id}-R1"


@pytest.mark.parametrize(
    ("store", "category", "reason", "cents"),
    [
        ("outdoor", None, "damaged", 0),
        ("outdoor", None, "wrong_item", 0),
        ("outdoor", None, "changed_mind", 695),
        ("home", "Furniture", "other", 4900),
        ("home", "Furniture", "defective", 0),
    ],
)
def test_return_shipping_follows_the_return_policy(
    client: TestClient,
    datasets: dict[str, Dataset],
    store: str,
    category: str | None,
    reason: str,
    cents: int,
) -> None:
    order_id = _delivered(datasets[store], category)
    products = {p["sku"]: p for p in datasets[store].products}
    sku = next(
        line["sku"]
        for line in _lines(datasets[store], order_id)
        if category is None or products[line["sku"]]["category"] == category
    )

    response = client.post(
        f"/stores/{store}/orders/{order_id}/returns",
        json={"skus": [sku], "reason": reason},
        headers={"Idempotency-Key": f"return-{order_id}"},
    )

    assert response.status_code == 201
    created = response.json()
    assert created["return_shipping_cents"] == cents
    assert created["id"] == f"{order_id}-RT1"
    assert created["label_url"] == f"https://returns.eastwind-{store}.example/labels/{order_id}-RT1"
    assert client.get(f"/stores/{store}/orders/{order_id}").json()["returns"] == [created]


def test_a_repeated_request_gets_the_same_response(
    client: TestClient, datasets: dict[str, Dataset]
) -> None:
    order_id = _delivered(datasets["outdoor"])

    def refund() -> Any:
        return client.post(
            f"/stores/outdoor/orders/{order_id}/refunds",
            json={"amount_cents": 500, "reason": "damaged"},
            headers={"Idempotency-Key": f"refund-{order_id}"},
        )

    first, second = refund(), refund()

    assert (first.status_code, second.status_code) == (201, 201)
    assert first.json() == second.json()
    assert len(client.get(f"/stores/outdoor/orders/{order_id}").json()["refunds"]) == 1


def test_keys_are_per_store(client: TestClient, datasets: dict[str, Dataset]) -> None:
    outdoor, home = _delivered(datasets["outdoor"]), _delivered(datasets["home"])
    body = {"amount_cents": 100, "reason": "damaged"}
    headers = {"Idempotency-Key": "same-key-both-stores"}

    first = client.post(f"/stores/outdoor/orders/{outdoor}/refunds", json=body, headers=headers)
    second = client.post(f"/stores/home/orders/{home}/refunds", json=body, headers=headers)

    assert (first.status_code, second.status_code) == (201, 201)
    assert second.json()["id"].startswith(home)


def test_a_refused_change_can_be_retried_with_its_key(
    client: TestClient, datasets: dict[str, Dataset]
) -> None:
    order_id = _delivered(datasets["outdoor"])
    total = next(o for o in datasets["outdoor"].orders if o["id"] == order_id)["total_cents"]
    headers = {"Idempotency-Key": f"too-much-{order_id}"}
    url = f"/stores/outdoor/orders/{order_id}/refunds"

    refused = client.post(url, json={"amount_cents": total + 1, "reason": "x"}, headers=headers)
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "amount_exceeds_refundable"
    # The refusal stored nothing, so the key is free for a request the store accepts.
    accepted = client.post(url, json={"amount_cents": total, "reason": "x"}, headers=headers)
    assert accepted.status_code == 201


@pytest.mark.parametrize(
    ("path", "body", "headers"),
    [
        ("refunds", {"amount_cents": 100, "reason": "x"}, {}),  # no Idempotency-Key
        ("refunds", {"amount_cents": 0, "reason": "x"}, {"Idempotency-Key": "v1"}),
        ("returns", {"skus": [], "reason": "other"}, {"Idempotency-Key": "v2"}),
        ("returns", {"skus": ["X"], "reason": "lost"}, {"Idempotency-Key": "v3"}),
        ("cancel", {"reason": ""}, {"Idempotency-Key": "v4"}),
    ],
)
def test_invalid_change_requests(
    client: TestClient,
    datasets: dict[str, Dataset],
    path: str,
    body: dict[str, Any],
    headers: dict[str, str],
) -> None:
    order_id = datasets["outdoor"].scenarios["processing"][1]
    response = client.post(f"/stores/outdoor/orders/{order_id}/{path}", json=body, headers=headers)
    assert response.status_code == 422


@pytest.mark.parametrize(
    "change",
    [
        {"country": "CA"},
        {"region": "Oregon"},
        {"postal_code": "9770"},
        {"line1": ""},
    ],
)
def test_the_new_address_must_be_a_full_us_address(
    client: TestClient, datasets: dict[str, Dataset], change: dict[str, str]
) -> None:
    order_id = datasets["outdoor"].scenarios["processing"][2]
    address = {
        "line1": "1 Pine St",
        "city": "Bend",
        "region": "OR",
        "postal_code": "97701",
        "country": "US",
    }
    response = client.post(
        f"/stores/outdoor/orders/{order_id}/shipping-address",
        json=address | change,
        headers={"Idempotency-Key": f"address-{change}"},
    )
    assert response.status_code == 422


def test_order_changes_belong_to_their_store(
    client: TestClient, datasets: dict[str, Dataset]
) -> None:
    order_id = datasets["home"].scenarios["processing"][0]
    response = client.post(
        f"/stores/outdoor/orders/{order_id}/cancel",
        json={"reason": "x"},
        headers={"Idempotency-Key": "other-store"},
    )
    assert response.status_code == 404
    assert client.get(f"/stores/home/orders/{order_id}").json()["status"] == "processing"
