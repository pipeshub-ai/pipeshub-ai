"""The record spool: a live run and its files are never swept, a run without its lock does not exist, a full
volume or spent budget is a typed refusal, and the spool settings have their defaults."""

from __future__ import annotations

import errno
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from app.utils import spool as sp

BACKEND_ROOT = Path(__file__).resolve().parents[3]
OLD = 100_000.0  # seconds: past every age constant of the spool


@pytest.fixture(autouse=True)
def roomy_volume(monkeypatch) -> None:
    monkeypatch.setattr(sp, "_free_bytes", lambda _root: 10**13)


@pytest.fixture
def root(tmp_path) -> str:
    return str(tmp_path / "spool")


def age(path: str, seconds: float) -> None:
    t = time.time() - seconds
    os.utime(path, (t, t), follow_symlinks=False)


def spawn_dying_owner(root: str) -> str:
    """A real second process that makes a run with a file in it, then ends without cleaning up."""
    code = (
        "import os, sys\n"
        "from app.utils.spool import RecordSpool\n"
        f"s = RecordSpool({root!r})\n"
        "h = s.open_handle(10)\n"
        "h.write(b'x')\n"
        "print(s.dir, flush=True)\n"
        "os._exit(0)\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], cwd=BACKEND_ROOT, capture_output=True, text=True, check=True, timeout=60
    )
    return out.stdout.strip()


def test_dead_owner_swept_live_kept(root) -> None:
    live = sp.RecordSpool(root)
    handle = live.open_handle(10)
    handle.write(b"live")
    dead = spawn_dying_owner(root)
    assert os.path.isdir(dead)
    # Younger than the floor: a dead owner's directory may still be being read.
    assert live.sweep() == 0 and os.path.isdir(dead)
    age(dead, sp.RECORD_FLOOR_S + 5)
    age(live.dir, OLD)  # the live run is as old as can be: its lock, not its age, keeps it
    assert live.sweep() == 1
    assert not os.path.exists(dead) and os.path.isdir(live.dir) and os.path.exists(handle.path)
    handle.release()
    live.close()


def test_the_floor_and_sweep_interval_bound_a_dead_directory() -> None:
    assert sp.RECORD_FLOOR_S == 60.0 and sp.RECORD_SWEEP_INTERVAL_S == 300.0
    assert sp.RECORD_DEAD_DIR_BOUND_S == 360.0


def test_live_file_never_trimmed(root) -> None:
    """The push spool's age trim of a live run is not part of the shared code: a record's file outlives every age."""
    spool = sp.RecordSpool(root)
    handle = spool.open_handle(10)
    handle.write(b"still parsing")
    for path in (handle.path, spool.dir):
        age(path, OLD)
    assert spool.sweep(now=time.time() + OLD) == 0
    assert not hasattr(spool, "trim")
    assert Path(handle.path).read_bytes() == b"still parsing"
    handle.release()
    spool.close()


def test_no_lockless_run(root, monkeypatch) -> None:
    import fcntl

    def refuse(*_a, **_k) -> None:
        raise OSError(errno.ENOSPC, "no space")

    monkeypatch.setattr(fcntl, "flock", refuse)
    with pytest.raises(sp.SpoolUnavailable):
        sp.RecordSpool(root)
    # Nothing was left behind, least of all a run directory with no lock that a sibling would sweep.
    assert [e for e in os.listdir(root) if e.startswith((sp.RUN_PREFIX, sp.NEW_PREFIX))] == []


def test_a_run_directory_without_a_lock_file_is_never_swept_by_the_record_spool(root) -> None:
    spool = sp.RecordSpool(root)
    lockless = Path(root) / "run-other-host-abc"
    lockless.mkdir()
    age(str(lockless), OLD)
    assert spool.sweep(now=time.time() + OLD) == 0 and lockless.exists()
    spool.close()


def test_a_new_leftover_goes_after_an_hour_and_not_before(root) -> None:
    spool = sp.RecordSpool(root)
    leftover = Path(root) / f"{sp.NEW_PREFIX}host-dead"
    leftover.mkdir()
    (leftover / sp.ALIVE).write_text("")
    age(str(leftover), sp.RECORD_LEFTOVER_AGE_S - 60)
    assert spool.sweep() == 0 and leftover.exists()
    age(str(leftover), sp.RECORD_LEFTOVER_AGE_S + 60)
    assert spool.sweep() == 1 and not leftover.exists()
    spool.close()


def test_run_names_carry_the_host(root) -> None:
    spool = sp.RecordSpool(root)
    assert os.path.basename(spool.dir).startswith(sp.RUN_PREFIX + sp._host_tag() + "-")
    spool.close()


