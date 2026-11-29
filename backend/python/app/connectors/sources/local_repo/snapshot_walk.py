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


def entries(rows: Iterator[tuple[str, str, int, int]], read_gitignore: Callable[[str], str | None], user_patterns: list[str] | None, max_bytes: int,
            use_gitignore: bool, defaults: list[str] | None) -> Iterator[scan.Entry]:  # noqa: FBT001
    """``rows`` are ``(path, sha, size, mtime_ns)`` in path order; ``read_gitignore(folder)`` is the text of ``<folder>/.gitignore`` at the generation, or None."""
    base = scan.IgnoreStack().extended("", scan.parse_ignore(scan.DEFAULT_IGNORES if defaults is None else defaults))
    user_rules = scan.parse_ignore(user_patterns or [])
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
        verdict = ignored_folder(parent) or folder_rules(parent).extended("", user_rules).ignored(folder, True)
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
        if scan.IgnoreStack.ignored(folder_rules(folder).extended("", user_rules), path, False):
            continue
        if size > max_bytes:
            continue
        yield scan.Entry(scan.safe_name(path), size, mtime_ns, sha)
