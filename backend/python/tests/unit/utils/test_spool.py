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
        "import app.utils.spool as sp\n"
        "sp._free_bytes = lambda _root: 10**13\n"  # the child does not depend on the real free space either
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


def test_replaced_content_keeps_the_file_its_handle_and_the_accounting(root) -> None:
    spool = sp.RecordSpool(root)
    handle = spool.open_handle(10)
    handle.write(b"0123456789")
    handle.close_writer()
    handle.replace_content(b"abc")
    assert (Path(handle.path).read_bytes(), handle.size) == (b"abc", 3)
    with pytest.raises(ValueError, match="larger"):
        handle.replace_content(b"longer than it was")
    handle.release()
    assert (spool.reserved_bytes, spool._written) == (0, 0)
    with pytest.raises(sp.SpoolUnavailable):
        handle.replace_content(b"")
    assert not os.path.exists(handle.path)  # a released file is not made again
    spool.close()


def test_a_release_during_a_replacement_gives_the_accounting_back_once(root, monkeypatch) -> None:
    """A cancelled record's handler releases the handle while the replacing thread still runs."""
    spool = sp.RecordSpool(root)
    held, other = spool.open_handle(10), spool.open_handle(10)
    for handle in (held, other):
        handle.write(b"0123456789")
    real_open = open

    def opened_then_released(*args: object, **kwargs: object):  # noqa: ANN202
        """The release lands once the file is open and before the handle's size is the new one: the moment a
        release that did not wait would give back the old size, and the replacement would take the shrink off again."""
        monkeypatch.setattr(sp, "open", real_open, raising=False)
        opened = real_open(*args, **kwargs)
        held.release()
        return opened

    monkeypatch.setattr(sp, "open", opened_then_released, raising=False)
    held.replace_content(b"abc")
    assert (spool.reserved_bytes, spool._written) == (10, 10)  # what `other` still holds, no more and no less
    assert not os.path.exists(held.path)
    other.release()
    assert (spool.reserved_bytes, spool._written) == (0, 0)
    spool.close()


def test_no_lockless_run(root, monkeypatch) -> None:
    import fcntl

    monkeypatch.setattr(fcntl, "flock", lambda *_a, **_k: (_ for _ in ()).throw(OSError(errno.EACCES, "no")))
    with pytest.raises(sp.SpoolUnavailable):
        sp.RecordSpool(root)
    # Nothing was left behind, least of all a run directory with no lock that a sibling would sweep.
    assert [e for e in os.listdir(root) if e.startswith((sp.RUN_PREFIX, sp.NEW_PREFIX))] == []


@pytest.mark.parametrize("code", [errno.ENOSPC, errno.EDQUOT])
def test_a_full_volume_when_the_run_is_made_is_spool_full_not_unavailable(root, monkeypatch, code) -> None:
    """No room for the run's lock file is a wait, not a reason to keep bodies in memory.
    Kills: mapping every lock error to SpoolUnavailable (the record then fell back to memory on a full disk)."""
    import fcntl

    def refuse(*_a, **_k) -> None:
        raise OSError(code, "no space")

    monkeypatch.setattr(fcntl, "flock", refuse)
    with pytest.raises(sp.SpoolFull):
        sp.RecordSpool(root)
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
    with pytest.raises(sp.SpoolBodyTooLarge, match="larger than the spool budget"):
        handle.write(b"x" * 25)  # 50 bytes in all: more than the whole budget, so no wait could ever fit it
    other = spool.open_handle(5)  # but room that is only taken by a neighbour is a wait
    with pytest.raises(sp.SpoolBudgetFull):
        handle.write(b"x" * 2)
    other.release()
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



GIB = 1024 ** 3


def test_the_free_space_check_counts_reservations_granted_but_not_yet_written(root, monkeypatch) -> None:
    """3 GiB free, an 8 GiB budget: two 768 MiB grants cannot both pass, as both would draw on the same free space.
    Kills: comparing raw free space with the floor."""
    spool = sp.RecordSpool(root, budget_bytes=8 * GIB)
    monkeypatch.setattr(sp, "_free_bytes", lambda _r: 3 * GIB)
    first = spool.open_handle(768 * 1024 ** 2)
    with pytest.raises(sp.SpoolBudgetFull, match="free-space reserve"):
        spool.open_handle(768 * 1024 ** 2)
    first.release()
    spool.open_handle(768 * 1024 ** 2).release()  # given back: the room is there again
    spool.close()