@pytest.mark.parametrize("fstype", ["nfs", "nfs4", "cifs", "smb3", "9p", "fuse", "fuse.sshfs", "tmpfs", "ramfs"])
def test_flock_selftest_and_fstype_refuse(fstype: str) -> None:
    assert sp.fstype_refusal(fstype) is not None


@pytest.mark.parametrize("fstype", ["ext4", "xfs", "btrfs", "overlay", "zfs"])
def test_local_file_systems_are_accepted(fstype: str) -> None:
    assert sp.fstype_refusal(fstype) is None


def test_the_cross_process_lock_selftest_passes_on_a_real_directory(root) -> None:
    spool = sp.RecordSpool(root)
    assert sp.lock_selftest(spool) is True
    spool.close()


def test_a_failing_selftest_or_unsafe_fs_disables_the_spool(root, monkeypatch) -> None:
    monkeypatch.setenv("INDEXING_SPOOL_DIR", root)
    sp.close_record_spool()
    sp.reset_counters()
    monkeypatch.setattr(sp, "lock_selftest", lambda _spool, timeout_s=20.0: False)
    assert sp.get_record_spool() is None
    status = sp.spool_status()
    assert status["enabled"] is False and "lock" in str(status["reason"])
    assert [e for e in os.listdir(root) if e.startswith(sp.RUN_PREFIX)] == []  # the failed run took itself away
    sp.reset_counters()
    monkeypatch.undo()
    monkeypatch.setenv("INDEXING_SPOOL_DIR", root)
    monkeypatch.setattr(sp, "_free_bytes", lambda _r: 10**13)
    monkeypatch.setattr(sp, "spool_report", lambda _r: {"fstype": "nfs4", "mount": "/mnt"})
    assert sp.get_record_spool() is None
    assert "nfs4" in str(sp.spool_status()["reason"])
    sp.reset_counters()


def test_enospc_is_a_typed_refusal_and_the_reservation_comes_back(root, monkeypatch) -> None:
    spool = sp.RecordSpool(root, budget_bytes=1000)
    handle = spool.open_handle(100)

    def full(*_a, **_k) -> int:
        raise OSError(errno.ENOSPC, "no space")

    monkeypatch.setattr(os, "write", full)
    with pytest.raises(sp.SpoolFull):
        handle.write(b"x" * 10)
    monkeypatch.undo()
    monkeypatch.setattr(sp, "_free_bytes", lambda _root: 10**13)
    handle.release()
    assert spool.reserved_bytes == 0 and not os.path.exists(handle.path)
    spool.close()


def test_enospc_at_open_is_spool_full_not_unavailable(root, monkeypatch) -> None:
    spool = sp.RecordSpool(root, budget_bytes=1000)
    real_open = os.open

    def full_open(path: str, *a: object, **k: object) -> int:
        if str(path).endswith(".rec"):
            raise OSError(errno.EDQUOT, "quota")
        return real_open(path, *a, **k)

    monkeypatch.setattr(os, "open", full_open)
    with pytest.raises(sp.SpoolFull):
        spool.open_handle(10)
    assert spool.reserved_bytes == 0
    monkeypatch.undo()
    spool.close()


def test_an_unopenable_file_is_unavailable_so_the_record_falls_back(root, monkeypatch) -> None:
    spool = sp.RecordSpool(root, budget_bytes=1000)
    real_open = os.open

    def denied(path: str, *a: object, **k: object) -> int:
        if str(path).endswith(".rec"):
            raise OSError(errno.EACCES, "denied")
        return real_open(path, *a, **k)

    monkeypatch.setattr(os, "open", denied)
    with pytest.raises(sp.SpoolUnavailable):
        spool.open_handle(10)
    assert spool.reserved_bytes == 0
    monkeypatch.undo()
    spool.close()


def test_budget_full_three_records(root) -> None:
    """Room for two: the third is refused (it waits), none fails or loops, and every reservation comes back."""
    spool = sp.RecordSpool(root, budget_bytes=100)
    first, second = spool.open_handle(40), spool.open_handle(40)
    with pytest.raises(sp.SpoolBudgetFull):
        spool.open_handle(40)
    assert spool.reserved_bytes == 80
    first.release()
    third = spool.open_handle(40)
    assert spool.reserved_bytes == 80
    for h in (second, third):
        h.release()
    assert spool.reserved_bytes == 0
    spool.close()


