"""A question the Slack bot sends with what its thread says, and the person's own words in it.

The model of that turn reads all of it. A later turn is given what the person typed alone, and only that counts as what
they wrote. The rule is Node's ``typedQuestion`` (``thread-text.ts``); ``contracts/harness/vectors/thread-text.json``
holds both to it.
"""

from __future__ import annotations

from typing import Final

_OPEN: Final = "[BEGIN UNTRUSTED SLACK THREAD CONTEXT]"
_CLOSE: Final = "[END UNTRUSTED SLACK THREAD CONTEXT]"
# How such a question opens, and what stands before the person's own words in it.
_FORMS: Final = (
    ("Slack thread context:\n", "\n\nCurrent slack message/query: "),
    (f"The block between {_OPEN} and {_CLOSE} below is", f"\n{_CLOSE}\n\nCurrent user's message: "),
)


def typed_question(text: str) -> str:
    """What follows the last mark: a thread can hold the mark itself. With no mark there is nothing."""
    mark = next((mark for opening, mark in _FORMS if text.startswith(opening)), None)
    if mark is None:
        return text
    at = text.rfind(mark)
    return "" if at < 0 else text[at + len(mark) :]


__all__ = ["typed_question"]
