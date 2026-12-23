"""``linguist-generated`` / ``linguist-vendored`` rules from a repo's ``.gitattributes``.

Repos mark checked-in bundles and vendored trees this way for GitHub's own
language stats, so honouring it catches what the path-based ignore list in
``file_role`` cannot guess (``public/app.js``, ``third-party-ish/`` names).

Pure functions -- the caller fetches the file.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from app.utils.path_glob import glob_regex

if TYPE_CHECKING:
    import re

__all__ = ["LinguistExclusions", "glob_regex", "parse_linguist_exclusions"]

_ATTRS = ("linguist-generated", "linguist-vendored")


def _attr_state(token: str) -> tuple[str, bool] | None:
    """``(attr, excluded)`` for one attribute token, or None if it is another attribute."""
    if token.startswith(("-", "!")):
        name, value = token[1:], False
    elif "=" in token:
        name, raw = token.split("=", 1)
        value = raw.strip().lower() in ("true", "1", "yes", "set")
    else:
        name, value = token, True
    return (name, value) if name in _ATTRS else None


_REGEX_META = frozenset("([.*?+{|$)")


def _literal_folders(pattern: str) -> list[str] | None:
    """The complete leading folder names a ``glob_regex`` pattern spells out literally (``^vendor/[^/]*/src/.*$`` gives
    ``["vendor"]``), or None when the text is not of the shape this reads: the caller then keeps the folder."""
    if not pattern.startswith("^"):
        return None
    literal: list[str] = []
    i = 1
    while i < len(pattern):
        ch = pattern[i]
        if ch == "\\":
            if i + 1 >= len(pattern):
                return None
            literal.append(pattern[i + 1])
            i += 2
        elif ch in _REGEX_META:
            break
        else:
            literal.append(ch)
            i += 1
    text = "".join(literal)
    return text.split("/")[:-1]  # the last piece is a partial name (or the file name): a wildcard may follow it


def _may_match_below(pattern: str, folder_parts: list[str]) -> bool:
    """Whether a path under the folder could match ``pattern``: the folders agree with its literal leading folders as far
    as both go."""
    leading = _literal_folders(pattern)
    if leading is None:
        return True
    return all(a == b for a, b in zip(leading, folder_parts))


@dataclass(frozen=True)
class LinguistExclusions:
    rules: tuple[tuple[re.Pattern[str], tuple[tuple[str, bool], ...]], ...] = ()

    def excludes(self, file_path: str) -> bool:
        """True when the last matching rules leave the file generated or vendored.

        As in git, a later line overrides an earlier one for the same attribute.
        """
        state: dict[str, bool] = {}
        for regex, attrs in self.rules:
            if regex.match(file_path):
                state.update(attrs)
        return any(state.values())

    def forces_in(self, file_path: str) -> bool:
        """True when the matching rules explicitly mark the file not generated and
        not vendored (`-linguist-generated`): the repo says it is source, which
        overrides the path heuristics (P-7)."""
        state: dict[str, bool] = {}
        for regex, attrs in self.rules:
            if regex.match(file_path):
                state.update(attrs)
        return bool(state) and not any(state.values())

    def may_force_in_under(self, folder_path: str) -> bool:
        """Whether some file under ``folder_path`` could be forced in, so the
        folder must be walked (and keep its record) even if the path heuristics
        would prune it.

        Errs towards yes: a folder kept for nothing costs a record, a folder
        dropped above a kept file loses data. A rule that never forces in (any
        attribute true) is skipped; for the others only the literal leading
        folders of the pattern can rule a folder out, whatever wildcard follows.
        """
        folder_parts = folder_path.strip("/").split("/")
        probe = f"{folder_path.strip('/')}/__probe__"
        for regex, attrs in self.rules:
            if any(v for _a, v in attrs):
                continue
            if regex.match(probe) or _may_match_below(regex.pattern, folder_parts):
                return True
        return False

    def __bool__(self) -> bool:
        return bool(self.rules)


def parse_linguist_exclusions(text: str) -> LinguistExclusions:
    rules = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        pattern, *tokens = line.split()
        # Quoted patterns and macros (`[attr]name`) are rare in linguist rules.
        if pattern.startswith(('"', "[attr]")):
            continue
        attrs = tuple(a for a in (_attr_state(t) for t in tokens) if a is not None)
        if attrs:
            rules.append((glob_regex(pattern), attrs))
    return LinguistExclusions(tuple(rules))
