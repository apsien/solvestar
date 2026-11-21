"""The store's reply as an email (DESIGN.md §3, the email renderer): threaded on the
customer's email, with a plain-text part and an HTML part, the store's sign-off, and the
customer's email quoted below.

Replies are written as in chat, with markdown links and bold; in plain text a link becomes
"text (url)", in HTML a link.
"""

import html
import re
from datetime import datetime
from email.message import EmailMessage
from email.utils import format_datetime, formataddr

_LINK = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_BOLD = re.compile(r"\*\*([^*]+)\*\*")


def render_reply(
    *,
    message_id: str,
    subject: str,
    sender: dict[str, str],
    recipient: dict[str, str],
    in_reply_to: str,
    references: list[str],
    body: str,
    store_name: str,
    quoted: str | None,
    quoted_at: datetime | None,
) -> EmailMessage:
    email = EmailMessage()
    email["From"] = formataddr((sender.get("name", ""), sender["address"]))
    email["To"] = formataddr((recipient.get("name", ""), recipient["address"]))
    email["Subject"] = subject
    email["Message-ID"] = message_id
    email["In-Reply-To"] = in_reply_to
    email["References"] = " ".join(references)
    email["Date"] = format_datetime(datetime.now().astimezone())
    sign_off = f"{store_name} support"
    attribution = _attribution(recipient, quoted_at)

    plain = f"{_plain(body)}\n\n{sign_off}"
    if quoted:
        plain += f"\n\n{attribution}\n" + "\n".join(f"> {line}" for line in quoted.split("\n"))
    email.set_content(plain)

    page = f"{_html(body)}<p>{html.escape(sign_off)}</p>"
    if quoted:
        page += f"<p>{html.escape(attribution)}</p><blockquote>{_html(quoted)}</blockquote>"
    email.add_alternative(f"<!doctype html><html><body>{page}</body></html>", subtype="html")
    return email


def _attribution(recipient: dict[str, str], at: datetime | None) -> str:
    who = recipient.get("name") or recipient["address"]
    when = f"On {at:%a, %b %-d, %Y at %-I:%M %p}, " if at else ""
    return f"{when}{who} wrote:"


def _plain(text: str) -> str:
    return _BOLD.sub(r"\1", _LINK.sub(r"\1 (\2)", text))


def _html(text: str) -> str:
    paragraphs = []
    for block in re.split(r"\n{2,}", text.strip()):
        escaped = html.escape(block)
        escaped = _LINK.sub(r'<a href="\2">\1</a>', escaped)
        escaped = _BOLD.sub(r"<strong>\1</strong>", escaped)
        paragraphs.append(f"<p>{escaped.replace(chr(10), '<br>')}</p>")
    return "".join(paragraphs)
