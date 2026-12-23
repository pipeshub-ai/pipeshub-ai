"""A question that opens with a quoted excerpt, split as anyone but its author may read it.

The web app writes the excerpt into the question itself. The rule is Node's ``splitQuotedSelection``
(``quoted-selection.ts``); ``contracts/harness/vectors/quoted-selection.json`` holds both to it.
"""

from __future__ import annotations

from typing import Final, NamedTuple

HEADER: Final = 'Quoted excerpt:\n"""\n'
FOOTER: Final = '\n"""\n\n'


class QuotedQuestion(NamedTuple):
    # ``None``: the question quotes nothing.
    excerpt: str | None
    # The author's own words, which anyone who may see the question may read.
    question: str


def split_quoted_selection(text: str) -> QuotedQuestion:
    """The question's own words follow the last closing mark: an excerpt can hold the mark itself, so the first one is
    not where it ends. One that never closes, or ends with the mark (a stored question is trimmed), has none."""
    if not text.startswith(HEADER):
        return QuotedQuestion(None, text)
    body = text[len(HEADER) :]
    close = -1 if body.rstrip().endswith(FOOTER.rstrip()) else body.rfind(FOOTER)
    return QuotedQuestion(body, "") if close < 0 else QuotedQuestion(body[:close], body[close + len(FOOTER) :])


__all__ = ["FOOTER", "HEADER", "QuotedQuestion", "split_quoted_selection"]
