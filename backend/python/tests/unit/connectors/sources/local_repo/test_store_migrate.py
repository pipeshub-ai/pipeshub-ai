"""The one-time move of pushed repository mirrors from the home folder into PIPESHUB_LOCAL_REPO_STORE."""

import logging
import os
import time
from pathlib import Path

import pytest

from app.connectors.sources.local_repo import store

log = logging.getLogger("test-local-repo-move")


@pytest.fixture
def dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    target = tmp_path / "data" / "local-repos"
    monkeypatch.setenv(store.BASE_ENV, str(target))
    return home / "pipeshub-local-repos", target


def _mirror(base: Path, org: str, user: str = "u1") -> Path:
    repo = base / org / user / ("a" * 32)
    (repo / "generations" / "g000001").mkdir(parents=True)
    (repo / "generations" / "g000001" / "main.py").write_text("print(1)\n")
    (repo / "current").write_text("g000001")
    (repo / "repo.json").write_text("{}")
    return repo


def test_org_folders_move_into_the_configured_store(dirs: tuple[Path, Path]) -> None:
    legacy, target = dirs
    _mirror(legacy, "org1")
    _mirror(legacy, "org2")

    assert store.migrate_legacy_store(log) == 2

    assert (target / "org1" / "u1" / ("a" * 32) / "generations" / "g000001" / "main.py").read_text() == "print(1)\n"
    assert (target / "org2" / "u1" / ("a" * 32) / "current").read_text() == "g000001"
    assert store._org_dirs(legacy) == []
    assert not (target / ".migrating").exists()
    assert store.migrate_legacy_store(log) == 0  # a second start has nothing to do


def test_an_org_already_in_the_target_is_left_where_it_is(dirs: tuple[Path, Path]) -> None:
    legacy, target = dirs
    _mirror(legacy, "org1")
    _mirror(legacy, "org2")
    (target / "org1").mkdir(parents=True)

    assert store.migrate_legacy_store(log) == 1

    assert (legacy / "org1" / "u1").is_dir()
    assert list((target / "org1").iterdir()) == []
    assert (target / "org2" / "u1").is_dir()


def test_a_failed_copy_keeps_the_source_and_leaves_no_partial(dirs: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    legacy, target = dirs
    _mirror(legacy, "org1")

    def broken_copy(src, dst, **_k):  # noqa: ANN202
        Path(dst).mkdir(parents=True)
        raise OSError("disk full")

    monkeypatch.setattr(store, "_same_device", lambda _a, _b: False)
    monkeypatch.setattr(store.shutil, "copytree", broken_copy)

    assert store.migrate_legacy_store(log) == 0

    assert (legacy / "org1" / "u1" / ("a" * 32) / "repo.json").is_file()
    assert sorted(p.name for p in target.iterdir()) == []


def test_a_copy_across_file_systems_is_checked_then_replaces_the_source(dirs: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    legacy, target = dirs
    _mirror(legacy, "org1")
    monkeypatch.setattr(store, "_same_device", lambda _a, _b: False)

    assert store.migrate_legacy_store(log) == 1

    assert (target / "org1" / "u1" / ("a" * 32) / "repo.json").is_file()
    assert not (legacy / "org1").exists()
    assert [p.name for p in target.iterdir()] == ["org1"]


def test_a_held_lock_skips_the_move_and_a_stale_one_is_taken_over(dirs: tuple[Path, Path]) -> None:
    legacy, target = dirs
    _mirror(legacy, "org1")
    target.mkdir(parents=True)
    lock = target / ".migrating"
    lock.touch()

    assert store.migrate_legacy_store(log) == 0
    assert (legacy / "org1").is_dir()
    assert lock.exists()

    old = time.time() - store.MIGRATE_LOCK_STALE_S - 60
    os.utime(lock, (old, old))
    assert store.migrate_legacy_store(log) == 1
    assert not lock.exists()


def test_nothing_happens_without_the_setting_or_when_it_names_the_home_store(dirs: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    legacy, _target = dirs
    _mirror(legacy, "org1")

    monkeypatch.delenv(store.BASE_ENV)
    assert store.migrate_legacy_store(log) == 0
    monkeypatch.setenv(store.BASE_ENV, str(legacy))
    assert store.migrate_legacy_store(log) == 0
    assert (legacy / "org1").is_dir()