def test_the_free_space_reserve_refuses_a_record_that_would_eat_it(root, monkeypatch) -> None:
    spool = sp.RecordSpool(root, budget_bytes=10**12)
    monkeypatch.setattr(sp, "_free_bytes", lambda _r: sp.FREE_RESERVE_BYTES + 50)
    spool.open_handle(40).release()
    with pytest.raises(sp.SpoolBudgetFull):
        spool.open_handle(100)
    spool.close()


def test_a_body_that_outgrows_its_reservation_reserves_more_or_is_refused(root, monkeypatch) -> None:
    monkeypatch.setattr(sp, "GROW_STEP_BYTES", 10)
    spool = sp.RecordSpool(root, budget_bytes=30)
    handle = spool.open_handle(10)
    handle.write(b"x" * 25)  # grew by whole steps, within the budget
    assert handle.reserved >= 25 and spool.reserved_bytes == handle.reserved
    with pytest.raises(sp.SpoolBudgetFull):
        handle.write(b"x" * 25)
    handle.release()
    assert spool.reserved_bytes == 0
    spool.close()


def test_release_is_synchronous_idempotent_and_gives_back_once(root) -> None:
    spool = sp.RecordSpool(root, budget_bytes=100)
    handle = spool.open_handle(40)
    handle.write(b"abc")
    handle.release()
    handle.release()
    assert not os.path.exists(handle.path) and spool.reserved_bytes == 0
    other = spool.open_handle(40)
    handle.release()  # a second release of the first must not give back the second's reservation
    assert spool.reserved_bytes == 40
    other.release()
    spool.close()


def test_settings_have_their_defaults(monkeypatch, tmp_path) -> None:
    for name in ("INDEXING_SPOOL_DIR", "INDEXING_SPOOL_THRESHOLD_BYTES", "INDEXING_SPOOL_BUDGET_BYTES", "PIPESHUB_DATA_DIR"):
        monkeypatch.delenv(name, raising=False)
    assert sp.spool_threshold_bytes() == 16 * 1024 * 1024
    monkeypatch.setenv("INDEXING_SPOOL_THRESHOLD_BYTES", "1000")
    assert sp.spool_threshold_bytes() == 1000
    monkeypatch.setenv("INDEXING_SPOOL_THRESHOLD_BYTES", "junk")
    assert sp.spool_threshold_bytes() == 16 * 1024 * 1024
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("PIPESHUB_DATA_DIR", str(data))
    assert sp.default_spool_dir() == str(data / "indexing-spool")
    monkeypatch.delenv("PIPESHUB_DATA_DIR")
    monkeypatch.setattr(os.path, "isdir", lambda _p: False)  # no data directory: under the home, never /tmp
    default = sp.default_spool_dir()
    assert default.endswith("indexing-spool") and not default.startswith("/tmp/indexing")
    monkeypatch.undo()
    monkeypatch.setenv("PIPESHUB_DATA_DIR", str(data))
    monkeypatch.setenv("INDEXING_SPOOL_DIR", "/somewhere/else")
    assert sp.default_spool_dir() == "/somewhere/else"


def test_the_budget_default_is_a_quarter_of_free_space_capped_at_8_gib(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("INDEXING_SPOOL_BUDGET_BYTES", raising=False)

    class St:
        f_frsize = 1
        f_bavail = 0

    for free, expected in ((40 * 1024**3, 8 * 1024**3), (10 * 1024**3, 10 * 1024**3 // 4), (100 * 1024**3, 8 * 1024**3)):
        St.f_bavail = free
        monkeypatch.setattr(os, "statvfs", lambda _p, _st=St: _st)
        assert sp.default_budget_bytes(str(tmp_path)) == expected
    monkeypatch.setenv("INDEXING_SPOOL_BUDGET_BYTES", "12345")
    assert sp.default_budget_bytes(str(tmp_path)) == 12345


def test_a_spool_that_cannot_start_never_shows_exception_text_in_health(tmp_path, monkeypatch) -> None:
    """/health is read by people and tools; an OSError's text names paths. Only its type and errno go out."""
    from app.utils import spool as sp

    def refuse(_root: str) -> None:
        raise PermissionError(13, "Permission denied", "/SENTINEL/secret/path")

    monkeypatch.setattr(sp, "_create_record_spool", refuse)
    sp.set_record_spool(None)
    sp.reset_counters()
    try:
        assert sp.get_record_spool() is None
        status = sp.spool_status()
        assert status["enabled"] is False and "SENTINEL" not in str(status)
        assert status["reason"] == "PermissionError (errno 13)"
    finally:
        sp.reset_counters()

