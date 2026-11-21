"""Parsing inbound email (DESIGN.md §4.3): ids for deduplication and threading, who sent it
to which store, and only the new text the customer wrote."""

import argparse
from email.message import EmailMessage

import pytest

from solvestar_api.email.parsing import new_text, parse
from solvestar_api.email.send import build


def _email(body: str = "Where is my order EO-101734?", **headers: str) -> EmailMessage:
    email = EmailMessage()
    email["From"] = headers.pop("From", "Pat Lee <Pat.Lee@Example.com>")
    email["To"] = headers.pop("To", "support@eastwind-outdoor.example")
    email["Subject"] = headers.pop("Subject", "My order")
    email["Message-ID"] = headers.pop("Message_ID", "<m1@example.com>")
    for name, value in headers.items():
        email[name.replace("_", "-")] = value
    email.set_content(body)
    return email


def test_ids_people_and_text() -> None:
    email = _email(
        Cc="Someone <someone@example.com>",
        In_Reply_To="<m0@eastwind-outdoor.example>",
        References="<root@example.com> <m0@eastwind-outdoor.example>",
        Subject="Re: Ma commande \u00e9t\u00e9 \u2013 order",
    )

    parsed = parse(email.as_bytes())

    assert parsed.message_id == "<m1@example.com>"
    assert parsed.in_reply_to == "<m0@eastwind-outdoor.example>"
    assert parsed.references == ["<root@example.com>", "<m0@eastwind-outdoor.example>"]
    assert (parsed.sender, parsed.sender_name) == ("pat.lee@example.com", "Pat Lee")
    assert parsed.recipients == ["support@eastwind-outdoor.example", "someone@example.com"]
    assert parsed.subject == "Re: Ma commande \u00e9t\u00e9 \u2013 order"  # encoded in the header
    assert parsed.text == "Where is my order EO-101734?"
    assert parsed.attachments == []


def test_an_html_email_is_read_as_text_without_its_quote() -> None:
    email = _email()
    email.set_content(
        "<html><head><style>p {color: red}</style></head><body>"
        "<p>Hi,</p><p>My tent&nbsp;pole <b>snapped</b>.</p><div>Thanks<br>Pat</div>"
        "<blockquote>On Monday you wrote: an earlier message</blockquote>"
        "<script>alert(1)</script></body></html>",
        subtype="html",
    )

    assert parse(email.as_bytes()).text == "Hi,\n\nMy tent pole snapped.\n\nThanks\nPat"


def test_the_plain_part_is_preferred() -> None:
    email = _email("The plain text.")
    email.add_alternative("<p>The HTML.</p>", subtype="html")

    assert parse(email.as_bytes()).text == "The plain text."


@pytest.mark.parametrize(
    "body",
    [
        # Gmail and Apple Mail
        "Yes, please cancel it.\n\nOn Tue, Nov 18, 2026 at 9:14 AM Eastwind Outdoor <"
        "support@eastwind-outdoor.example> wrote:\n> Would you like me to cancel it?\n> Thanks",
        # Outlook
        "Yes, please cancel it.\n\n-----Original Message-----\nFrom: Eastwind Outdoor\n"
        "Sent: Tuesday\nSubject: Your order\n\nWould you like me to cancel it?",
        "Yes, please cancel it.\n\nFrom: Eastwind Outdoor <support@eastwind-outdoor.example>\n"
        "Sent: Tuesday, November 18, 2026 9:14 AM\nTo: Pat Lee\nSubject: Re: Your order\n\n"
        "Would you like me to cancel it?",
        # Quoted lines only, and a signature
        "> Would you like me to cancel it?\nYes, please cancel it.\n-- \nPat Lee\n555-0100",
    ],
    ids=["gmail", "outlook-original", "outlook-from", "quote-and-signature"],
)
def test_only_the_new_text_is_kept(body: str) -> None:
    assert new_text(body) == "Yes, please cancel it."


def test_attachments_are_listed_by_name() -> None:
    email = _email("Photos of the damage attached.")
    email.add_attachment(b"\x89PNG", maintype="image", subtype="png", filename="tent.png")
    email.add_attachment(b"%PDF", maintype="application", subtype="pdf", filename="receipt.pdf")

    parsed = parse(email.as_bytes())

    assert parsed.text == "Photos of the damage attached."
    assert parsed.attachments == ["tent.png", "receipt.pdf"]


def test_without_a_message_id_one_is_made_from_the_content() -> None:
    email = _email()
    del email["Message-ID"]
    raw = email.as_bytes()

    made = parse(raw).message_id

    assert made.startswith("<") and made.endswith("@solvestar.invalid>")
    assert parse(raw).message_id == made  # the same delivery again: the same id
    assert parse(raw + b"\n").message_id != made


def test_an_email_without_a_sender_is_refused() -> None:
    email = _email()
    del email["From"]

    with pytest.raises(ValueError, match="no sender"):
        parse(email.as_bytes())


@pytest.mark.parametrize("reply_to", ["<m0@example.com>", "m0@example.com"])
def test_make_emails_reply_to_works_with_or_without_angle_brackets(reply_to: str) -> None:
    args = argparse.Namespace(
        sender="pat.lee@example.com",
        to="support@eastwind-outdoor.example",
        subject="Re: My order",
        body="Any news?",
        reply_to=reply_to,
    )

    parsed = parse(build(args).as_bytes())

    assert parsed.in_reply_to == "<m0@example.com>"
    assert parsed.references == ["<m0@example.com>"]
