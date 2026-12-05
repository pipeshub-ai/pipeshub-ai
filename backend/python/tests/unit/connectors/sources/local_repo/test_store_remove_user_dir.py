"""A purged user's pushed repositories go with their whole directory."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from app.connectors.sources.local_repo import store

if TYPE_CHECKING:
    from pathlib import Path


def test_rejects_invalid_segments(tmp_path: Path) -> None:
    for org, user in (("..", "u1"), ("org", "../x"), ("org", "a/b"), ("", "u1")):
        with pytest.raises(store.StoreError):
            store.remove_user_dir(org, user, base=tmp_path)


def test_removes_only_that_user(tmp_path: Path) -> None:
    (tmp_path / "org" / "u1" / "repo").mkdir(parents=True)
    (tmp_path / "org" / "u1" / "repo" / "f.txt").write_text("x")
    (tmp_path / "org" / "u2").mkdir(parents=True)
    assert store.remove_user_dir("org", "u1", base=tmp_path) is True
    assert not (tmp_path / "org" / "u1").exists()
    assert (tmp_path / "org" / "u2").is_dir()
    assert store.remove_user_dir("org", "u1", base=tmp_path) is False
