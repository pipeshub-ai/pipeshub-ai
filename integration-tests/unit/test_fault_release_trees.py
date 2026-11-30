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
# Variables that point git at another repository whatever -C says (a hook's GIT_INDEX_FILE, a worktree's GIT_DIR).
GIT_LOCATION = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE")


@pytest.fixture
def isolated_git(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """``tmp_path`` as git sees it alone: no inherited repository location, and no search above it, so a basetemp
    inside the project checkout does not find the project's repository."""
    for name in GIT_LOCATION:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    return tmp_path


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


def test_a_tree_the_checkout_holds_is_found_and_an_absent_one_is_not(release_tree: ModuleType, isolated_git: Path) -> None:
    head = _repo(isolated_git / "repo")
    assert release_tree.has_tree(head, isolated_git / "repo")
    assert not release_tree.has_tree("0" * 40, isolated_git / "repo")


def test_a_checkout_git_cannot_read_fails_instead_of_reading_as_a_missing_release(release_tree: ModuleType, isolated_git: Path) -> None:
    (isolated_git / "plain").mkdir()
    with pytest.raises(RuntimeError, match="git cannot read release tree"):
        release_tree.has_tree("0" * 40, isolated_git / "plain")


def test_the_skip_names_where_each_tree_is_pinned(release_tree: ModuleType) -> None:
    assert "replay-corpus" in release_tree.pinned_by(release_tree.release_ref())
    assert "release-trees.json" in release_tree.pinned_by(release_tree.previous_ref())
