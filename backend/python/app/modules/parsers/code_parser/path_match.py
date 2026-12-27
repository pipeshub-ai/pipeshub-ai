"""Path matching that equals git's, for the exclude and include filters of the code connectors.

Two rules, both checked against real git in the tests:

* **Exclude** (gitignore semantics, ``PathMatcher``): a pattern ending in ``/`` applies to directories only; a pattern
  with a slash other than a trailing one is anchored at the repository root, one without matches a name at any depth;
  a directory that matches excludes everything below it. Every ancestor of a path is tested as a directory, without a
  trailing slash, then the path itself with its own type.
* **Include** (root-anchored glob pathspec, ``spec_selects`` / ``spec_viable``): a path is selected when the spec
  matches the path, or a directory above it, whole.

git matches **bytes** (``?`` and a character class are one byte, a name is compared byte for byte). The matchers here
compile to ``bytes`` patterns and match the UTF-8 form of a path, so a multi-byte name behaves as it does in git.

Only a grammar both sides read the same way is admitted (``refusal``): ``*``, ``?``, ``**`` as a whole segment, and
simple ASCII classes. Anything else (a backslash escape, a POSIX class, a star run that is not a whole ``**``
segment, ``^``, ``/`` or ``:`` or a non-ASCII character inside a class, an unterminated or reversed class) is refused
at save, because ``glob_regex`` and git read it differently. One pattern is one regex fragment; all patterns of a
family are joined into one alternation, so a path costs two regex calls per path segment, whatever the pattern count.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

__all__ = ["PathMatcher", "compile_all", "compile_spec", "refusal", "spec_refusal", "spec_selects", "spec_viable", "tokens_select", "tokens_viable"]

# Inside a class these mean something to one reader and not to the other: refused.
_BAD_IN_CLASS: Final = frozenset("][\\:/!^-")


class _Refused(ValueError):
    """The pattern uses a construct that is not admitted; the message says which."""


# Token kinds of one segment.
_LIT, _ANY, _STAR, _CLASS = "lit", "any", "star", "class"


@dataclass(frozen=True, slots=True)
class _Token:
    kind: str
    char: str = ""
    negated: bool = False
    items: tuple[tuple[str, str], ...] = ()


def _tokenise(segment: str) -> list[_Token]:
    """One segment's tokens; raises ``_Refused`` for a construct outside the admitted grammar."""
    tokens: list[_Token] = []
    i = 0
    while i < len(segment):
        ch = segment[i]
        if ch == "*":
            if tokens and tokens[-1].kind == _STAR:
                raise _Refused("a run of `*` that is not a whole `**` path segment")
            tokens.append(_Token(_STAR))
            i += 1
        elif ch == "?":
            tokens.append(_Token(_ANY))
            i += 1
        elif ch == "[":
            end = segment.find("]", i + 1)
            if end == -1:
                raise _Refused("an unterminated `[` class")
            body = segment[i + 1:end]
            negated = body.startswith("!")
            body = body[1:] if negated else body
            tokens.append(_class_token(body, negated=negated))
            i = end + 1
        else:
            tokens.append(_Token(_LIT, char=ch))
            i += 1
    return tokens


def _class_token(body: str, *, negated: bool) -> _Token:
    if not body:
        raise _Refused("an empty `[]` class")
    items: list[tuple[str, str]] = []
    j = 0
    while j < len(body):
        low = body[j]
        if ord(low) > 0x7E or ord(low) < 0x20:
            raise _Refused("a non-ASCII character inside a `[...]` class (git compares bytes there)")
        if low in _BAD_IN_CLASS:
            raise _Refused(f"`{low}` inside a `[...]` class")
        if j + 2 < len(body) and body[j + 1] == "-":
            high = body[j + 2]
            if ord(high) > 0x7E or ord(high) < 0x20 or high in _BAD_IN_CLASS:
                raise _Refused("an unsupported range end inside a `[...]` class")
            if low > high:
                raise _Refused("a reversed range inside a `[...]` class")
            items.append((low, high))
            j += 3
        elif j + 1 < len(body) and body[j + 1] == "-":
            raise _Refused("a range with no end inside a `[...]` class")
        else:
            items.append((low, low))
            j += 1
    return _Token(_CLASS, negated=negated, items=tuple(items))


