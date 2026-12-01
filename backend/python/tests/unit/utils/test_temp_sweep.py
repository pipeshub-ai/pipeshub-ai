"""Owner markers and the temp sweep: what is removed, what is kept and why."""

import json
import os
import socket
import tempfile
import time
from pathlib import Path

import pytest

from app.utils import temp_sweep
from app.utils.temp_sweep import (
    MARKER_SUFFIX,
    SWEEP_PATTERNS,
    drop_owner_marker,
    owned_mkdtemp,
    owned_named_tempfile,
    owner_alive,
    owner_marker,
    remove_owned,
    sweep,
)

DAY = 86400.0
NOW = 1_900_000_000.0


def _dead_pid() -> int:
    pid = 999_999
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return pid
        except PermissionError:
            pass
        pid -= 1


def _entry(root: Path, name: str, *, age_s: float, marker: dict | None = None, is_dir: bool = True) -> Path:
    path = root / name
    if is_dir:
        path.mkdir()
        (path / "f.txt").write_text("x")
    else:
        path.write_text("pem")
    when = NOW - age_s
    if marker is not None:
        m = root / (name + MARKER_SUFFIX)
        m.write_text(json.dumps(marker))
        os.utime(m, (when, when))
    os.utime(path, (when, when))
    return path


def _marker(pid: int, host: str | None = None, **extra: object) -> dict:
    return {"pid": pid, "start": None, "host": host or socket.gethostname(), "created": NOW, **extra}


@pytest.mark.parametrize("name", ["mcp-stderr-inst-1-abc.log", "mariadb-ca-x1y2.pem", "pipeshub_pdf_k3j4.pdf"])
def test_plain_temp_files_left_by_a_crash_are_swept(tmp_path: Path, name: str) -> None:
    entry = tmp_path / name
    entry.write_text("x")
    os.utime(entry, (NOW - 3 * DAY, NOW - 3 * DAY))
    assert sweep(str(tmp_path), SWEEP_PATTERNS, DAY, dry_run=False, now=NOW).removed == 1
    assert not entry.exists()


def test_a_young_entry_is_kept_whoever_owns_it(tmp_path: Path) -> None:
    path = _entry(tmp_path, "alcs-young", age_s=60, marker=_marker(_dead_pid()))

    result = sweep(str(tmp_path), SWEEP_PATTERNS, DAY, dry_run=False, now=NOW)

    assert path.exists() and result.kept_young == 1 and result.removed == 0


def test_an_old_entry_of_a_dead_owner_goes_with_its_marker(tmp_path: Path) -> None:
    path = _entry(tmp_path, "alcs-dead", age_s=2 * DAY, marker=_marker(_dead_pid()))

    result = sweep(str(tmp_path), SWEEP_PATTERNS, DAY, dry_run=False, now=NOW)

    assert result.removed == 1
    assert not path.exists()
    assert not (tmp_path / ("alcs-dead" + MARKER_SUFFIX)).exists()
    assert sweep(str(tmp_path), SWEEP_PATTERNS, DAY, dry_run=False, now=NOW).removed == 0  # a second run has nothing left


def test_an_old_entry_of_a_live_owner_is_kept(tmp_path: Path) -> None:
    path = _entry(tmp_path, "alcs-live", age_s=10 * DAY, marker=_marker(os.getpid()))

    result = sweep(str(tmp_path), SWEEP_PATTERNS, DAY, dry_run=False, now=NOW)

    assert path.exists() and result.kept_alive == 1


def test_an_entry_that_does_not_pin_its_live_owner_goes_past_the_window(tmp_path: Path) -> None:
    path = _entry(tmp_path, "pipeshub-conv-abc", age_s=2 * DAY, marker=_marker(os.getpid(), pin=False))

    assert sweep(str(tmp_path), SWEEP_PATTERNS, DAY, dry_run=False, now=NOW).removed == 1
    assert not path.exists()


def test_without_a_marker_an_entry_waits_twice_the_window(tmp_path: Path) -> None:
    kept = _entry(tmp_path, "pipeshub-conv-old", age_s=1.5 * DAY)
    gone = _entry(tmp_path, "alcs-older", age_s=3 * DAY)

    result = sweep(str(tmp_path), SWEEP_PATTERNS, DAY, dry_run=False, now=NOW)

    assert kept.exists() and not gone.exists()
    assert (result.removed, result.kept_young) == (1, 1)


