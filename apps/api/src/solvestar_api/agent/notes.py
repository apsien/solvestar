"""Keeps notes the model writes to itself out of the customer's reply.

Before a tool call the model sometimes writes its own check as text ("Eligible. Need
verification code."), and the prompt alone doesn't stop it. Each model step's text streams
as it comes, except that its first sentence is held until it's complete: if it starts like a
note, the rest of the step is held too, and if the step then calls tools, the note (up to
the first blank line) is dropped. A step that doesn't call tools is never changed, so an
answer that happens to start "Eligible items…" reaches the customer whole.
"""

import re

# A sentence that starts with a bare verdict or need. "I need to verify…" doesn't.
NOTE_START = re.compile(r"(?:needs?|eligible|not eligible|ineligible)\b", re.IGNORECASE)
_SENTENCE_END = re.compile(r"[.!?:](?:\s|$)|\n")
HOLD_LIMIT = 120  # characters held at most while waiting for the first sentence to end


class StepText:
    """One model step's text on its way to the customer."""

    def __init__(self) -> None:
        self._held = ""
        self._decided = False  # the first sentence is complete
        self._note = False  # and it starts like a note

    def add(self, delta: str) -> str:
        """Takes the next text; returns what can be streamed now."""
        if self._decided and not self._note:
            return delta
        self._held += delta
        if self._decided:
            return ""
        if not _SENTENCE_END.search(self._held) and len(self._held) <= HOLD_LIMIT:
            return ""
        self._decided = True
        self._note = bool(NOTE_START.match(self._held.lstrip()))
        if self._note:
            return ""
        released, self._held = self._held, ""
        return released

    def finish(self, calls_tools: bool) -> tuple[str, str]:
        """At the end of the step: (text still to stream, the note dropped, if any)."""
        held, self._held = self._held, ""
        if not (self._note and calls_tools):
            return held, ""
        note, _, rest = held.lstrip().partition("\n\n")
        return rest.lstrip(), note.strip()


def without_note(text: str, note: str) -> str:
    """The step's recorded text without the note dropped from its stream."""
    if not note:
        return text
    return text.lstrip().removeprefix(note).lstrip()
