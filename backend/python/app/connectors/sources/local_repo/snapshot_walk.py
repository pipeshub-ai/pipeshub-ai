"""The sync's list of files, read from a snapshot of the manifest instead of by walking a directory tree.

It answers what ``scan.walk`` answers for the same files: the folder's ``.gitignore`` is looked up **on entering the folder** (one point read, so a
name that sorts before ``.gitignore`` is judged by it too), the server's default list, the pushed ``.gitignore`` files and the user's patterns are
applied in the same order and with the same rules, a folder that is ignored is not entered, and a file over the size limit is left out. Each
folder's rules and verdict are computed once.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from app.connectors.sources.local_folder import scan

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


class _PlainLayer:
    """A layer of plain, non-negated rules (a name, or ``*`` and a name) decided from sets: for one path, the answer ``IgnoreStack.ignored`` gives for the
    layer. A rule that is not folder-only applies to a file or a folder named so (the last component), a folder-only rule to folders, and an anchored
    rule to the whole path below the layer's folder."""

    def __init__(self, rules: list[scan._Rule]) -> None:  # noqa: SLF001
        self.lit = {False: set(), True: set()}  # keyed by the rule's dir_only
        self.suf: dict[bool, list[str]] = {False: [], True: []}
        self.alit = {False: set(), True: set()}
        self.asuf: dict[bool, list[str]] = {False: [], True: []}
        for r in rules:
            kind, text = r.simple  # type: ignore[misc]
            if kind == "lit":
                (self.alit if r.anchored else self.lit)[r.dir_only].add(text)
            else:
                (self.asuf if r.anchored else self.suf)[r.dir_only].append(text)
        self.suf_t = {k: tuple(v) for k, v in self.suf.items()}
        self.asuf_t = {k: tuple(v) for k, v in self.asuf.items()}

    def matches(self, sub: str, is_dir: bool) -> bool:  # noqa: FBT001
        name = sub.rpartition("/")[2]
        for dir_only in (False, True) if is_dir else (False,):
            if name in self.lit[dir_only] or (self.suf_t[dir_only] and name.endswith(self.suf_t[dir_only])):
                return True
            if sub in self.alit[dir_only] or (self.asuf_t[dir_only] and "/" not in sub and sub.endswith(self.asuf_t[dir_only])):
                return True
        return False


class _Compiled:
    """``IgnoreStack.ignored`` for one folder's stack (its layers and the user's patterns last), the plain layers decided from sets and only the layers
    that hold a negation or a general glob (a pushed ``.gitignore``) by the matcher. Last match wins across layers, as in the stack."""

    def __init__(self, layers: list[tuple[str, list[scan._Rule]]], plain_cache: dict[int, _PlainLayer | None]) -> None:  # noqa: SLF001
        self.layers: list[tuple[str, list[scan._Rule], _PlainLayer | None]] = []  # noqa: SLF001
        for base, rules in layers:
            if id(rules) not in plain_cache:
                plain_cache[id(rules)] = _PlainLayer(rules) if rules and all(r.simple is not None and not r.negate for r in rules) else None
            self.layers.append((base, rules, plain_cache[id(rules)]))

    def ignored(self, rel: str, is_dir: bool) -> bool:  # noqa: FBT001
        verdict = False
        for base, rules, plain in self.layers:
            if base:
                if not rel.startswith(base + "/"):
                    continue
                sub = rel[len(base) + 1:]
            else:
                sub = rel
            if plain is not None:
                if plain.matches(sub, is_dir):
                    verdict = True
                continue
            for r in rules:
                if (not r.dir_only or is_dir) and r.regex.match(sub):
                    verdict = not r.negate
        return verdict


def entries(rows: Iterator[tuple[str, str, int, int]], read_gitignore: Callable[[str], str | None], user_patterns: list[str] | None, max_bytes: int,
            use_gitignore: bool, defaults: list[str] | None) -> Iterator[scan.Entry]:  # noqa: FBT001
    """``rows`` are ``(path, sha, size, mtime_ns)`` in path order; ``read_gitignore(folder)`` is the text of ``<folder>/.gitignore`` at the generation, or None."""
    base = scan.IgnoreStack().extended("", scan.parse_ignore(scan.DEFAULT_IGNORES if defaults is None else defaults))
    user_rules = scan.parse_ignore(user_patterns or [])
    plain_cache: dict[int, _PlainLayer | None] = {}
    compiled_of: dict[str, _Compiled] = {}
    user_layer = ("", user_rules)

    def compiled(folder: str) -> _Compiled:
        """The ignore decision inside a folder: its stack with the user's patterns last, compiled once per folder."""
        if folder not in compiled_of:
            compiled_of[folder] = _Compiled([*folder_rules(folder).layers, user_layer], plain_cache)
        return compiled_of[folder]

    rules_of: dict[str, scan.IgnoreStack] = {"": base}  # the stack in force inside a folder, before the user's patterns (as in the walk)
    skipped: dict[str, bool] = {"": False}  # whether a folder is ignored, or lies in one

    def folder_rules(folder: str) -> scan.IgnoreStack:
        if folder in rules_of:
            return rules_of[folder]
        parent = folder.rpartition("/")[0]
        rules = rules_of[parent] if parent in rules_of else folder_rules(parent)
        if use_gitignore:
            text = read_gitignore(folder)
            if text is not None:
                rules = rules.extended(folder, scan.parse_ignore(text.splitlines()))
        rules_of[folder] = rules
        return rules

    def ignored_folder(folder: str) -> bool:
        if folder in skipped:
            return skipped[folder]
        parent = folder.rpartition("/")[0]
        verdict = ignored_folder(parent) or compiled(parent).ignored(folder, True)
        skipped[folder] = verdict
        return verdict

    root_rules = folder_rules("")
    if use_gitignore:  # the root's own .gitignore is read on entering the root, like any folder's
        text = read_gitignore("")
        if text is not None:
            rules_of[""] = root_rules = base.extended("", scan.parse_ignore(text.splitlines()))
    for path, sha, size, mtime_ns in rows:
        folder = path.rpartition("/")[0]
        if folder and ignored_folder(folder):
            continue
        if compiled(folder).ignored(path, False):
            continue
        if size > max_bytes:
            continue
        yield scan.Entry(scan.safe_name(path), size, mtime_ns, sha)
