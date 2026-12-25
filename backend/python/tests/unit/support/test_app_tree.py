"""The shared whole-tree read the source guards scan with."""
from __future__ import annotations

from typing import TYPE_CHECKING

from tests.support.app_tree import sources

if TYPE_CHECKING:
    from pathlib import Path


def test_a_pycache_folder_above_the_root_does_not_hide_the_tree(tmp_path: Path) -> None:
    root = tmp_path / "__pycache__" / "app"
    (root / "services").mkdir(parents=True)
    (root / "services" / "sync.py").write_text("x = 1\n")
    assert [p.relative_to(root).as_posix() for p, _ in sources(root)] == ["services/sync.py"]


def test_a_pycache_folder_below_the_root_is_skipped(tmp_path: Path) -> None:
    (tmp_path / "services" / "__pycache__").mkdir(parents=True)
    (tmp_path / "services" / "sync.py").write_text("x = 1\n")
    (tmp_path / "services" / "__pycache__" / "stray.py").write_text("x = 2\n")
    assert [p.relative_to(tmp_path).as_posix() for p, _ in sources(tmp_path)] == ["services/sync.py"]
