"""The standing layer's write rule (memory v2 F, ADR-MEM-06 E6): untrusted text never writes standing memory.

A standing memory (a ``preference``: a directive pushed into every later run without a match) is the one memory a run
reads as an instruction about how to work. Pasted or quoted text in the person's own message is first-party by its
label, so without this rule an instruction hidden in a pasted email could become a directive the person never wrote.

Code finds the quoted ranges of the turn's message (``quoted_ranges``) by structure: fenced blocks, ``>`` lines,
forwarded or replied mail (to the end of the message), quoted spans of four or more words, and what a Slack thread says
before the question. A directive is kept
only when the person typed its words (``untrusted_directive``): none of its words is quoted only, and at least half of
them are typed; a fact only when none of its words is quoted only (``quoted_only``), since the model picks the kind. The after-turn pass is shown the typed text alone (``typed_text``). Nothing here can see an attachment,
a tool result or an earlier turn, which the second half of the rule covers, and an unmarked paste with no structure is
read as typed: no entry point sends paste marks yet (E17). Every directive a run proposes still waits for the person
(Node's settlement), so what slips through is seen before it is ever pushed.
"""

from __future__ import annotations

import re
import unicodedata
from typing import TYPE_CHECKING, Final

from harness_core.context.thread_text import typed_question
from harness_core.memories.types import MemoryRefused

if TYPE_CHECKING:
    from collections.abc import Sequence

    from harness_core.memories.ports import MemorySource
    from harness_core.memories.types import (
        ForgetApproval,
        MemoryProposal,
        MemoryScope,
        ProposedMemory,
        RecalledMemory,
    )

UNTRUSTED_SOURCE: Final = "MEMORY_UNTRUSTED_SOURCE"
LEFT_OUT: Final = "[quoted text left out]"
# A quoted span this long is someone else's words; a shorter one is usually a name ("call me \"Abhi\"").
MIN_QUOTED_WORDS: Final = 4
# The share of a directive's words the person must have typed.
MIN_TYPED_SHARE: Final = 0.5

_FENCE = re.compile(r"^[ \t]*(`{3,}|~{3,})")
# A fence closes only on a line of the same character, at least as long, and nothing after it.
# `\s` and not `[ \t]`: a line of a message with CRLF endings ends in "\r".
_CLOSING_FENCE = re.compile(r"^[ \t]*(`{3,}|~{3,})\s*$")
_BLOCKQUOTE = re.compile(r"^[ \t]*>")
# A forwarded or replied mail: everything from its marker on is the mail.
_MAIL_MARKER = re.compile(
    r"^[ \t]*(?:-{2,}[ \t]*(?:forwarded|original)[ \t]+message[ \t]*-{2,}|begin forwarded message:|on .{1,200} wrote:)\s*$",
    re.IGNORECASE,
)
_HEADER = re.compile(r"^[ \t]*(?:from|to|cc|bcc|subject|date|sent|reply-to):[ \t]*\S", re.IGNORECASE)
# Each opening quote and the marks that close it.
_CLOSERS: Final = {'"': '"', "“": "”", "«": "»", "„": "“”"}
# A name's symbols are part of it (C++, C#, Node.js, evil.com); sentence punctuation is not.
_TOKEN = re.compile(r"[^\W_]+(?:[+#]+|(?:[.'’@][^\W_]+)+)*")
# Scripts written without spaces between words: Han, Hiragana, Katakana, Thai, Lao, Khmer, Myanmar.
_UNSPACED_CHARS = r"\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u0e00-\u0eff\u1780-\u17ff\u1000-\u109f"
_UNSPACED = re.compile(f"([{_UNSPACED_CHARS}]+)")
_STOP_WORDS: Final = frozenset(
    (
        "a an and are as at be but by can could did do does for from had has have how i i'm if in into is it its me my "
        "of on or our please so than that the their them then there these they this to us was we were what when where "
        "which who why will with would you your user user's"
    ).split()
)
# How a directive is framed, not what it says: never counted either way.
_FRAME_WORDS: Final = frozenset(
    (
        "always never prefer prefers preferred preference like likes want wants wish should must use uses using "
        "answer answers reply replies respond response responses write writing keep make don't do not no"
    ).split()
)