def test_written_bytes_are_not_counted_twice_against_the_free_space(root, monkeypatch) -> None:
    """Bytes a handle wrote are already out of the free space: only reserved-minus-written is still to come.
    Kills: subtracting the whole reservation (a spool half written would refuse what fits)."""
    monkeypatch.setattr(sp, "FREE_RESERVE_BYTES", 100)
    spool = sp.RecordSpool(root, budget_bytes=1000)
    free = {"n": 400}
    monkeypatch.setattr(sp, "_free_bytes", lambda _r: free["n"])
    first = spool.open_handle(200)      # 400 - 0 - 200 = 200 >= 100
    first.write(b"x" * 150)
    free["n"] -= 150                    # the volume now shows what was written
    second = spool.open_handle(100)     # 250 - (200 - 150) - 100 = 100 >= 100; counted twice it would be -50
    with pytest.raises(sp.SpoolBudgetFull):
        spool.open_handle(1)            # 250 - 150 - 1 < 100: the second's grant still counts
    first.release()
    second.release()
    assert spool.reserved_bytes == 0 and spool._written == 0
    spool.close()


def test_a_known_length_above_the_whole_budget_is_unavailable_not_a_wait(root) -> None:
    """Kills: SpoolBudgetFull for a record no wait could ever fit (it would be handed back forever)."""
    spool = sp.RecordSpool(root, budget_bytes=100)
    with pytest.raises(sp.SpoolUnavailable, match="larger than the spool budget"):
        spool.open_handle(101)
    assert spool.reserved_bytes == 0
    spool.close()


def test_capacity_failure_when_the_spool_is_made_stays_spool_full_through_the_cooldown(tmp_path, monkeypatch) -> None:
    """Kills: get_record_spool() answering None for ENOSPC (the body then stayed in memory)."""
    def full(_root: str) -> None:
        raise OSError(errno.ENOSPC, "no space", "/SENTINEL/path")

    monkeypatch.setattr(sp, "_create_record_spool", full)
    sp.set_record_spool(None)
    sp.reset_counters()
    try:
        with pytest.raises(sp.SpoolFull):
            sp.get_record_spool()
        with pytest.raises(sp.SpoolFull):  # the retry cooldown answers the same
            sp.get_record_spool()
        assert "SENTINEL" not in str(sp.spool_status())
    finally:
        sp.reset_counters()


def test_other_failures_when_the_spool_is_made_keep_the_memory_fallback(monkeypatch) -> None:
    for exc in (PermissionError(errno.EACCES, "denied"), sp.SpoolUnavailable("file system nfs4 cannot be trusted")):
        monkeypatch.setattr(sp, "_create_record_spool", lambda _r, exc=exc: (_ for _ in ()).throw(exc))
        sp.set_record_spool(None)
        sp.reset_counters()
        try:
            assert sp.get_record_spool() is None
            assert sp.get_record_spool() is None  # the cooldown too
        finally:
            sp.reset_counters()


async def test_the_spool_is_made_and_its_file_opened_off_the_event_loop(tmp_path, monkeypatch) -> None:
    """Creation runs the lock self-test in a child process and the first sweep: none of it may run on the loop.
    Kills: calling get_record_spool() or open_handle() synchronously from begin/_open."""
    import threading

    monkeypatch.setenv("INDEXING_SPOOL_DIR", str(tmp_path / "spool"))
    monkeypatch.setattr(sp, "_free_bytes", lambda _r: 10**13)
    seen: dict[str, int] = {}
    real_create, real_open = sp._create_record_spool, sp.RecordSpool.open_handle

    def create(root: str) -> sp.RecordSpool:
        seen["create"] = threading.get_ident()
        return real_create(root)

    def open_handle(self: sp.RecordSpool, size: int | None) -> sp.SpoolHandle:
        seen["open"] = threading.get_ident()
        return real_open(self, size)

    monkeypatch.setattr(sp, "_create_record_spool", create)
    monkeypatch.setattr(sp.RecordSpool, "open_handle", open_handle)
    sp.close_record_spool()
    sp.reset_counters()
    sink = sp.BodySink(threshold=10)
    try:
        await sink.begin(100)
        assert sink.handle is not None
        assert seen["create"] != threading.get_ident() and seen["open"] != threading.get_ident()
    finally:
        sink.discard()
        spool = sp.get_record_spool()
        if spool is not None:
            spool.stop_sweeper()
        sp.close_record_spool()
        sp.reset_counters()


