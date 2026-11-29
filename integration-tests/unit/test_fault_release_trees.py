"""The fault suite skips a release tree only when git says the checkout lacks it (R-29, release_tree.py)."""

from __future__ import annotations

import importlib
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import pytest

FAULT = Path(__file__).resolve().parents[1] / "harness" / "fault"


@pytest.fixture
def release_tree(monkeypatch: pytest.MonkeyPatch) -> Iterator[ModuleType]:
    """The fault suite's release_tree, loaded without leaving its ``stack`` (a module name the perf suite shares)
    on the path or in ``sys.modules`` for the next test file."""
    monkeypatch.syspath_prepend(str(FAULT))
    shadowed = {name: sys.modules.pop(name) for name in ("stack", "release_tree") if name in sys.modules}
    before = set(sys.modules)
    module = importlib.import_module("release_tree")
    yield module
    for name in set(sys.modules) - before:
        del sys.modules[name]
    sys.modules.update(shadowed)


def _repo(root: Path) -> str:
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "f").write_text("x")
    subprocess.run(["git", "-C", str(root), "add", "f"], check=True)
    subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "c"], check=True)
    return subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()


def test_a_tree_the_checkout_holds_is_found_and_an_absent_one_is_not(release_tree: ModuleType, tmp_path: Path) -> None:
    head = _repo(tmp_path / "repo")
    assert release_tree.has_tree(head, tmp_path / "repo")
    assert not release_tree.has_tree("0" * 40, tmp_path / "repo")


def test_a_checkout_git_cannot_read_fails_instead_of_reading_as_a_missing_release(release_tree: ModuleType, tmp_path: Path) -> None:
    (tmp_path / "plain").mkdir()
    with pytest.raises(RuntimeError, match="git cannot read release tree"):
        release_tree.has_tree("0" * 40, tmp_path / "plain")


def test_the_skip_names_where_each_tree_is_pinned(release_tree: ModuleType) -> None:
    assert "replay-corpus" in release_tree.pinned_by(release_tree.release_ref())
    assert "release-trees.json" in release_tree.pinned_by(release_tree.previous_ref())
