"""Text from a source, shown to a model inside a record without being read as the record's own structure."""

from __future__ import annotations

import re
import unicodedata

from app.utils.jinja_templates import one_line

#: The tags the app puts around text for a model. ``test_inert_text`` fails when the code writes one that is not here.
TAGS = frozenset({
    "record", "linked_record", "record_name", "context_note", "untrusted_web_content", "quoted-data", "repository-file",
    "file_content", "file_path", "pipeshub_instructions", "output_format", "tool_call", "system-reminder", "current_request",
    "request_interpretation",
})
#: Those that are ordinary words too: ``List<Task>`` is somebody's code, so an opening one counts only on its own.
WORD_TAGS = frozenset({
    "context", "instructions", "query", "task", "doc", "document", "passage", "memory", "remembered", "examples", "think",
})

_OWN, _WORDS, _ANY = ("|".join(sorted(names)) for names in (TAGS, WORD_TAGS, TAGS | WORD_TAGS))
_END = r"(?![\w-]|\.\w)"
_REF_ID = r"(?:[0-9a-f]{12,}|\d+)"
#: Each group is where a dot goes. The ref forms are the ones ``engine_citations`` and ``citations`` read: ``[7|ref1]``,
#: ``[ref1]``, ``](ref1)`` and ``https://ref1.xyz``.
_STRUCTURE = re.compile(
    rf"(<)(?=\|?(?:{_OWN}){_END}|\s*/\s*(?:{_ANY}){_END}|\s+(?:{_OWN}){_END}[^<>]*>)"
    r"|(<)(?=\|[^<>|\s]{1,80}\|>)"  # a model's own control tokens, <|im_start|>
    rf"|(?<!\w)(<)(?=\|?(?:{_WORDS}){_END}|\s+(?:{_WORDS})(?:\s[^<>]*)?/?>)"
    rf"|\[\s*\d+\s*\|\s*(ref)(?=\s*{_REF_ID})"
    rf"|(?:\[|\d\s*\|)\s*(ref)(?=\s*{_REF_ID}\s*[\],])"
    rf"|\]\(\s*[<#]?(?:https?:)?(?://)?(ref)(?=[ _:#-]?{_REF_ID})"
    rf"|(?<![\w.-])(ref)(?={_REF_ID}\.xyz(?![\w-]|\.\w))"
)
#: Brackets that read as square ones and that NFKC keeps.
_BRACKETS = str.maketrans("【〔⟦】〕⟧", "[[[]]]")


def _as_read(text: str) -> tuple[str, list[int]]:
    """``text`` as a reader sees it (one case, one width, no invisible characters), and where each character ends in ``text``."""
    seen: list[str] = []
    ends: list[int] = []
    for end, char in enumerate(text, 1):
        if unicodedata.category(char) in ("Cc", "Cf", "Mn", "Me"):
            continue
        for folded in unicodedata.normalize("NFKC", char).lower().translate(_BRACKETS):
            seen.append(folded)
            ends.append(end)
    return "".join(seen), ends


def inert_line(text: str) -> str:
    """``text`` on one line, with a dot inside whatever would read as a tag or a citation of the app; else unchanged."""
    text = " ".join(text.split())
    view, ends = _as_read(text)
    out: list[str] = []
    done = 0
    for match in _STRUCTURE.finditer(view):
        at = ends[match.end(match.lastindex or 0) - 1]
        out += (text[done:at], "·")
        done = at
    return one_line("".join([*out, text[done:]]))
