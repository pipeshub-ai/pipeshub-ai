"""A digest of a frozen copy's syntax tree, not of its bytes.

The frozen copies of an earlier release (``old_release``, ``release_before_*``) are pinned so that nobody edits them. A byte hash also changes when
a formatter or a lint pass rewrites the file, which proves nothing about the release. The digest of the parsed tree ignores layout and comments, so
a pin holds for exactly what the code does, and the copies are excluded from ruff so no pass has a reason to touch them.
"""

from __future__ import annotations

import ast
import hashlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path


def ast_digest(path: Path) -> str:
    return hashlib.sha256(ast.dump(ast.parse(path.read_text("utf-8")), include_attributes=False).encode()).hexdigest()


__all__ = ["ast_digest"]
