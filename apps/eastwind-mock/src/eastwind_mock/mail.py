"""Eastwind's transactional email, as the store's own email system would send it: the store
renders its template and sends from its own address. SolveStar only asks for a message to
be delivered to a customer.

Sent by SMTP (to Mailpit locally, whose inbox shows it at http://localhost:8025), or kept
in memory when no SMTP host is set (tests and evals).
"""

import smtplib
from datetime import datetime
from email.message import EmailMessage

STORE_NAMES = {"outdoor": "Eastwind Outdoor", "home": "Eastwind Home"}


def verification_email(
    store: str, to: str, first_name: str, code: str, expires_at: datetime, now: datetime
) -> EmailMessage:
    name = STORE_NAMES[store]
    minutes = max(1, round((expires_at - now).total_seconds() / 60))
    message = EmailMessage()
    message["From"] = f"{name} <support@eastwind-{store}.example>"
    message["To"] = to
    message["Subject"] = f"Your {name} verification code"
    message.set_content(
        f"Hi {first_name},\n\n"
        f"Your {name} verification code is {code}.\n\n"
        f"Type it in the chat to verify your account. It expires in {minutes} minutes.\n\n"
        "If you didn't ask for this code, you can ignore this email. We will never ask you "
        f"for your password.\n\n{name}"
    )
    return message


def customer_email(store: str, to: str, first_name: str, subject: str, body: str) -> EmailMessage:
    """A message to a customer about their request, in the store's template."""
    name = STORE_NAMES[store]
    message = EmailMessage()
    message["From"] = f"{name} <support@eastwind-{store}.example>"
    message["To"] = to
    message["Subject"] = subject
    message.set_content(f"Hi {first_name},\n\n{body}\n\n{name}")
    return message


class Mailer:
    def __init__(self, host: str, port: int):
        self._host, self._port = host, port
        self.sent: list[EmailMessage] = []  # when there is no SMTP host

    def send(self, message: EmailMessage) -> None:
        """Raises OSError or SMTPException if the mail server can't take it."""
        if not self._host:
            self.sent.append(message)
            return
        with smtplib.SMTP(self._host, self._port, timeout=10) as smtp:
            smtp.send_message(message)
