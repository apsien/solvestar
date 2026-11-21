"""The normalized channel envelope (DESIGN.md §3): every channel turns what the customer
sent into an InboundMessage, so the agent never sees channel-specific data.

Only the fields in use so far; sender identity arrives with email verification (item 3.2
part B).
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict


class InboundMessage(BaseModel):
    model_config = ConfigDict(frozen=True)

    tenant_id: str
    channel: Literal["chat", "email"]
    conversation_ref: str  # the channel's thread: chat session id, later email thread id
    text: str
    wants_person: bool = False  # the customer chose "talk to a person"; no AI reply
    # The channel already recorded the message, with prohibited data removed (email, on
    # arrival); the agent doesn't record it again.
    recorded: bool = False
