"""``linguist-generated`` / ``linguist-vendored`` rules from a repo's ``.gitattributes``.

Repos mark checked-in bundles and vendored trees this way for GitHub's own
language stats, so honouring it catches what the path-based ignore list in
``file_role`` cannot guess (``public/app.js``, ``third-party-ish/`` names).

Pure functions -- the caller fetches the file.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from app.utils.path_glob import glob_regex

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

__all__ = [
    "MAX_NESTED_GITATTRIBUTES",
    "MAX_NESTED_GITATTRIBUTES_BYTES",
    "LinguistExclusions",
    "glob_regex",
    "nested_gitattributes_paths",
    "parse_linguist_exclusions",
    "with_nested",
]

# A nested `.gitattributes` applies to its folder (git gives the deeper file priority). A monorepo may hold many: past these
# caps the shallowest that fit are read and the rest are left out with a warning; the repository still syncs.
MAX_NESTED_GITATTRIBUTES = 200
MAX_NESTED_GITATTRIBUTES_BYTES = 256 * 1024
_GITATTRIBUTES = ".gitattributes"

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

    def state(self, file_path: str) -> dict[str, bool]:
        """The attributes the matching rules leave on the file. As in git, a later line overrides an earlier one for the same
        attribute (a deeper `.gitattributes` comes later, see ``with_nested``)."""
        state: dict[str, bool] = {}
        for regex, attrs in self.rules:
            if regex.match(file_path):
                state.update(attrs)
        return state

    def vendored(self, file_path: str) -> bool:
        return self.state(file_path).get("linguist-vendored") is True

    def generated(self, file_path: str) -> bool:
        return self.state(file_path).get("linguist-generated") is True

    def unset_generated(self, file_path: str) -> bool:
        """The repo says the file is not generated (`-linguist-generated`)."""
        return self.state(file_path).get("linguist-generated") is False

    def excludes(self, file_path: str, *, generated_ok: bool = False) -> bool:
        """True when the last matching rules leave the file vendored, or generated (unless ``generated_ok``: the connector
        indexes generated code symbols-only)."""
        state = self.state(file_path)
        return state.get("linguist-vendored") is True or (state.get("linguist-generated") is True and not generated_ok)

    def forces_in(self, file_path: str) -> bool:
        """True when the matching rules explicitly mark the file not generated and
        not vendored (`-linguist-generated`): the repo says it is source, which
        overrides the path heuristics (P-7)."""
        state = self.state(file_path)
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


def _under(base: str, pattern: str) -> str:
    """``pattern`` of the `.gitattributes` in folder ``base``, as a pattern from the repo root (git semantics: one with no
    slash matches a name at any depth below the folder, one with a slash is relative to it)."""
    if not base:
        return pattern
    if "/" in pattern.rstrip("/"):
        return f"{base}/{pattern.lstrip('/')}"
    return f"{base}/**/{pattern}"


# Stands for the folder while a nested pattern is compiled: the folder's name is then put in as literal text, since it is a
# path, not a glob (``src/[id]/`` must not match ``src/i/``).
_BASE = "\x01"


def _compile_under(base: str, pattern: str) -> re.Pattern[str]:
    if not base:
        return glob_regex(pattern)
    return re.compile(glob_regex(_under(_BASE, pattern)).pattern.replace(_BASE, re.escape(base)))


def parse_linguist_exclusions(text: str, base: str = "") -> LinguistExclusions:
    """The linguist rules of one `.gitattributes`; ``base`` is its folder (empty for the root file)."""
    base = base.strip("/")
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
            try:
                rules.append((_compile_under(base, pattern), attrs))
            except Exception:
                if not base:
                    raise
                continue  # a nested pattern the base made too deep for glob_regex: that one line is left out
    return LinguistExclusions(tuple(rules))


def _depth_key(path: str) -> tuple[int, str]:
    return path.count("/"), path


def nested_gitattributes_paths(paths: Iterable[str]) -> tuple[list[str], bool]:
    """The nested `.gitattributes` paths among ``paths`` to read, shallowest first, at most ``MAX_NESTED_GITATTRIBUTES``;
    and whether that is all of them."""
    nested = sorted(
        (p for p in paths if p.endswith(f"/{_GITATTRIBUTES}") and p.strip("/") != _GITATTRIBUTES), key=_depth_key,
    )
    return nested[:MAX_NESTED_GITATTRIBUTES], len(nested) <= MAX_NESTED_GITATTRIBUTES


def with_nested(root: LinguistExclusions, files: Mapping[str, str]) -> tuple[LinguistExclusions, bool]:
    """``root``'s rules followed by those of the nested `.gitattributes` in ``files`` (path -> text), shallowest first, so a
    deeper file wins (last match). Past the caps, the shallowest that fit; the flag says whether every file was read."""
    order, complete = nested_gitattributes_paths(files)
    rules = list(getattr(root, "rules", None) or ())  # a caller (or a test double) may give no rules object
    used = 0
    for path in order:
        text = files[path] or ""
        used += len(text.encode("utf-8", "replace"))
        if used > MAX_NESTED_GITATTRIBUTES_BYTES:
            complete = False
            break
        rules.extend(parse_linguist_exclusions(text, path.rsplit("/", 1)[0]).rules)
    return LinguistExclusions(tuple(rules)), complete