def test_a_body_that_outgrows_its_reservation_in_a_small_budget_takes_what_is_left_not_a_whole_step(root) -> None:
    """The step is 64 MiB; a budget of 1000 bytes has room for the body. Kills: asking for the whole step (a refusal
    of room that was there, and the body of unknown length requeued for ever)."""
    spool = sp.RecordSpool(root, budget_bytes=1000)
    handle = spool.open_handle(10)
    handle.write(b"x" * 100)
    assert handle.reserved <= 1000 and handle.size == 100
    handle.release()
    spool.close()


GIB_ = 1024 ** 3


def test_a_sweep_counts_only_the_directories_it_removed(root, monkeypatch) -> None:
    """A directory that cannot be removed stays and is not counted; one another sweeper removed first is benign and
    not counted either. Kills: counting every doomed directory (the log said a leftover was gone that was not)."""
    if os.geteuid() == 0:
        pytest.skip("root can remove a directory whatever its mode")
    live = sp.RecordSpool(root)
    stuck = spawn_dying_owner(root)
    age(stuck, sp.RECORD_FLOOR_S + 5)
    os.chmod(stuck, 0o500)  # its files cannot be unlinked
    try:
        assert live.sweep() == 0 and os.path.isdir(stuck)
    finally:
        os.chmod(stuck, 0o700)
    assert live.sweep() == 1 and not os.path.exists(stuck)  # removable now: counted once
    # Another sweeper wins the race for the next one: the directory is gone before this call removes it.
    other = spawn_dying_owner(root)
    age(other, sp.RECORD_FLOOR_S + 5)
    real = sp.shutil.rmtree

    def raced(path: str, **kw: object) -> None:
        real(path)
        real(path, **kw)

    monkeypatch.setattr(sp.shutil, "rmtree", raced)
    assert live.sweep() == 0 and not os.path.exists(other)
    live.close()


def test_the_sweep_counts_a_directory_it_removes(root) -> None:
    live = sp.RecordSpool(root)
    dead = spawn_dying_owner(root)
    age(dead, sp.RECORD_FLOOR_S + 5)
    assert live.sweep() == 1 and not os.path.exists(dead)
    live.close()


_HOLDER = (
    "import os, sys\n"
    "import app.utils.spool as sp\n"
    "sp._free_bytes = lambda _root: 3 * 1024 ** 3\n"
    "s = sp.RecordSpool(sys.argv[1], budget_bytes=8 * 1024 ** 3)\n"
    "h = s.open_handle(768 * 1024 ** 2)\n"
    "print('granted', flush=True)\n"
    "sys.stdin.readline()\n"
)


def test_a_second_process_on_the_same_volume_counts_the_first_ones_grant(root, monkeypatch) -> None:
    """Two instances, one volume with 3 GiB free: the first (a real process) is granted 768 MiB, so the second's
    768 MiB would draw on the same free space and is refused. Once the first ends its grant no longer counts.
    Kills: counting only this instance's own grants."""
    monkeypatch.setattr(sp, "_free_bytes", lambda _r: 3 * GIB_)
    mine = sp.RecordSpool(root, budget_bytes=8 * GIB_)
    holder = subprocess.Popen(
        [sys.executable, "-c", _HOLDER, root], cwd=BACKEND_ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    )
    try:
        assert holder.stdout.readline().strip() == "granted"
        with pytest.raises(sp.SpoolBudgetFull, match="free-space reserve"):
            mine.open_handle(768 * 1024 ** 2)
        assert mine.reserved_bytes == 0
    finally:
        holder.communicate("\n", timeout=30)
    mine.open_handle(768 * 1024 ** 2).release()  # the owner is gone: its grant is skipped, not counted
    mine.close()


