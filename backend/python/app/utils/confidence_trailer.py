"""The confidence trailer an answer ends with (``---`` / ``Confidence: High``): what the loop's finalizer, an engine's
answer and ``repair_diff_blocks`` all parse.

Imports only ``re``: an engine worker runs it on its event loop at the end of a run, where loading the legacy
streaming module (langchain and every provider SDK) once starved the lease renewal.
"""

from __future__ import annotations

import re

# The confidence trailer asked for by `agent_loop/prompt_builder.py`'s
# `_ANSWER_CONFIDENCE` and `modules/qna/prompt_templates.py`. Matched leniently
# because a trailer that fails to parse is not a missing indicator — it is the
# raw `Confidence: High` line rendered to the user as part of the answer. Models
# routinely drop the `---` rule entirely, bold the label (`**Confidence:** High`),
# or separate with a dash, so the rule is optional and emphasis is skipped
# wherever it can appear.
_CONFIDENCE_LINE_RE = re.compile(
    r"^[ \t*_]*confidence(?:[ \t]+(?:level|score))?[ \t*_]*[:\-\u2013][ \t*_]*"
    r"(very[ \t]+high|high|medium|low)[ \t*_]*[.!]?[ \t*_]*$",
    re.IGNORECASE,
)

# Every shape `_CONFIDENCE_LINE_RE` accepts, with emphasis/whitespace squashed
# out, so a streaming caller can ask "could this line still become a trailer?"
# by prefix — `re` has no partial-match mode.
_CONFIDENCE_TRAILER_FORMS = tuple(
    f"confidence{separator}{level}"
    for separator in (":", "-", "\u2013", "level:", "score:")
    for level in ("veryhigh", "high", "medium", "low")
)
_EMPHASIS_AND_SPACE_RE = re.compile(r"[*_\s]+")


def _canonical_confidence_level(raw: str) -> str:
    """`"very  high"` / `"HIGH"` -> `"Very High"` / `"High"`, so the frontend
    gets one spelling regardless of how the model cased or spaced it."""
    return " ".join(word.capitalize() for word in raw.split())


def _is_horizontal_rule(line: str) -> bool:
    """A markdown rule line (`---`, `***`, `___`) including the partial forms a
    streaming caller sees (`-`, `--`). A `- item` bullet has other characters,
    so it never matches."""
    stripped = line.strip()
    return bool(stripped) and not stripped.strip("-*_ \t")


def parse_confidence_from_answer(answer: str) -> tuple[str, str | None]:
    """Split the trailing confidence line (plus the optional markdown rule above
    it) off `answer`, returning `(clean_answer, level)`. `level` is `None` and
    `answer` comes back untouched when the last non-blank line is not a
    confidence line — the trailer only counts at the very end, never mid-body."""
    lines = answer.split("\n")
    end = len(lines)
    while end > 0 and not lines[end - 1].strip():
        end -= 1
    if end == 0:
        return answer, None

    match = _CONFIDENCE_LINE_RE.match(lines[end - 1])
    if match is None:
        return answer, None

    cut = end - 1
    while cut > 0 and not lines[cut - 1].strip():
        cut -= 1
    if cut > 0 and _is_horizontal_rule(lines[cut - 1]):
        cut -= 1
    return "\n".join(lines[:cut]).rstrip(), _canonical_confidence_level(match.group(1))


def _could_become_confidence_line(line: str) -> bool:
    """True when `line` is the start of a confidence line, complete or not:
    `""`, `"Conf"`, `"**Confidence:"`, `"Confidence: Med"`, ..."""
    # Its start alone rules out nearly every line, and a caller asks again with each token added to a long one.
    return _fits_a_trailer_form(line[:40]) and _fits_a_trailer_form(line)


def _fits_a_trailer_form(start: str) -> bool:
    squashed = _EMPHASIS_AND_SPACE_RE.sub("", start).lower().rstrip(".!")
    return not squashed or any(form.startswith(squashed) for form in _CONFIDENCE_TRAILER_FORMS)


def strip_partial_confidence_trailer(text: str) -> str:
    """Hide a still-being-generated confidence trailer.

    `parse_confidence_from_answer` only matches the COMPLETE trailer, which is
    all a caller finalizing a finished answer needs. A caller streaming the
    model's own tokens live (`agent_loop/answer_streamer.py`) sees the trailer
    arrive a few characters at a time and would flash every partial state on
    screen, so it also has to drop the incomplete forms.

    Only the final line is considered (plus a rule/blank lines above it), and
    only while it could still become a confidence line — real content after a
    rule, or a `- ` list item, is left alone.
    """
    lines = text.split("\n")
    cut = len(lines) - 1
    if _could_become_confidence_line(lines[cut]):
        while cut > 0 and not lines[cut - 1].strip():
            cut -= 1
        if cut > 0 and _is_horizontal_rule(lines[cut - 1]):
            cut -= 1
    elif not _is_horizontal_rule(lines[cut]):
        return text

    # Nothing but trailing whitespace so far — no trailer to hide yet, and
    # trimming it would churn the streamed text on every newline token.
    if all(not line.strip() for line in lines[cut:]):
        return text
    return "\n".join(lines[:cut]).rstrip()