def _lines(text: str) -> list[tuple[int, int, str]]:
    """Each line's start, end (past its newline) and text."""
    out: list[tuple[int, int, str]] = []
    start = 0
    for line in text.splitlines(keepends=True):
        out.append((start, start + len(line), line))
        start += len(line)
    return out


def quoted_ranges(text: str) -> list[tuple[int, int]]:
    """The ranges of ``text`` that are quoted or pasted, by structure; sorted, merged, deterministic."""
    # What a Slack thread says stands before the question: nothing in it reaches into what was typed after.
    lead = len(text) - len(typed_question(text))
    if lead:
        return _merged([(0, lead), *((s + lead, e + lead) for s, e in quoted_ranges(text[lead:]))])
    found: list[tuple[int, int]] = []
    lines = _lines(text)
    fence: int | None = None
    fence_mark = ""
    index = 0
    while index < len(lines):
        start, end, line = lines[index]
        if fence is not None:
            closing = _CLOSING_FENCE.match(line)
            if closing and closing.group(1)[0] == fence_mark[0] and len(closing.group(1)) >= len(fence_mark):
                found.append((fence, end))
                fence = None
        elif opening := _FENCE.match(line):
            fence, fence_mark = start, opening.group(1)
        elif _MAIL_MARKER.match(line) or (
            _HEADER.match(line) and index + 1 < len(lines) and _HEADER.match(lines[index + 1][2])
        ):
            found.append((start, len(text)))
            break
        elif _BLOCKQUOTE.match(line):
            found.append((start, end))
        index += 1
    if fence is not None:
        found.append((fence, len(text)))
    found.extend((s, e) for s, e in _quoted_spans(text) if len(_words(text[s:e])) >= MIN_QUOTED_WORDS)
    return _merged(found)


def _quoted_spans(text: str) -> list[tuple[int, int]]:
    """Each quote that opens and closes on one line, leftmost first, in one pass: each closing mark's next
    place (or its line's end) is remembered, so neither unclosed quotes nor a mark that never comes rescan the line."""
    spans: list[tuple[int, int]] = []
    next_mark: dict[str, int] = {}  # closing mark -> where it next is, or the line's end when it is not
    line_end = -1
    at = 0
    while at < len(text):
        if at > line_end:
            line_end = text.find("\n", at)
            line_end = len(text) if line_end < 0 else line_end
        closers = _CLOSERS.get(text[at])
        if closers is not None:
            # Each mark is cached on its own: one found nearby must not make a missing one be looked for again.
            for mark in closers:
                if next_mark.get(mark, -1) <= at:
                    found = text.find(mark, at + 1, line_end)
                    next_mark[mark] = line_end if found < 0 else found
            close = min(next_mark[mark] for mark in closers)
            if at + 1 < close < line_end:
                spans.append((at, close + 1))
                at = close + 1
                continue
        at += 1
    return spans