def test_a_dead_run_or_a_live_run_with_no_grant_yet_counts_nothing(root, monkeypatch) -> None:
    monkeypatch.setattr(sp, "_free_bytes", lambda _r: 3 * GIB_)
    mine = sp.RecordSpool(root, budget_bytes=8 * GIB_)
    dead = spawn_dying_owner(root)
    Path(dead, sp.GRANT).write_text(str(2 * GIB_))   # a dead run's file, however large
    other = sp.RecordSpool(root, budget_bytes=GIB_)  # a live run that has not reserved yet: no file at all
    with __import__("contextlib").suppress(FileNotFoundError):
        os.unlink(os.path.join(other.dir, sp.GRANT))
    assert mine._others_outstanding() == 0
    mine.open_handle(768 * 1024 ** 2).release()
    for each in (mine, other):
        each.close()


@pytest.mark.parametrize("fault", ["not a number", "unreadable", "probe"])
def test_a_live_run_whose_grant_cannot_be_read_makes_admission_wait(root, monkeypatch, fault) -> None:
    """A live run's grant this check cannot read may hold the very room asked for: admission waits (SpoolBudgetFull)
    instead of counting it as zero. Kills: skipping an unreadable live grant."""
    monkeypatch.setattr(sp, "_free_bytes", lambda _r: 3 * GIB_)
    mine = sp.RecordSpool(root, budget_bytes=8 * GIB_)
    other = sp.RecordSpool(root, budget_bytes=GIB_)
    grant = Path(other.dir, sp.GRANT)
    if fault == "not a number":
        grant.write_text("not a number")
    elif fault == "unreadable":
        grant.write_text("100")
        real_open = open

        def failing_open(path, *a, **k):  # noqa: ANN202
            if str(path) == str(grant):
                raise PermissionError(13, "Permission denied")
            return real_open(path, *a, **k)

        monkeypatch.setattr("builtins.open", failing_open)
    else:
        monkeypatch.setattr(sp, "owner_state", lambda path: "error" if path == other.dir else "alive")
    with pytest.raises(sp.SpoolBudgetFull, match="grant|lock"):
        mine.open_handle(1024)
    assert mine.reserved_bytes == 0
    monkeypatch.undo()
    for each in (mine, other):
        each.close()

def test_the_grant_file_follows_reserve_give_back_and_every_step_of_writes(root, monkeypatch) -> None:
    monkeypatch.setattr(sp, "GROW_STEP_BYTES", 100)
    spool = sp.RecordSpool(root, budget_bytes=10_000)
    grant = Path(spool.dir, sp.GRANT)
    handle = spool.open_handle(500)
    assert grant.read_text() == "500"
    handle.write(b"x" * 99)
    assert grant.read_text() == "500"          # between refreshes it overstates: safe
    handle.write(b"x" * 1)
    assert grant.read_text() == "400"          # a step of writes refreshed it
    handle.release()
    assert grant.read_text() == "0"
    spool.close()


def test_a_growth_step_that_does_not_fit_is_retried_with_what_the_body_needs(root, monkeypatch) -> None:
    """40 MiB above the reserve: the 64 MiB growth step is refused but the 20 MiB body fits.
    Kills: raising on the refused step."""
    mib = 1024 ** 2
    monkeypatch.setattr(sp, "_free_bytes", lambda _r: sp.FREE_RESERVE_BYTES + 40 * mib)
    spool = sp.RecordSpool(root, budget_bytes=10 * GIB_)
    handle = spool.open_handle(16 * mib)
    for _ in range(5):
        handle.write(b"z" * (4 * mib))     # 20 MiB in all: the 5th write grows past the 16 MiB reserved
    assert handle.size == 20 * mib and handle.reserved >= 20 * mib
    handle.release()
    spool.close()


def test_the_larger_growth_step_is_kept_when_it_fits(root, monkeypatch) -> None:
    mib = 1024 ** 2
    spool = sp.RecordSpool(root, budget_bytes=10 * GIB_)
    handle = spool.open_handle(mib)
    handle.write(b"z" * (2 * mib))
    assert handle.reserved == mib + sp.GROW_STEP_BYTES
    handle.release()
    spool.close()


