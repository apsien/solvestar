"""The store's reply as an email: threaded on the customer's, plain text and HTML, the
store's sign-off, and the customer's email quoted."""

from datetime import UTC, datetime

from solvestar_api.email.render import render_reply

STORE = {"address": "support@eastwind-outdoor.example", "name": "Eastwind Outdoor"}
CUSTOMER = {"address": "pat.lee@example.com", "name": "Pat Lee"}


def _reply(**changes: object) -> dict[str, object]:
    fields: dict[str, object] = {
        "message_id": "<r1@eastwind-outdoor.example>",
        "subject": "Re: My order",
        "sender": STORE,
        "recipient": CUSTOMER,
        "in_reply_to": "<m2@example.com>",
        "references": ["<m1@example.com>", "<m2@example.com>"],
        "body": (
            "Your order **EO-101734** is on its way.\n\nSee "
            "[Track an order](https://help.eastwind-outdoor.example/articles/track-an-order)."
        ),
        "store_name": "Eastwind Outdoor",
        "quoted": "Where is my order?\nThanks",
        "quoted_at": datetime(2026, 11, 18, 17, 14, tzinfo=UTC),
    }
    return fields | changes


def test_threaded_on_the_customers_email() -> None:
    email = render_reply(**_reply())  # type: ignore[arg-type]

    assert email["From"] == "Eastwind Outdoor <support@eastwind-outdoor.example>"
    assert email["To"] == "Pat Lee <pat.lee@example.com>"
    assert email["Subject"] == "Re: My order"
    assert email["Message-ID"] == "<r1@eastwind-outdoor.example>"
    assert email["In-Reply-To"] == "<m2@example.com>"
    assert email["References"] == "<m1@example.com> <m2@example.com>"


def test_plain_text_with_links_written_out_the_sign_off_and_the_quote() -> None:
    plain = render_reply(**_reply()).get_body(("plain",)).get_content()  # type: ignore[arg-type, union-attr]

    assert plain.strip() == (
        "Your order EO-101734 is on its way.\n\n"
        "See Track an order (https://help.eastwind-outdoor.example/articles/track-an-order).\n\n"
        "Eastwind Outdoor support\n\n"
        "On Wed, Nov 18, 2026 at 5:14 PM, Pat Lee wrote:\n"
        "> Where is my order?\n"
        "> Thanks"
    )


def test_html_with_links_and_the_quote_escaped() -> None:
    body = "A <script> tag & [Returns](https://help.eastwind-outdoor.example/articles/returns)"
    page = render_reply(**_reply(body=body, quoted="<b>hi</b>")).get_body(("html",))  # type: ignore[arg-type]
    html = page.get_content()  # type: ignore[union-attr]

    assert "A &lt;script&gt; tag &amp; " in html
    assert '<a href="https://help.eastwind-outdoor.example/articles/returns">Returns</a>' in html
    assert "<blockquote><p>&lt;b&gt;hi&lt;/b&gt;</p></blockquote>" in html


def test_without_a_quote() -> None:
    plain = render_reply(**_reply(quoted=None, quoted_at=None)).get_body(("plain",)).get_content()  # type: ignore[arg-type, union-attr]

    assert plain.strip().endswith("Eastwind Outdoor support")
