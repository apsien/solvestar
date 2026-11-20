"""An inbound email, parsed (DESIGN.md §4.3): its ids for deduplication and threading, who
sent it and to whom, and the new text the customer wrote, without the earlier messages they
quoted or their signature. Attachments are listed by name only.
"""

import hashlib
import re
from dataclasses import dataclass, field
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import getaddresses
from html.parser import HTMLParser

_MESSAGE_ID = re.compile(r"<[^<>\s]+>")
# Where a reply's quoted history starts: "On Tue, Nov 18, 2026 at 9:14 AM Pat <…> wrote:"
# (Gmail, Apple Mail), "-----Original Message-----" or a "From: …" header block (Outlook).
_QUOTE_STARTS = re.compile(
    r"^(?:On\b.{0,200}\bwrote:\s*$"
    r"|-{2,}\s*Original Message\s*-{2,}"
    r"|From:\s.+\n(?:(?:Sent|Date|To|Cc|Subject):.*\n?){1,4})",
    re.MULTILINE | re.IGNORECASE,
)
_SIGNATURE = re.compile(r"^-- ?$", re.MULTILINE)


@dataclass(frozen=True)
class ParsedEmail:
    message_id: str
    in_reply_to: str | None
    references: list[str]  # oldest first, as in the header
    sender: str  # the From address, lowercased
    sender_name: str
    recipients: list[str]  # To, Cc, and Delivered-To addresses, lowercased
    subject: str
    text: str  # what the customer wrote in this email
    attachments: list[str] = field(default_factory=list)  # file names


def parse(raw: bytes) -> ParsedEmail:
    """Raises ValueError for an email without a sender."""
    message = BytesParser(policy=policy.default).parsebytes(raw)
    assert isinstance(message, EmailMessage)
    senders = getaddresses([str(message.get("From", ""))])
    if not senders or not senders[0][1]:
        raise ValueError("The email has no sender")
    name, address = senders[0]
    recipients = [
        address.lower()
        for _, address in getaddresses(
            [
                str(value)
                for header in ("To", "Cc", "Delivered-To")
                for value in message.get_all(header, [])
            ]
        )
        if address
    ]
    ids = _MESSAGE_ID.findall(str(message.get("Message-ID", "")))
    replied_to = _MESSAGE_ID.findall(str(message.get("In-Reply-To", "")))
    return ParsedEmail(
        # Every email should have one; without it, one made from the content, so a repeated
        # delivery is still recognized.
        message_id=ids[0] if ids else f"<{hashlib.sha256(raw).hexdigest()}@solvestar.invalid>",
        in_reply_to=replied_to[0] if replied_to else None,
        references=_MESSAGE_ID.findall(str(message.get("References", ""))),
        sender=address.lower(),
        sender_name=name,
        recipients=list(dict.fromkeys(recipients)),
        subject=str(message.get("Subject", "")).strip(),
        text=new_text(_body(message)),
        attachments=[
            part.get_filename() or "unnamed"
            for part in message.iter_attachments()
            if isinstance(part, EmailMessage)
        ],
    )


def new_text(text: str) -> str:
    """The text without the quoted earlier messages and the signature."""
    text = text.replace("\r\n", "\n")
    quote = _QUOTE_STARTS.search(text)
    if quote:
        text = text[: quote.start()]
    signature = _SIGNATURE.search(text)
    if signature:
        text = text[: signature.start()]
    lines = [line.rstrip() for line in text.split("\n") if not line.startswith(">")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _body(message: EmailMessage) -> str:
    part = message.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    assert isinstance(part, EmailMessage)
    content = part.get_content()
    return _html_text(content) if part.get_content_type() == "text/html" else content


def _html_text(html: str) -> str:
    parser = _TextOf()
    parser.feed(html)
    parser.close()
    return "".join(parser.parts)


_BLOCKS = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "table"}
_SKIPPED = {"script", "style", "head", "blockquote"}


class _TextOf(HTMLParser):
    """The text of an HTML email: a line break for each block, nothing from scripts, styles,
    or quoted messages (in <blockquote>)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skipping = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _SKIPPED:
            self._skipping += 1
        elif tag in _BLOCKS and not self._skipping:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIPPED:
            self._skipping = max(0, self._skipping - 1)
        elif tag in _BLOCKS and not self._skipping:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skipping:
            self.parts.append(re.sub(r"\s+", " ", data))