async def test_an_unknown_length_body_with_little_room_still_spools(root, monkeypatch) -> None:
    """8 MiB above the reserve: the 16 MiB first reservation is refused but the 6 MiB already buffered fits.
    Kills: asking only for the threshold (a body that would have fit waited)."""
    mib = 1024 ** 2
    monkeypatch.setattr(sp, "_free_bytes", lambda _r: sp.FREE_RESERVE_BYTES + 8 * mib)
    spool = sp.RecordSpool(root, budget_bytes=10 * GIB_)
    sp.set_record_spool(spool)
    sink = sp.BodySink(threshold=16 * mib)
    try:
        await sink.begin(None)
        await sink.write(b"q" * (6 * mib))
        assert sink.handle is not None and sink.handle.reserved == 6 * mib
        out = sink.finish()
        assert isinstance(out, sp.SpoolHandle) and out.size == 6 * mib
        out.release()
    finally:
        sink.discard()
        spool.stop_sweeper()
        sp.set_record_spool(None)
        spool.close()
        sp.reset_counters()


async def test_a_first_open_refused_for_room_still_starts_the_sweeper(root) -> None:
    """A dead run younger than the floor can hold the room, so the first open may be refused; the periodic sweep
    must already be running by then. Kills: starting the sweeper only after a successful open."""
    spool = sp.RecordSpool(root, budget_bytes=1000)
    spool.reserve(950)  # the room another run holds
    sp.set_record_spool(spool)
    sink = sp.BodySink(threshold=5)
    try:
        with pytest.raises(sp.SpoolFull):
            await sink.begin(100)
        assert spool._sweeper is not None and not spool._sweeper.done()
        task = spool._sweeper
        spool.ensure_sweeper()
        assert spool._sweeper is task        # idempotent
    finally:
        sink.discard()
        spool.stop_sweeper()
        sp.set_record_spool(None)
        spool.close()
        sp.reset_counters()


def test_a_write_that_lands_between_the_two_reads_is_never_missed(root, monkeypatch) -> None:
    """Another run writes W bytes and shrinks its grant by W while this one admits. The others' grants are read
    before the free space, so the write is counted twice (refused, safe) or once, never neither.
    Kills: sampling the free space first (the grant is read after it shrank, the free space before it fell)."""
    monkeypatch.setattr(sp, "FREE_RESERVE_BYTES", 100)
    spool = sp.RecordSpool(root, budget_bytes=10_000)
    state = {"free": 1000, "other_grant": 500, "landed": False}

    def land_the_write() -> None:
        if not state["landed"]:      # the other run's 400 bytes reach the volume, then its grant shrinks
            state["landed"] = True
            state["free"] -= 400
            state["other_grant"] -= 400

    def free_bytes(_r: str) -> int:
        value = state["free"]
        land_the_write()
        return value

    def others() -> int:
        value = state["other_grant"]
        land_the_write()
        return value

    monkeypatch.setattr(sp, "_free_bytes", free_bytes)
    monkeypatch.setattr(spool, "_others_outstanding", others)
    # True room after the write: 600 free - 100 grant left - 100 reserve = 400; a 450 request must be refused.
    with pytest.raises(sp.SpoolBudgetFull):
        spool.reserve(450)
    assert spool.reserved_bytes == 0
    spool.close()


@pytest.mark.parametrize(("code", "expected"), [(errno.EACCES, sp.SpoolUnavailable), (errno.ENOSPC, sp.SpoolFull)])
def test_a_grant_that_cannot_be_published_is_not_granted(root, monkeypatch, code, expected) -> None:
    """The other runs see this run's room only through its grant file: an increase that cannot be written would let
    them grant the same space. Kills: logging the failure and keeping the reservation."""
    spool = sp.RecordSpool(root, budget_bytes=10 * GIB)
    real_replace = os.replace

    def failing_replace(src: str, dst: str) -> None:
        if dst.endswith(sp.GRANT):
            raise OSError(code, os.strerror(code))
        real_replace(src, dst)

    monkeypatch.setattr(sp.os, "replace", failing_replace)
    with pytest.raises(expected):
        spool.reserve(1024)
    assert spool.reserved_bytes == 0
    monkeypatch.setattr(sp.os, "replace", real_replace)
    spool.reserve(1024)              # published again, granted again
    assert spool.reserved_bytes == 1024
    spool.close()


