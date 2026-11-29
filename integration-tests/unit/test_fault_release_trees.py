"""The fault suite skips a release tree only when git says the checkout lacks it (R-29, release_tree.py)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

FAULT = Path(__file__).resolve().parents[1] / "harness" / "fault"
sys.path.insert(0, str(FAULT))

import release_tree


def _repo(root: Path) -> str:
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "f").write_text("x")
    subprocess.run(["git", "-C", str(root), "add", "f"], check=True)
    subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "c"], check=True)
    return subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()


def test_a_tree_the_checkout_holds_is_found_and_an_absent_one_is_not(tmp_path: Path) -> None:
    head = _repo(tmp_path / "repo")
    assert release_tree.has_tree(head, tmp_path / "repo")
    assert not release_tree.has_tree("0" * 40, tmp_path / "repo")


def test_a_checkout_git_cannot_read_fails_instead_of_reading_as_a_missing_release(tmp_path: Path) -> None:
    (tmp_path / "plain").mkdir()
    with pytest.raises(RuntimeError, match="git cannot read release tree"):
        release_tree.has_tree("0" * 40, tmp_path / "plain")


def test_the_skip_names_where_each_tree_is_pinned() -> None:
    assert "replay-corpus" in release_tree.pinned_by(release_tree.release_ref())
    assert "release-trees.json" in release_tree.pinned_by(release_tree.previous_ref())
