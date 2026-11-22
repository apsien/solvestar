"""Checks a deployed environment works, through its public addresses (make aws-smoke, and the
deploy workflow after each deploy). About two cents of model calls.

    uv run python infra/smoke_test.py <environment> <image tag> '<urls as JSON>'

The urls are Terraform's `urls` output. Secrets (the email signing secret, Mailpit's password)
are read from Secrets Manager with the AWS CLI's credentials, never printed.
"""

import json
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path

import httpx2
import yaml

from solvestar_api.email.routes import signed_content
from solvestar_api.webhooks import sign

TENANT_CONFIG = Path("config/tenants/eastwind-outdoor/tenant.yaml")
REPLY_WAIT_S = 120


def secret(environment: str, name: str, key: str) -> str:
    value = subprocess.run(
        [
            "aws",
            "secretsmanager",
            "get-secret-value",
            "--secret-id",
            f"solvestar/{environment}/{name}",
            "--query",
            "SecretString",
            "--output",
            "text",
        ],
        capture_output=True,
        check=True,
        text=True,
    ).stdout
    return str(json.loads(value)[key])


def check_health(urls: dict[str, str], tag: str) -> None:
    health = httpx2.get(f"{urls['api']}/healthz", timeout=10).json()
    assert health == {"status": "ok", "version": tag}, health
    for path in ("/", "/demo/outdoor"):
        response = httpx2.get(f"{urls['web']}{path}", timeout=10)
        assert response.status_code == 200, (path, response.status_code)


def check_sign_in(urls: dict[str, str]) -> None:
    page = httpx2.get(f"{urls['web']}/console", follow_redirects=True, timeout=20)
    assert page.status_code == 200, page.status_code
    assert page.url.host == httpx2.URL(urls["auth"]).host, page.url
    assert 'id="kc-login"' in page.text or "kc-form-login" in page.text, "no sign-in form"


def check_chat(urls: dict[str, str]) -> None:
    key = yaml.safe_load(TENANT_CONFIG.read_text())["chat"]["widget_key"]
    headers = {"X-Widget-Key": key, "Origin": urls["web"]}
    session = httpx2.post(f"{urls['api']}/chat/sessions", headers=headers, timeout=10)
    conversation = session.json()["conversation"]
    events: list[str] = []
    message = {
        "conversation": conversation,
        "text": "How long do I have to return something?",
        "client_message_id": str(uuid.uuid4()),
    }
    with httpx2.stream(
        "POST", f"{urls['api']}/chat/messages", headers=headers, json=message, timeout=60
    ) as response:
        assert response.status_code == 200, response.status_code
        for line in response.iter_lines():
            if line.startswith("event: "):
                events.append(line.removeprefix("event: "))
    assert events and events[-1] == "done", events[-5:]


def check_email(environment: str, urls: dict[str, str]) -> None:
    subject = f"Smoke test {uuid.uuid4().hex[:8]}"
    email = EmailMessage()
    email["From"] = "pat.lee@example.com"
    email["To"] = "support@eastwind-outdoor.example"
    email["Subject"] = subject
    email["Date"] = formatdate(localtime=True)
    email["Message-ID"] = make_msgid(domain="example.com")
    email.set_content("How long do I have to return something?")
    raw = email.as_bytes()
    timestamp = str(int(time.time()))
    signature = sign(
        secret(environment, "email-webhook", "value"),
        timestamp,
        signed_content("pass", "pass", raw),
    )
    response = httpx2.post(
        f"{urls['api']}/webhooks/email/inbound",
        content=raw,
        headers={
            "Content-Type": "message/rfc822",
            "X-Webhook-Timestamp": timestamp,
            "X-Webhook-Signature": signature,
            "X-Email-SPF": "pass",
            "X-Email-DKIM": "pass",
        },
        timeout=10,
    )
    assert response.status_code == 202 and response.json()["status"] == "stored", response.text

    # The worker answers it (through Temporal); the reply lands in Mailpit.
    auth = secret(environment, "mailpit", "ui_auth").split(":", 1)
    deadline = time.monotonic() + REPLY_WAIT_S
    while time.monotonic() < deadline:
        inbox = httpx2.get(
            f"{urls['api']}/mailpit/api/v1/messages", auth=(auth[0], auth[1]), timeout=10
        ).json()
        if any(m["Subject"] == f"Re: {subject}" for m in inbox["messages"]):
            return
        time.sleep(5)
    raise AssertionError(f"No reply to {subject!r} within {REPLY_WAIT_S} s")


def main() -> int:
    environment, tag, urls = sys.argv[1], sys.argv[2], json.loads(sys.argv[3])
    checks: list[tuple[str, Callable[[], None]]] = [
        ("health and version", lambda: check_health(urls, tag)),
        ("console sign-in page", lambda: check_sign_in(urls)),
        ("chat answered", lambda: check_chat(urls)),
        ("email answered", lambda: check_email(environment, urls)),
    ]
    failed = 0
    for name, check in checks:
        try:
            check()
            print(f"ok      {name}")
        except Exception as exc:  # report every check, then fail
            failed += 1
            print(f"FAILED  {name}: {exc!r}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