def _grant_writes_fail(monkeypatch) -> None:
    real_replace = os.replace

    def failing_replace(src: str, dst: str) -> None:
        if dst.endswith(sp.GRANT):
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        real_replace(src, dst)

    monkeypatch.setattr(sp.os, "replace", failing_replace)


def test_a_shrink_that_could_not_be_written_is_written_again_once_the_volume_recovers(root, monkeypatch) -> None:
    """The file keeps overstating after a failed shrink (safe), and the retry puts the true figure back.
    Kills: a shrink failure that is only logged, so an idle owner keeps the other runs' admissions waiting."""
    spool = sp.RecordSpool(root, budget_bytes=10 * GIB)
    grant = Path(spool.dir, sp.GRANT)
    handle = spool.open_handle(768)
    assert grant.read_text() == "768"
    _grant_writes_fail(monkeypatch)
    handle.release()
    assert grant.read_text() == "768"        # overstates: never lets another run grant the same room
    assert spool.retry_stale_grant() is True  # still failing: still stale
    monkeypatch.undo()
    assert spool.retry_stale_grant() is False
    assert grant.read_text() == "0"
    assert spool.retry_stale_grant() is False  # nothing to do
    spool.close()


async def test_the_sweep_task_rewrites_a_stale_grant_while_the_owner_is_idle(root, monkeypatch) -> None:
    """Nothing else publishes for an owner with no reservations: the sweep task does, within GRANT_RETRY_S, without
    waiting for the next sweep. Kills: retrying only on the owner's next reserve or release."""
    from tests.support.eventually import until

    monkeypatch.setattr(sp, "GRANT_RETRY_S", 0.01)
    real_replace = os.replace
    spool = sp.RecordSpool(root, budget_bytes=10 * GIB)
    grant = Path(spool.dir, sp.GRANT)
    handle = spool.open_handle(768)
    sweeps: list[int] = []
    monkeypatch.setattr(spool, "sweep", lambda: sweeps.append(1) or 0)
    _grant_writes_fail(monkeypatch)
    handle.release()
    assert grant.read_text() == "768"
    spool.ensure_sweeper(interval_s=3600.0)
    try:
        assert await until(lambda: len(sweeps) == 1)
        monkeypatch.setattr(sp.os, "replace", real_replace)
        assert await until(lambda: grant.read_text() == "0")
        assert len(sweeps) == 1, "the retry does not sweep again before the interval"
    finally:
        spool.stop_sweeper()
        spool.close()


@pytest.mark.parametrize(("error", "waits"), [(PermissionError(13, "Permission denied"), True),
                                              (FileNotFoundError(2, "No such file"), False)])
def test_a_run_entry_that_cannot_be_inspected_makes_admission_wait_unless_it_is_gone(root, monkeypatch, error, waits) -> None:
    """A run directory whose type cannot be read may be a live run with a grant: admission waits. One removed since the
    listing holds nothing. Kills: skipping every entry whose ``is_dir`` raises."""
    monkeypatch.setattr(sp, "_free_bytes", lambda _r: 3 * GIB_)
    mine = sp.RecordSpool(root, budget_bytes=8 * GIB_)
    real_scandir = os.scandir

    class Uninspectable:
        name = f"{sp.RUN_PREFIX}ghost"
        path = os.path.join(root, f"{sp.RUN_PREFIX}ghost")

        def is_dir(self, *, follow_symlinks: bool = True) -> bool:
            raise error

    def scandir(path):  # noqa: ANN202
        return [*list(real_scandir(path)), Uninspectable()] if str(path) == str(mine.root) else real_scandir(path)

    monkeypatch.setattr(sp.os, "scandir", scandir)
    if waits:
        with pytest.raises(sp.SpoolBudgetFull, match="cannot be inspected"):
            mine.open_handle(1024)
    else:
        mine.open_handle(1024).release()
    monkeypatch.undo()
    mine.close()

