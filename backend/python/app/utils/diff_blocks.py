"""Make the unified diffs in an answer apply.

Models write a diff's code lines correctly far more often than its hunk headers: the ``@@ -a,b +c,d @@`` line counts
are typed before the body and are often off by one or two, and then ``git apply`` and ``patch`` reject the whole diff
(on SWE-bench Lite a third of hunks, 89 of 300 answers). ``repair_diff_blocks`` recounts each header from its body and
drops hunks with no body, inside closed fenced ``diff``/``patch`` blocks only. No line of code is changed: a body line
keeps its text, and only an empty line inside a hunk gets the single space a blank context line needs. A hunk ends at
the first line that cannot be part of one (prose, or the answer's ``---``/``Confidence:`` trailer written inside the
fence), so such text is never counted into it.
"""

from __future__ import annotations

import re

_FENCE = re.compile(r"(^|\n)(```[ \t]*(?:diff|patch)[^\n]*\n)(.*?)(\n```)", re.S)
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$")
_FILE_META = ("index ", "new file mode", "deleted file mode", "old mode", "new mode", "similarity index", "rename ")


def repair_diff_blocks(text: str) -> str:
    """``text`` with every closed diff block's hunk headers made to match their bodies. An unclosed block (still
    streaming) and text outside diff blocks are returned as they are."""
    if "```" not in text or "@@" not in text:
        return text
    return _FENCE.sub(lambda m: m.group(1) + m.group(2) + _repair_diff(m.group(3)) + m.group(4), text)


def _repair_diff(diff: str) -> str:
    lines = diff.split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        m = _HUNK.match(lines[i])
        if not m:
            out.append(lines[i])
            i += 1
            continue
        body: list[str] = []
        i += 1
        while i < len(lines) and not _starts_section(lines, i) and _is_body_line(lines[i]):
            body.append(lines[i])
            i += 1
        after: list[str] = []
        # Not hunk lines: blank separators, and a "---" rule ending the block (the answer's confidence trailer,
        # which a model sometimes writes inside the fence). Kept as text after the hunk.
        while body and body[-1] in ("", "---") and (body[-1] == "" or i >= len(lines) or not _is_body_line(lines[i])):
            after.insert(0, body.pop())
        if not body:
            continue  # a header with nothing under it is not a hunk; patch reports the diff malformed
        body = [b or " " for b in body]  # an empty line inside a hunk is a blank context line that lost its space
        old = sum(1 for b in body if b[:1] in (" ", "-"))
        new = sum(1 for b in body if b[:1] in (" ", "+"))
        out.append(_header(m, old, new))
        out += body + after
    return "\n".join(_drop_empty_files(out))


def _is_body_line(line: str) -> bool:
    """A line a hunk can hold; anything else (prose, a trailer) ends the hunk."""
    return line == "" or line[0] in (" ", "-", "+", "\\")


def _starts_section(lines: list[str], i: int) -> bool:
    """A new hunk or file. ``--- `` alone is not one: a removed line whose text starts with ``-- `` looks the same."""
    line = lines[i]
    if line.startswith(("@@ ", "diff --git ")):
        return True
    return line.startswith("--- ") and i + 1 < len(lines) and lines[i + 1].startswith("+++ ")


def _header(m: re.Match[str], old: int, new: int) -> str:
    """The header with these counts; an omitted count stays omitted when it is right (it means 1)."""
    old_start, old_n, new_start, new_n, tail = m.groups()
    if old == int(old_n or 1) and new == int(new_n or 1):
        return m.group(0)
    return f"@@ -{old_start},{old} +{new_start},{new} @@{tail}"


def _drop_empty_files(lines: list[str]) -> list[str]:
    """Remove a ``---``/``+++`` pair (and its ``diff --git``/index lines) whose hunks were all dropped."""
    out: list[str] = []
    for k, line in enumerate(lines):
        out.append(line)
        has_hunk = k + 1 < len(lines) and lines[k + 1].startswith("@@ ")
        if line.startswith("+++ ") and len(out) >= 2 and out[-2].startswith("--- ") and not has_hunk:
            del out[-2:]
            while out and out[-1].startswith(_FILE_META):
                out.pop()
            if out and out[-1].startswith("diff --git "):
                out.pop()
    return out
