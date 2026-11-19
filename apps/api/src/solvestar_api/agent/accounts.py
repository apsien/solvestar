"""Account-level verification with one-time codes by email (DESIGN.md §14.2, ADR-014).

The customer gives an email address; if it is on an account, a 6-digit code goes to the
email on file, sent by the store's own email system (the NotificationService port).
Whether or not it is, the model gets the same answer, so the chat cannot be used to find
out who has an account. A matching code verifies the account for this conversation:
list_recent_orders, and the order tools for any of the customer's orders.
"""

import hashlib
import hmac
import secrets
import uuid
from datetime import timedelta

CODE_LIFETIME = timedelta(minutes=10)
MAX_CODE_ATTEMPTS = 5  # per code; then the conversation goes to a person
MAX_CODES_PER_CONVERSATION = 3
# Per email address, across conversations: limits flooding someone's inbox.
MAX_CODES_PER_ADDRESS = 3
CODES_PER_ADDRESS_WINDOW = timedelta(hours=1)

NOT_ACCOUNT_VERIFIED = (
    "Not allowed: the customer's account is not verified in this conversation. Ask for the "
    "email address on their account, then call send_verification_code."
)
CODE_SENT = (
    "If that email address is on an account, a 6-digit code has been sent to it; it expires "
    "in 10 minutes. Tell the customer that, and ask them to type the code here."
)


def new_code() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def code_hash(verification_id: uuid.UUID, code: str) -> str:
    return hashlib.sha256(f"{verification_id}:{code}".encode()).hexdigest()


def code_matches(verification_id: uuid.UUID, code: str, stored_hash: str) -> bool:
    return hmac.compare_digest(code_hash(verification_id, code), stored_hash)


def normalize_code(code: str) -> str | None:
    """The 6 digits, ignoring spaces and dashes; None if it isn't 6 digits."""
    digits = code.replace(" ", "").replace("-", "")
    return digits if len(digits) == 6 and digits.isdigit() else None
