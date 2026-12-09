"""What a regular expression costs to hold, worked out from the pattern alone (G-148).

The gateway keeps the programs it compiles for ``pattern`` in a cache with a memory budget (``rust_patterns``). The
cost charged for a program must not depend on anything but the pattern: not on how much memory the process
happened to grow while compiling it (the allocator reuses freed pages, so that reads zero after a churn, and reads
whatever a second thread allocated meanwhile), and not on what was compiled before it. Otherwise one schema is
accepted by one replica and refused by another, and the budget bounds nothing.

The Rust engine behind pydantic-core does not report the size of a compiled program, so this module estimates it. The
estimate is an upper bound on the compiled size, not a prediction of it: each construct is charged what the engine
spends on the largest form of it, counted repeats multiply their atom, and alternatives add up. The unit costs
below were measured by finding, for each atom, the largest ``atom{N}`` the engine still compiles under its 10 MiB
limit (see ``tests/unit/harness_core/gateway/test_g148_pattern_cost.py``, which repeats the measurement and fails if
an engine upgrade makes an atom dearer than its entry here).

The estimate reads the common syntax only (escapes, classes, groups, alternation, counted repeats and flags). It
never raises and never recurses on the pattern's nesting: it is run on patterns that no engine has accepted yet.
"""

from __future__ import annotations

from typing import Final

# Bytes a program holds per atom once it has matched (resident memory in a fresh process, for 24 distinct patterns of
# each shape; a counted repeat of an atom holds that many copies), rounded up by about a tenth.
_LITERAL: Final = 90
_LITERAL_FOLDED: Final = 160  # `(?i)a`: two cases
_LITERAL_FOLDED_NON_ASCII: Final = 1_000
_ANY: Final = 1_600  # `.` and any negated class: the whole of Unicode
_WORD: Final = 83_000  # `\w`, `\W`, `[\w.-]`
_DIGIT: Final = 7_300  # `\d`, `\D`
_SPACE: Final = 1_400  # `\s`, `\S`
_PROPERTY: Final = 83_000  # `\p{L}`: the dearest property measured (`\p{Greek}` holds a twentieth of it)
_ANCHOR: Final = 130  # `^`, `$`, `\b`
_CLASS_BASE: Final = 64
_CLASS_ITEM: Final = 32
_CLASS_ITEM_NON_ASCII: Final = 96
_POSIX: Final = 300
_FOLD_CLASS_FACTOR: Final = 6  # `(?i)[a-z]` against `[a-z]`
# What a program with no repeats holds: the engine's own bookkeeping.
_BASE: Final = 8_192
_MAX_REPEAT: Final = 10**9

_CLASS_ESCAPES: Final = {"w": _WORD, "W": _WORD, "d": _DIGIT, "D": _DIGIT, "s": _SPACE, "S": _SPACE}
_ANCHOR_ESCAPES: Final = frozenset("bBAzZG<>")


class _Frame:
    """One open group: the cost of its finished alternatives, of the one being read, and of its last atom."""

    __slots__ = ("done", "folded", "last", "seq")

    def __init__(self, *, folded: bool) -> None:
        self.done = 0
        self.seq = 0
        self.last = 0
        self.folded = folded


def _skip_property(pattern: str, at: int) -> int:
    """The index after a ``\\p``/``\\P`` escape whose letter is at ``at``."""
    at += 1
    if at < len(pattern) and pattern[at] == "{":
        end = pattern.find("}", at)
        return len(pattern) if end < 0 else end + 1
    return at + 1


def _class(pattern: str, start: int, *, folded: bool) -> tuple[int, int]:
    """The cost of the bracketed class that opens at ``start`` and the index after it."""
    at = start + 1
    negated = at < len(pattern) and pattern[at] == "^"
    if negated:
        at += 1
    cost = _CLASS_BASE
    first = True
    while at < len(pattern):
        char = pattern[at]
        if char == "]" and not first:
            at += 1
            break
        first = False
        if char == "[":
            if pattern.startswith("[:", at) and (end := pattern.find(":]", at)) >= 0:
                cost += _POSIX
                at = end + 2
                continue
            inner, at = _class(pattern, at, folded=False)
            cost += inner
            continue
        if char == "\\" and at + 1 < len(pattern):
            kind = pattern[at + 1]
            if kind in "pP":
                cost += _PROPERTY
                at = _skip_property(pattern, at + 1)
                continue
            cost += _CLASS_ESCAPES.get(kind, _CLASS_ITEM)
            at += 2
            continue
        wide = not char.isascii()
        if at + 2 < len(pattern) and pattern[at + 1] == "-" and pattern[at + 2] != "]":
            wide = wide or not pattern[at + 2].isascii()
            at += 3
        else:
            at += 1
        cost += _CLASS_ITEM_NON_ASCII if wide else _CLASS_ITEM
    if folded:
        cost *= _FOLD_CLASS_FACTOR
    return (max(cost, _ANY) if negated else cost), at


def _count(digits: str) -> int:
    """The number a run of ASCII digits spells, at most ``_MAX_REPEAT`` (a longer run is not turned into an int)."""
    significant = digits.lstrip("0")
    return min(int(significant), _MAX_REPEAT) if 0 < len(significant) <= 18 else (0 if not significant else _MAX_REPEAT)


