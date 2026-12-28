"""A question that opens with a quoted excerpt, split as anyone but its author may read it.

The web app writes the excerpt into the question itself. The rule is Node's ``splitQuotedSelection``
(``quoted-selection.ts``); ``contracts/harness/vectors/quoted-selection.json`` holds both to it.
"""

from __future__ import annotations

from typing import Final, NamedTuple

from harness_core.context.thread_text import typed_question

HEADER: Final = 'Quoted excerpt:\n"""\n'
FOOTER: Final = '\n"""\n\n'
# What Node's ``trim`` takes. Python's own ``rstrip`` leaves U+FEFF and takes a few characters that ``trim`` leaves.
_NODE_WHITESPACE: Final = (
    "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000\ufeff"
)


class QuotedQuestion(NamedTuple):
    # ``None``: the question quotes nothing.
    excerpt: str | None
    # The author's own words, which anyone who may see the question may read.
    question: str


def split_quoted_selection(text: str) -> QuotedQuestion:
    """The question's own words follow the last closing mark: an excerpt can hold the mark itself, so the first one is
    not where it ends. One that never closes, or ends with the mark (a stored question is trimmed), has none.
    What a Slack thread says before a question of the bot's (``typed_question``) is left out alike."""
    typed = typed_question(text)
    if typed != text:
        return QuotedQuestion(text[: len(text) - len(typed)], split_quoted_selection(typed).question)
    if not text.startswith(HEADER):
        return QuotedQuestion(None, text)
    body = text[len(HEADER) :]
    close = -1 if body.rstrip(_NODE_WHITESPACE).endswith(FOOTER.rstrip()) else body.rfind(FOOTER)
    return QuotedQuestion(body, "") if close < 0 else QuotedQuestion(body[:close], body[close + len(FOOTER) :])


__all__ = ["FOOTER", "HEADER", "QuotedQuestion", "split_quoted_selection"]
