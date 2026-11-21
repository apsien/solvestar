"""Sends an email to a store's support address, as SES would deliver it (`make email`).

uv run python -m solvestar_api.email.send --from ADDRESS [--to ADDRESS] --subject TEXT
    --body TEXT [--reply-to MESSAGE_ID] [--repeat N] [--spoofed]

Builds the email, puts a copy in Mailpit (so it shows at http://localhost:8025 like any
other mail), and delivers it to the api's inbound endpoint, signed with
EMAIL_WEBHOOK_SECRET from .env, as many times as --repeat says (a repeated delivery), with
the sender's SPF and DKIM passed, or failed with --spoofed. Prints its Message-ID, for
--reply-to, and what the api did with each delivery.
"""

import argparse
import smtplib
import sys
import time
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

import httpx2

from solvestar_api.email.routes import signed_content
from solvestar_api.settings import Settings
from solvestar_api.webhooks import sign


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m solvestar_api.email.send")
    parser.add_argument("--from", dest="sender", required=True)
    parser.add_argument("--to", default="support@eastwind-outdoor.example")
    parser.add_argument("--subject", required=True)
    parser.add_argument("--body", required=True)
    parser.add_argument(
        "--reply-to", help="the Message-ID of the email this replies to, with or without <>"
    )
    parser.add_argument("--repeat", type=int, default=1, help="deliveries to the api")
    parser.add_argument("--spoofed", action="store_true", help="the sender failed SPF and DKIM")
    parser.add_argument("--api-url", default="http://localhost:8000")
    parser.add_argument("--smtp", default="localhost:1025", help="Mailpit's SMTP host:port")
    return parser.parse_args()


def build(args: argparse.Namespace) -> EmailMessage:
    email = EmailMessage()
    email["From"] = args.sender
    email["To"] = args.to
    email["Subject"] = args.subject
    email["Date"] = formatdate(localtime=True)
    email["Message-ID"] = make_msgid(domain=args.sender.rsplit("@", 1)[-1].strip("> "))
    if args.reply_to:
        # A Message-ID is only one with its angle brackets, which are easy to leave out
        # when copying it.
        replied_to = f"<{args.reply_to.strip().strip('<>')}>"
        email["In-Reply-To"] = replied_to
        email["References"] = replied_to
    email.set_content(args.body)
    return email


def main() -> int:
    args = parse_args()
    secret = Settings().email_webhook_secret
    if secret is None:
        print("EMAIL_WEBHOOK_SECRET is not set: add it to .env", file=sys.stderr)
        return 1
    email = build(args)
    raw = email.as_bytes()
    host, _, port = args.smtp.partition(":")
    try:
        with smtplib.SMTP(host, int(port or 25), timeout=5) as smtp:
            smtp.send_message(email)
    except OSError as exc:
        print(f"Couldn't put a copy in Mailpit ({exc}); delivering anyway.", file=sys.stderr)
    print(f"Message-ID: {email['Message-ID']}")
    verdict = "fail" if args.spoofed else "pass"
    for _ in range(args.repeat):
        timestamp = str(int(time.time()))
        content = signed_content(verdict, verdict, raw)
        response = httpx2.post(
            f"{args.api_url}/webhooks/email/inbound",
            content=raw,
            headers={
                "Content-Type": "message/rfc822",
                "X-Webhook-Timestamp": timestamp,
                "X-Webhook-Signature": sign(secret.get_secret_value(), timestamp, content),
                "X-Email-SPF": verdict,
                "X-Email-DKIM": verdict,
            },
            timeout=10,
        )
        print(f"{response.status_code} {response.text}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