def _repeat(pattern: str, at: int) -> tuple[int, int] | None:
    """The number of copies a ``{n}``, ``{n,}`` or ``{n,m}`` at ``at`` asks for and the index after it, or ``None``
    when the brace is not a repeat (the engine reads it as a literal then)."""
    end = pattern.find("}", at)
    if end < 0:
        return None
    low, comma, high = pattern[at + 1 : end].partition(",")
    low, high = low.strip(), high.strip()
    if not low.isascii() or not low.isdigit() or (comma and high and not (high.isascii() and high.isdigit())):
        return None
    first = _count(low)
    if not comma:
        copies = first
    elif high:
        copies = _count(high)
    else:
        copies = first + 1
    return max(copies, 1), end + 1


def _flags(pattern: str, at: int) -> tuple[int, bool | None, bool] | None:
    """Read a ``(?flags)`` or ``(?flags:`` group at ``at``: the index after its header, the case folding it sets
    (``None`` for no change), and whether it opens a group (``:``) rather than only setting flags (``)``)."""
    end = at + 2
    folded: bool | None = None
    negate = False
    while end < len(pattern) and pattern[end] in "imsUuxR-":
        if pattern[end] == "-":
            negate = True
        elif pattern[end] == "i":
            folded = not negate
        end += 1
    if end < len(pattern) and pattern[end] in ":)":
        return end + 1, folded, pattern[end] == ":"
    return None


def _group_header(pattern: str, at: int, *, folded: bool) -> tuple[int, bool] | tuple[None, None]:
    """The index after the header of the group that opens at ``at`` and the folding inside it. ``(None, None)`` for
    a ``(?flags)`` that only sets flags for the rest of the current group (the caller handles that)."""
    if not pattern.startswith("(?", at):
        return at + 1, folded
    flags = _flags(pattern, at)
    if flags is not None:
        after, change, opens = flags
        if not opens:
            return None, None
        return after, folded if change is None else change
    for opener in ("(?P<", "(?<", "(?'"):
        if pattern.startswith(opener, at) and not pattern.startswith("(?<=", at) and not pattern.startswith("(?<!", at):
            end = pattern.find(">" if opener != "(?'" else "'", at + len(opener))
            return (len(pattern) if end < 0 else end + 1), folded
    return min(at + 3, len(pattern)), folded  # `(?:`, `(?=`, `(?!`, `(?<=`, `(?<!`


def estimate_bytes(pattern: str) -> int:
    """An upper bound, in bytes, on the compiled size of ``pattern`` (see the module docstring)."""
    stack = [_Frame(folded=False)]
    at = 0
    size = len(pattern)

    def commit(frame: _Frame, cost: int) -> None:
        frame.seq += cost
        frame.last = cost

    while at < size:
        frame = stack[-1]
        char = pattern[at]
        if char == "\\" and at + 1 < size:
            kind = pattern[at + 1]
            if kind in "pP":
                commit(frame, _PROPERTY)
                at = _skip_property(pattern, at + 1)
            elif kind in _CLASS_ESCAPES:
                commit(frame, _CLASS_ESCAPES[kind])
                at += 2
            elif kind in _ANCHOR_ESCAPES:
                commit(frame, _ANCHOR)
                at += 2
            elif kind in "xuU" and at + 2 < size and pattern[at + 2] == "{":
                end = pattern.find("}", at)
                commit(frame, _LITERAL_FOLDED_NON_ASCII if frame.folded else _LITERAL)
                at = size if end < 0 else end + 1
            else:
                commit(frame, _LITERAL_FOLDED if frame.folded else _LITERAL)
                at += 2
        elif char == "[":
            cost, at = _class(pattern, at, folded=frame.folded)
            commit(frame, cost)
        elif char == "(":
            after, folded = _group_header(pattern, at, folded=frame.folded)
            if after is None or folded is None:
                flags = _flags(pattern, at)
                if flags is not None and flags[1] is not None:
                    frame.folded = flags[1]
                at = flags[0] if flags is not None else at + 1
                continue
            stack.append(_Frame(folded=folded))
            at = after
        elif char == ")":
            if len(stack) > 1:
                closed = stack.pop()
                commit(stack[-1], closed.done + closed.seq)
            at += 1
        elif char == "|":
            frame.done += frame.seq
            frame.seq = 0
            frame.last = 0
            at += 1
        elif char in "*?+":
            if char == "+":
                frame.seq += frame.last
                frame.last *= 2
            at += 1
            if at < size and pattern[at] == "?":
                at += 1
        elif char == "{" and (spec := _repeat(pattern, at)) is not None:
            copies, at = spec
            frame.seq += frame.last * (copies - 1)
            frame.last *= copies
            if at < size and pattern[at] == "?":
                at += 1
        elif char == ".":
            commit(frame, _ANY)
            at += 1
        elif char in "^$":
            commit(frame, _ANCHOR)
            at += 1
        else:
            wide = not char.isascii()
            if frame.folded:
                commit(frame, _LITERAL_FOLDED_NON_ASCII if wide or char.isalpha() and wide else _LITERAL_FOLDED if char.isalpha() else _LITERAL)
            else:
                commit(frame, _LITERAL)
            at += 1
    while len(stack) > 1:
        closed = stack.pop()
        commit(stack[-1], closed.done + closed.seq)
    root = stack[0]
    return root.done + root.seq + _BASE
