"""Sends email over SMTP (the EmailSender port): to Mailpit locally (DESIGN.md §21.1)."""

import asyncio
import smtplib
from email.message import EmailMessage

from solvestar_domain.errors import UpstreamError


class SmtpSender:
    def __init__(self, host: str, port: int, timeout: float = 10):
        self._host, self._port, self._timeout = host, port, timeout

    async def send(self, email: EmailMessage) -> None:
        try:
            await asyncio.to_thread(self._send, email)
        except (OSError, smtplib.SMTPException) as exc:
            raise UpstreamError(f"SMTP {self._host}:{self._port}: {exc}") from exc

    def _send(self, email: EmailMessage) -> None:
        with smtplib.SMTP(self._host, self._port, timeout=self._timeout) as smtp:
            smtp.send_message(email)
