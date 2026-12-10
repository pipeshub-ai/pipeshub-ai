"""Make the unified diffs in an answer apply.

Models write a diff's code lines correctly far more often than its hunk headers: the ``@@ -a,b +c,d @@`` line counts
are typed before the body and are often off by one or two, and then ``git apply`` and ``patch`` reject the whole diff
(on SWE-bench Lite a third of hunks, 89 of 300 answers). ``repair_diff_blocks`` recounts each header from its body and
drops hunks with no body, inside closed fenced ``diff``/``patch`` blocks only. No line of code is changed: a body line
keeps its text, and only an empty line inside a hunk gets the single space a blank context line needs. A hunk ends at
the first line that cannot be part of one (prose, or the answer's ``---``/``Confidence:`` trailer written inside the
fence), so such text is never counted into it. A trailer that is all that follows a diff's last hunk inside the fence is
dropped: copied with the patch, it corrupts it. Prose, and anything after the closing fence, is never dropped.
"""

from __future__ import annotations

import re

from app.utils.confidence_trailer import parse_confidence_from_answer

# A fence opener (up to three spaces, then three or more backticks or tildes, then the info string). A block closes at a
# line of the same marker at least as long, then only spaces or tabs; a diff block is a backtick block at column 0
# whose info string starts with the word diff or patch. A backtick opener's info string has no backtick (CommonMark):
# such a line is inline code, not a fence.
_OPEN = re.compile(r"^( {0,3})(`{3,}|~{3,})(.*)$")
_DIFF_INFO = re.compile(r"^[ \t]*(?:diff|patch)(?:[ \t]|$)")
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$")
_FILE_META = ("index ", "new file mode", "deleted file mode", "old mode", "new mode", "similarity index", "rename ")


def repair_diff_blocks(text: str) -> str:
    """``text`` with every closed diff block's hunk headers made to match their bodies. An unclosed block (still
    streaming) and text outside diff blocks are returned as they are."""
    if "```" not in text or "@@" not in text:
        return text
    lines = text.split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        fence = _fence_at(lines, i)
        if fence is None:
            out.append(lines[i])
            i += 1
            continue
        (indent, marker, info), end = fence
        if end is None:  # still streaming: the block, and everything after it, is left as it is
            out += lines[i:]
            break
        body = lines[i + 1 : end]
        # Only a top-level diff block: one written inside another block (an example) is that block's text.
        if not indent and marker[0] == "`" and _DIFF_INFO.match(info) and body:
            body = _repair_diff("\n".join(body)).split("\n")
        out += [lines[i], *body, lines[end]]
        i = end + 1
    return "\n".join(out)


def ends_inside_open_fence(text: str) -> bool:
    """``text`` ends inside a fenced block that has no closing fence: its last lines are that block's text."""
    lines = text.split("\n")
    i = 0
    while i < len(lines):
        fence = _fence_at(lines, i)
        if fence is None:
            i += 1
        elif fence[1] is None:
            return True
        else:
            i = fence[1] + 1
    return False


def _fence_at(lines: list[str], i: int) -> tuple[tuple[str, str, str], int | None] | None:
    """The fence opened at ``lines[i]`` (indent, marker, info) and the index of its closing line (``None``: unclosed);
    ``None`` when ``lines[i]`` opens no fence."""
    opener = _OPEN.match(lines[i])
    if not opener or (opener.group(2)[0] == "`" and "`" in opener.group(3)):
        return None
    marker = opener.group(2)
    closer = re.compile(r"^ {0,3}" + re.escape(marker[0]) + "{" + str(len(marker)) + r",}[ \t]*$")
    return opener.groups(), next((k for k in range(i + 1, len(lines)) if closer.match(lines[k])), None)


def _repair_diff(diff: str) -> str:
    lines = diff.split("\n")
    out: list[tuple[str, bool]] = []  # (line, part of a hunk body)
    i = 0
    while i < len(lines):
        m = _HUNK.match(lines[i])
        if not m:
            out.append((lines[i], False))
            i += 1
            continue
        declared_old, declared_new = int(m.group(2) or 1), int(m.group(4) or 1)
        body: list[str] = []
        i += 1
        while i < len(lines) and _is_body_line(lines[i]) and not _starts_section(lines, i, body, declared_old, declared_new):
            body.append(lines[i])
            i += 1
        after: list[str] = []
        # Not hunk lines: blank separators, and a "---" rule the answer's confidence trailer starts, which a model
        # sometimes writes inside the fence. "---" is also the deletion of a line "--": it is the rule only when the
        # header does not count it (old count off, or with text after it either count off); and at most one goes, so
        # a deletion above a rule stays.
        text_follows = i < len(lines) and not _is_body_line(lines[i]) and not lines[i].startswith(("@@ ", "diff --git "))
        while body and (body[-1] == "" or (body[-1] == "---" and "---" not in after and _is_extra_rule(body, declared_old, declared_new, text_follows=text_follows))):
            after.insert(0, body.pop())
        if not body:
            continue  # a header with nothing under it is not a hunk; patch reports the diff malformed
        body = [b or " " for b in body]  # an empty line inside a hunk is a blank context line that lost its space
        old, new = _counts(body)
        out.append((_header(m, old, new), False))
        out += [(b, True) for b in body] + [(a, False) for a in after]
    last = max((k for k, (_, in_hunk) in enumerate(out) if in_hunk), default=None)
    if last is not None and _is_confidence_trailer("\n".join(line for line, _ in out[last + 1 :])):
        del out[last + 1 :]  # only a trailer after the last hunk, which git apply would read as part of the patch
    return "\n".join(_drop_empty_files(out))


