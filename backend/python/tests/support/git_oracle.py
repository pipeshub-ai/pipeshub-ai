"""Real git as the oracle for path matching: the tests compare the matcher with what git itself selects.

``exclude_selection``: files git ignores under an exclude pattern (``ls-files -o --exclude-from``).
``include_selection``: files a pathspec selects in a commit (``read-tree`` into a scratch index, then
``ls-files -- ':(top,glob)<spec>' ':(top,glob)<spec>/**'``). ``git ls-tree`` cannot be used: it refuses pathspec magic.
Tests that use it fail, not skip, when git is missing: the image and CI have it.
"""

from __future__ import annotations

import os
import subprocess
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import random
    from pathlib import Path

NFC, NFD = "café", "café"
# Names that stress byte versus code point semantics: 2-byte, 3-byte, 4-byte, NFC and NFD forms, dotfiles, specials.
NAMES = [
    "chrome", "content", "components", "src", "a", "b", "ab", "aXb", "a.b", "Docs", "docs", ".hidden", "x.py",
    "renderer", "a-b", "1", "a b", "a]b", "a[b", "a*b", "é", "漢", "漢字", "zéz", NFC, NFD,
    "\U0001f600", "café.cc",
]
# Where git looks for the repository and its objects: from the caller's environment these would point git at the caller's repository, despite ``cwd``.
_REPOSITORY_LOCATION = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_NAMESPACE",
    "GIT_PREFIX", "GIT_CEILING_DIRECTORIES", "GIT_DISCOVERY_ACROSS_FILESYSTEM",
)


def clean_env(base: dict[str, str]) -> dict[str, str]:
    """``base`` without the variables that choose the repository, and with an author, no user config and no system config."""
    kept = {k: v for k, v in base.items() if k not in _REPOSITORY_LOCATION}
    return {
        **kept, "GIT_AUTHOR_NAME": "o", "GIT_AUTHOR_EMAIL": "o@x", "GIT_COMMITTER_NAME": "o", "GIT_COMMITTER_EMAIL": "o@x",
        "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
    }


GIT_ENV = clean_env(dict(os.environ))


def random_files(rng: random.Random, count: int = 50, names: list[str] | None = None) -> list[str]:
    """Leaf file paths of 1 to 5 segments; no path is a directory of another."""
    pool = names or NAMES
    out: set[str] = set()
    while len(out) < count:
        out.add("/".join(rng.choice(pool) for _ in range(rng.randint(1, 5))))
    paths = sorted(out)
    return [p for p in paths if not any(q.startswith(p + "/") for q in paths)]


def write_tree(root: Path, files: list[str]) -> None:
    for f in files:
        target = root / f
        target.parent.mkdir(parents=True, exist_ok=True)
        target.touch()


def _git(root: Path, *args: str, env: dict[str, str] | None = None) -> bytes:
    done = subprocess.run(["git", "-c", "core.quotepath=off", *args], cwd=root, capture_output=True, env=env or GIT_ENV, check=False)
    if done.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {done.stderr.decode(errors='replace')[:300]}")
    return done.stdout


def init_repo(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")


def exclude_selection(root: Path, pattern: str, files: list[str]) -> set[str]:
    """The files git excludes under one exclude pattern (the tree must already be on disk in ``root``)."""
    exclude_file = root.parent / f"{root.name}.exclude"
    exclude_file.write_bytes(pattern.encode("utf-8", "surrogateescape") + b"\n")
    kept = {x.decode("utf-8", "surrogateescape") for x in _git(root, "ls-files", "-z", "-o", f"--exclude-from={exclude_file}").split(b"\0") if x}
    return {f for f in files if f not in kept}


def commit_all(root: Path) -> str:
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "x")
    return _git(root, "rev-parse", "HEAD").decode().strip()


def include_selection(root: Path, sha: str, spec: str, scratch: Path) -> set[str]:
    """The files a root-anchored glob pathspec selects at ``sha``: the spec or a directory above it, matched whole."""
    env = {**GIT_ENV, "GIT_INDEX_FILE": str(scratch)}
    _git(root, "read-tree", sha, env=env)
    base = spec.strip("/")
    out = _git(root, "ls-files", "-z", "--", f":(top,glob){base}", f":(top,glob){base}/**", env=env)
    return {x.decode("utf-8", "surrogateescape") for x in out.split(b"\0") if x}