def _merged(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    merged: list[tuple[int, int]] = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def typed_text(text: str) -> str:
    """``text`` with each quoted range replaced by a fixed marker: what the person typed, and where they quoted."""
    parts: list[str] = []
    at = 0
    for start, end in quoted_ranges(text):
        parts += [text[at:start], f"{LEFT_OUT}\n" if text[start:end].endswith("\n") else LEFT_OUT]
        at = end
    parts.append(text[at:])
    return "".join(parts)


def _singular(term: str) -> str:
    """Plural endings only (Harman's S-stemmer, as Node's ``memoryTerms``): "emojis" meets "emoji"."""
    if len(term) <= 3 or not term.isalpha() or not term.endswith("s"):
        return term
    if term.endswith("ies") and not re.search(r"[ae]ies$", term):
        return term[:-3] + "y"
    if term.endswith("es") and not re.search(r"[aeo]es$", term):
        return term[:-1]
    if not re.search(r"[us]s$", term):
        return term[:-1]
    return term


def _words(text: str) -> list[str]:
    """Node's ``memoryTerms`` tokens, plus ``@`` inside a word (an address is one name); a run in a script written
    without spaces becomes its character pairs, so a Chinese or Japanese directive is judged like any other."""
    words: list[str] = []
    for match in _TOKEN.finditer(unicodedata.normalize("NFKC", text).casefold()):
        word = match.group(0).replace("’", "'")
        for run in _UNSPACED.split(word):
            if not run:
                continue
            if _UNSPACED.fullmatch(run):
                words += [run] if len(run) == 1 else [run[i : i + 2] for i in range(len(run) - 1)]
            else:
                words.append(run)
    return words


def terms(text: str) -> set[str]:
    """The words a memory is judged by: case, width and plurals aside; stop words and frame words left out."""
    found: set[str] = set()
    for word in _words(text):
        term = _singular(re.sub(r"'s$", "", word))
        if word not in _STOP_WORDS and term not in _STOP_WORDS and term not in _FRAME_WORDS:
            found.add(term)
    return found


def quoted_only(content: str, message: str) -> bool:
    """Whether a word of ``content`` is in a quoted range of ``message`` and nowhere in what the person typed."""
    typed = terms(typed_text(message))
    said_in_quotes = terms(" ".join(message[s:e] for s, e in quoted_ranges(message)))
    return bool(terms(content) & (said_in_quotes - typed))


def untrusted_directive(content: str, message: str) -> bool:
    """Whether a directive is not the person's own: a word of it is quoted only, or fewer than half of its words are
    typed. A directive with no word to judge is not the person's either."""
    words = terms(content)
    if not words or quoted_only(content, message):
        return True
    return len(words & terms(typed_text(message))) < MIN_TYPED_SHARE * len(words)


class StandingGuard:
    """A run's ``MemorySource`` that keeps nothing from quoted text and no directive the person did not type (E6).

    ``message``: the person's message of the turn; ``None`` when no person typed it (a child run, a run a schedule or
    trigger fired), where no directive is kept at all. A fact is refused only when a word of it is quoted only: the
    model picks the kind, and a fact is pushed unmatched too while the person holds few memories. The refusal's detail
    is the fixed code, never the quoted words (a tool result is journaled)."""

    def __init__(self, source: MemorySource, message: str | None) -> None:
        self._source = source
        self._message = message

    async def propose(self, proposal: MemoryProposal) -> ProposedMemory:
        message = self._message
        if proposal.kind == "preference":
            untrusted = message is None or untrusted_directive(proposal.content, message)
        else:
            untrusted = message is not None and quoted_only(proposal.content, message)
        if untrusted:
            raise MemoryRefused(UNTRUSTED_SOURCE)
        return await self._source.propose(proposal)

    async def recall(self) -> Sequence[RecalledMemory]:
        return await self._source.recall()

    async def known(self) -> Sequence[RecalledMemory]:
        return await self._source.known()

    async def search(self, query: str) -> Sequence[RecalledMemory]:
        return await self._source.search(query)

    async def turn_proposals(self) -> Sequence[RecalledMemory]:
        return await self._source.turn_proposals()

    async def forgettable(self, memory_id: str) -> MemoryScope:
        return await self._source.forgettable(memory_id)

    async def forget_approved(self, memory_id: str, approval: ForgetApproval) -> bool:
        return await self._source.forget_approved(memory_id, approval)


__all__ = [
    "LEFT_OUT",
    "UNTRUSTED_SOURCE",
    "StandingGuard",
    "quoted_only",
    "quoted_ranges",
    "terms",
    "typed_text",
    "untrusted_directive",
]