def _segments(pattern: str) -> tuple[list[str], bool, bool]:
    """``(segments, anchored, dir_only)`` of an exclude pattern, after the general checks."""
    try:
        pattern.encode("utf-8")
    except UnicodeEncodeError as why:
        raise _Refused("a character that is not valid text (a lone surrogate)") from why
    if not pattern.strip("/") or not pattern.strip():
        raise _Refused("an empty pattern")
    if "//" in pattern:
        raise _Refused("an empty path segment (`//`), at the start, the end or inside")
    if pattern.startswith(("!", "#")):
        raise _Refused("a leading `!` or `#`")
    if "\\" in pattern:
        raise _Refused("a backslash")
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in pattern):
        raise _Refused("a control character")
    dir_only = pattern.endswith("/")
    body = pattern[:-1] if dir_only else pattern
    anchored = "/" in body
    segments = (body[1:] if body.startswith("/") else body).split("/")
    if any(s in (".", "..") for s in segments):
        raise _Refused("a `.` or `..` segment")
    return segments, anchored, dir_only


def refusal(pattern: str) -> str | None:
    """Why an exclude pattern is not admitted (named for the admin), or ``None`` when it is."""
    try:
        segments, _, _ = _segments(pattern)
        for seg in segments:
            if seg != "**":
                _tokenise(seg)
    except _Refused as why:
        return str(why)
    return None


def spec_refusal(spec: str) -> str | None:
    """Why an include spec is not admitted: the exclude grammar, and no ``:`` (git reads it as pathspec magic)."""
    if ":" in spec:
        return "a `:` (git reads it as pathspec magic)"
    return refusal(spec)


def _byte_class(token: _Token) -> bytes:
    body = "".join(re.escape(lo) if lo == hi else f"{re.escape(lo)}-{re.escape(hi)}" for lo, hi in token.items)
    # A class never matches `/` (git's WM_PATHNAME), whatever range it holds: `[.-0]` spans 0x2E to 0x30, which includes it.
    return (f"[^{body}/]" if token.negated else f"(?!/)[{body}]").encode("ascii")


def _segment_regex(segment: str) -> bytes:
    """A regex fragment (bytes) that matches exactly one path segment. ``*`` stays within the segment."""
    chunks: list[list[bytes]] = [[]]
    for token in _tokenise(segment):
        if token.kind == _STAR:
            chunks.append([])
        elif token.kind == _ANY:
            chunks[-1].append(b"[^/]")
        elif token.kind == _CLASS:
            chunks[-1].append(_byte_class(token))
        else:
            chunks[-1].append(re.escape(token.char.encode("utf-8")))
    parts = [b"".join(c) for c in chunks]
    if len(parts) == 1:
        return parts[0]
    # Each `*` but the last takes the earliest match of what follows it (atomic): linear, and exact for fixed-width chunks.
    middle = b"".join(b"(?>[^/]*?" + p + b")" for p in parts[1:-1])
    return parts[0] + middle + b"[^/]*" + parts[-1]


@dataclass(frozen=True, slots=True)
class _Tokens:
    """A pattern as a list of path-segment matchers: a compiled regex for one segment, or ``None`` for a ``**`` segment."""

    regexes: tuple[re.Pattern[bytes] | None, ...]

    @classmethod
    def of(cls, segments: Sequence[str]) -> _Tokens:
        return cls(tuple(None if s == "**" else re.compile(_segment_regex(s) + b"\\Z", re.S) for s in segments))


def _closure(tokens: _Tokens, states: set[int]) -> set[int]:
    """A ``**`` that is not the last segment may match no directory at all."""
    last = len(tokens.regexes) - 1
    work = list(states)
    while work:
        i = work.pop()
        if i < last and tokens.regexes[i] is None and (i + 1) not in states:
            states.add(i + 1)
            work.append(i + 1)
    return states


def _advance(tokens: _Tokens, states: set[int], part: bytes) -> set[int]:
    """The pattern positions reachable after one more path segment. ``len(regexes)`` is accepting and absorbing: a pattern
    that has matched a directory has matched everything below it. A last ``**`` needs one name, which this is.

    Linear: a set of at most ``len(regexes) + 1`` positions per path segment, whatever the number of ``**``.
    """
    n = len(tokens.regexes)
    out: set[int] = set()
    for i in states:
        if i == n:
            out.add(n)
            continue
        rx = tokens.regexes[i]
        if rx is None:
            out.add(n if i == n - 1 else i)  # swallows this directory and may swallow more
        elif rx.match(part):
            out.add(i + 1)
    return _closure(tokens, out)


def _accepting_prefixes(tokens: _Tokens, parts: list[bytes]) -> list[bool]:
    """For each ``j`` in 1..len(parts): whether the pattern matches the first ``j`` segments whole."""
    n = len(tokens.regexes)
    states = _closure(tokens, {0})
    accepted: list[bool] = []
    for part in parts:
        states = _advance(tokens, states, part)
        accepted.append(n in states)
    return accepted


def _pattern_tokens(segments: list[str], *, anchored: bool) -> _Tokens:
    """An unanchored pattern (no slash but a trailing one) matches a name at any depth: ``**/<name>``."""
    return _Tokens.of(segments if anchored else ["**", *segments])