def test_another_hosts_entry_waits_twice_the_window(tmp_path: Path) -> None:
    kept = _entry(tmp_path, "alcs-a", age_s=1.5 * DAY, marker=_marker(1, host="elsewhere"))
    gone = _entry(tmp_path, "alcs-b", age_s=3 * DAY, marker=_marker(1, host="elsewhere"))

    result = sweep(str(tmp_path), SWEEP_PATTERNS, DAY, dry_run=False, now=NOW)

    assert kept.exists() and not gone.exists()
    assert (result.removed, result.kept_alive) == (1, 1)


def test_symlinks_and_other_names_are_never_touched(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("x")
    root = tmp_path / "root"
    root.mkdir()
    link = root / "alcs-link"
    link.symlink_to(outside, target_is_directory=True)
    legacy = _entry(root, "tmpLEGACY.pem", age_s=30 * DAY, is_dir=False)
    other = _entry(root, "somebody-else", age_s=30 * DAY)

    result = sweep(str(root), SWEEP_PATTERNS, DAY, dry_run=False, now=NOW)

    assert link.is_symlink() and (outside / "keep.txt").exists()
    assert legacy.exists() and other.exists()
    assert result.removed == 0


def test_a_dry_run_counts_and_removes_nothing(tmp_path: Path) -> None:
    path = _entry(tmp_path, "pipeshub-sp-x.pem", age_s=2 * DAY, marker=_marker(_dead_pid()), is_dir=False)

    result = sweep(str(tmp_path), SWEEP_PATTERNS, DAY, dry_run=True, now=NOW)

    assert result.removed == 1
    assert path.exists() and (tmp_path / ("pipeshub-sp-x.pem" + MARKER_SUFFIX)).exists()


def test_an_orphan_marker_is_removed_once_old(tmp_path: Path) -> None:
    young, old = tmp_path / ("alcs-a" + MARKER_SUFFIX), tmp_path / ("alcs-b" + MARKER_SUFFIX)
    for m, age in ((young, 60), (old, 2 * DAY)):
        m.write_text(json.dumps(_marker(_dead_pid())))
        os.utime(m, (NOW - age, NOW - age))

    sweep(str(tmp_path), SWEEP_PATTERNS, DAY, dry_run=False, now=NOW)

    assert young.exists() and not old.exists()


def test_a_reused_pid_is_not_taken_for_the_owner() -> None:
    marker = {"pid": os.getpid(), "start": "not-my-start-time", "host": socket.gethostname()}
    started = temp_sweep._process_start(os.getpid())

    assert owner_alive(marker, host=socket.gethostname()) is (started is None)
    assert owner_alive({**marker, "host": "other"}, host=socket.gethostname()) is None


def test_windows_never_probes_the_owner(monkeypatch) -> None:
    # os.kill(pid, 0) would terminate the owner there.
    killed: list[int] = []
    monkeypatch.setattr(temp_sweep.os, "kill", lambda pid, sig: killed.append(pid))
    monkeypatch.setattr(temp_sweep.os, "name", "nt")

    assert owner_alive({"pid": 1, "host": "h"}, host="h") is None
    assert killed == []


def test_owned_helpers_write_and_remove_the_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    directory = owned_mkdtemp("pipeshub-conv-")
    handle = owned_named_tempfile(prefix="pipeshub-sp-", suffix=".pem")
    handle.write("pem")
    handle.close()

    for path in (directory, handle.name):
        marker = json.loads(Path(path + MARKER_SUFFIX).read_text())
        assert marker["pid"] == os.getpid() and marker["host"] == socket.gethostname()
    assert json.loads(Path(directory + MARKER_SUFFIX).read_text())["pin"] is True

    remove_owned(directory)
    remove_owned(handle.name)
    assert list(tmp_path.iterdir()) == []


def test_a_marker_that_cannot_be_written_does_not_fail_the_creation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    def refuse(*_a, **_k):  # noqa: ANN202
        raise PermissionError("read-only")

    monkeypatch.setattr(temp_sweep, "owner_marker", refuse)
    directory = owned_mkdtemp("pipeshub-conv-")

    assert os.path.isdir(directory)
    assert not os.path.exists(directory + MARKER_SUFFIX)


def test_drop_owner_marker_is_quiet_when_there_is_none(tmp_path: Path) -> None:
    path = str(tmp_path / "alcs-x")
    drop_owner_marker(path)
    owner_marker(path)
    assert os.path.exists(path + MARKER_SUFFIX)
    drop_owner_marker(path)
    assert not os.path.exists(path + MARKER_SUFFIX)


def test_the_real_clock_is_used_by_default(tmp_path: Path) -> None:
    path = tmp_path / "alcs-now"
    path.mkdir()
    old = time.time() - 3 * DAY
    os.utime(path, (old, old))

    assert sweep(str(tmp_path), SWEEP_PATTERNS, DAY, dry_run=False).removed == 1