def _is_extra_rule(body: list[str], declared_old: int, declared_new: int, *, text_follows: bool) -> bool:
    old, new = _counts(body)
    return old != declared_old or (text_follows and new != declared_new)


def _counts(body: list[str]) -> tuple[int, int]:
    return sum(1 for b in body if b[:1] in (" ", "-")), sum(1 for b in body if b[:1] in (" ", "+"))


def _is_confidence_trailer(text: str) -> bool:
    """``text`` is the answer's confidence trailer and nothing else (the loop's own parser decides what one is)."""
    rest, level = parse_confidence_from_answer(text)
    return level is not None and not rest.strip()


def _is_body_line(line: str) -> bool:
    """A line a hunk can hold; anything else (prose, a trailer) ends the hunk."""
    return line == "" or line[0] in (" ", "-", "+", "\\")


def _starts_section(lines: list[str], i: int, body: list[str], declared_old: int, declared_new: int) -> bool:
    """A new hunk or file. A ``--- ``/``+++ `` pair is a file header when it names a file (both sides the same path
    under any one leading directory, or ``/dev/null``) and a hunk, another file or the end of the block follows; or,
    followed by a hunk, when the current hunk has no room left. Otherwise it is a line ``-- old`` replaced by
    ``++ new`` inside the hunk."""
    line = lines[i]
    if line.startswith(("@@ ", "diff --git ")):
        return True
    if not (line.startswith("--- ") and i + 1 < len(lines) and lines[i + 1].startswith("+++ ")):
        return False
    names = _names_a_file(line[4:], lines[i + 1][4:])
    following = lines[i + 2] if i + 2 < len(lines) else None
    if following is not None and following.startswith("@@ "):
        if names:
            return True
        old, new = _counts(body)
        return old >= declared_old and new >= declared_new
    # A file header with no hunk under it (an empty file section): it ends the hunk, and _drop_empty_files removes it.
    if not (names and (following is None or following.startswith(("--- ", "diff --git ")) or not _is_body_line(following))):
        return False
    # Not a pair without git's a/ b/ prefixes while the hunk still owes both lines: then it is "-- x" replaced by
    # "++ x" (git applies it so). Counted only here, so a hunk of many such pairs stays linear.
    if not _git_header(line[4:], lines[i + 1][4:]):
        old, new = _counts(body)
        if old < declared_old and new < declared_new:
            return False
    return True


def _git_header(old: str, new: str) -> bool:
    old, new = old.split("\t")[0].strip(), new.split("\t")[0].strip()
    return "/dev/null" in (old, new) or (old.startswith("a/") and new.startswith("b/"))


def _names_a_file(old: str, new: str) -> bool:
    old, new = old.split("\t")[0].strip(), new.split("\t")[0].strip()
    if "/dev/null" in (old, new):
        return True
    if old.removeprefix("a/") == new.removeprefix("b/"):
        return True
    # Other prefixes name the same file too (old/g.py and new/g.py).
    return "/" in old and "/" in new and old.split("/", 1)[1] == new.split("/", 1)[1]


def _header(m: re.Match[str], old: int, new: int) -> str:
    """The header with these counts; an omitted count stays omitted when it is right (it means 1)."""
    old_start, old_n, new_start, new_n, tail = m.groups()
    if old == int(old_n or 1) and new == int(new_n or 1):
        return m.group(0)
    return f"@@ -{old_start},{old} +{new_start},{new} @@{tail}"


def _drop_empty_files(lines: list[tuple[str, bool]]) -> list[str]:
    """Remove a ``---``/``+++`` file header (and its ``diff --git``/index lines) whose hunks were all dropped. Lines
    inside a hunk body are never a file header."""
    out: list[tuple[str, bool]] = []
    for k, (line, in_hunk) in enumerate(lines):
        out.append((line, in_hunk))
        if in_hunk or not line.startswith("+++ ") or len(out) < 2:
            continue
        prev, prev_in_hunk = out[-2]
        has_hunk = k + 1 < len(lines) and lines[k + 1][0].startswith("@@ ")
        if prev.startswith("--- ") and not prev_in_hunk and not has_hunk:
            del out[-2:]
            while out and not out[-1][1] and out[-1][0].startswith(_FILE_META):
                out.pop()
            if out and not out[-1][1] and out[-1][0].startswith("diff --git "):
                out.pop()
    return [line for line, _ in out]