class PathMatcher:
    """The admitted exclude patterns of one list.

    Patterns with no ``**`` are joined into alternations (one for names at any depth, one per number of segments for
    anchored paths), each in a directory-only and an any-type family. Patterns with ``**`` are walked segment by segment
    with a bounded set of positions. Either way a path costs time proportional to its depth times the pattern length, never
    exponential in the number of ``**`` (a hostile repository chooses its paths).
    """

    def __init__(self, patterns: Iterable[str]) -> None:
        names: dict[bool, list[bytes]] = {False: [], True: []}  # dir_only -> fragments, matched against one segment
        anchored_by_depth: dict[tuple[int, bool], list[bytes]] = {}
        self._globs: list[tuple[_Tokens, bool]] = []  # patterns with `**`: (tokens, dir_only)
        for pattern in patterns:
            segments, anchored, dir_only = _segments(pattern)
            for seg in segments:
                if seg != "**":
                    _tokenise(seg)
            if "**" in segments or (not anchored and segments == ["**"]):
                self._globs.append((_pattern_tokens(segments, anchored=anchored), dir_only))
            elif not anchored:
                names[dir_only].append(b"(?:" + _segment_regex(segments[0]) + b")")
            else:
                joined = b"/".join(_segment_regex(seg) for seg in segments)
                anchored_by_depth.setdefault((len(segments), dir_only), []).append(b"(?:" + joined + b")")
        self._names = {dir_only: self._join(f) for dir_only, f in names.items()}
        self._anchored = {key: self._join(f) for key, f in anchored_by_depth.items()}
        self._max_depth = max((depth for depth, _ in self._anchored), default=0)

    @staticmethod
    def _join(fragments: list[bytes]) -> re.Pattern[bytes] | None:
        return re.compile(b"(?s)(?:" + b"|".join(fragments) + b")\\Z") if fragments else None

    def matches(self, path: str, *, is_dir: bool = False) -> bool:
        """Whether the path, or a directory above it, is excluded. ``path`` is repository-relative, ``/``-separated."""
        raw = path.strip("/").encode("utf-8", "surrogateescape")
        if not raw:
            return False
        parts = raw.split(b"/")
        depth = len(parts)
        any_names, dir_names = self._names[False], self._names[True]
        offset = 0
        for k, part in enumerate(parts, start=1):
            is_last = k == depth
            as_dir = not is_last or is_dir  # every ancestor is a directory; the path itself is what ``is_dir`` says
            if (any_names is not None and any_names.match(part)) or (as_dir and dir_names is not None and dir_names.match(part)):
                return True
            if k <= self._max_depth:
                prefix = raw[: offset + len(part)]
                for dir_only in (False, True):
                    rx = self._anchored.get((k, dir_only))
                    if rx is not None and (as_dir or not dir_only) and rx.match(prefix):
                        return True
            offset += len(part) + 1
        for tokens, dir_only in self._globs:
            accepted = _accepting_prefixes(tokens, parts)
            if any(accepted[:-1]) or (accepted[-1] and (is_dir or not dir_only)):
                return True
        return False


# ---- include: root-anchored glob pathspecs -------------------------------------------------------------------------

def _spec_segments(spec: str) -> list[str]:
    return spec.strip("/").split("/")


def compile_spec(spec: str) -> _Tokens:
    """A spec compiled once: a policy holds its repository's specs, so nothing is cached behind a fixed-size table."""
    return _Tokens.of(_spec_segments(spec))


def _parts(path: str) -> list[bytes]:
    return path.strip("/").encode("utf-8", "surrogateescape").split(b"/")


def tokens_select(tokens: _Tokens, path: str) -> bool:
    """Whether compiled spec ``tokens`` select the path: they match it, or a directory above it, whole."""
    return any(_accepting_prefixes(tokens, _parts(path)))


def tokens_viable(tokens: _Tokens, folder: str) -> bool:
    """Whether some path under ``folder`` could be selected (no false negative): used by a walk that cannot see the files."""
    states = _closure(tokens, {0})
    for part in _parts(folder):
        states = _advance(tokens, states, part)
        if not states:
            return False
    return True


def spec_selects(spec: str, path: str) -> bool:
    """``tokens_select`` for a one-off spec text (tests, tools); policies hold compiled specs instead."""
    return tokens_select(compile_spec(spec), path)


def spec_viable(spec: str, folder: str) -> bool:
    """``tokens_viable`` for a one-off spec text."""
    return tokens_viable(compile_spec(spec), folder)


def compile_all(patterns: Sequence[str]) -> PathMatcher:
    """A matcher over admitted patterns (the caller has checked ``refusal``)."""
    return PathMatcher(patterns)
