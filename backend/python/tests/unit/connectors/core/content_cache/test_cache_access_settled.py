"""``CacheAccess``: one ``.access`` file (stamp and settled or unsettled) with a real owner file of a live second process
(not a patched ``_in_use``). A change of account drops every repository nobody uses and names the others; the state is
settled only once nothing was busy. Needless loss of the new account's own fills is accepted; keeping another account's
bytes is not."""
from __future__ import annotations

import dataclasses
import json
import os
import random
import shutil
import subprocess
import sys
import threading
import time
from typing import TYPE_CHECKING

import pytest

from app.connectors.core.base.content_cache import layout
from app.connectors.core.base.content_cache.access import (
    FOREIGN_CLAIM_SKEW_S,
    FOREIGN_CLAIM_TTL_S,
    STAMP_FILE,
    STATE_LEFTOVER_S,
    UNKNOWN,
    CacheAccess,
    access_stamp,
)
from app.connectors.core.base.content_cache.owner import (
    HeartbeatWatcher,
    new_owner,
    reader_owner_file,
    start_ticks_of,
    write_owner,
)
from app.connectors.core.base.content_cache.types import RepoKey

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

A, B, C = access_stamp("maya", ""), access_stamp("rita", ""), access_stamp("omar", "")
K = {n: RepoKey("o", "c", n) for n in ("r1", "r2", "r3", "r4", "r5")}


def _fill(root: Path, name: str, who: str = "x") -> Path:
    d = layout.repo_dir(root, K[name])
    (d / "content.git" / "objects").mkdir(parents=True, exist_ok=True)
    (d / "content.git" / "objects" / "blob").write_text(who)
    return d


def _who(root: Path, name: str) -> str | None:
    p = layout.repo_dir(root, K[name]) / "content.git" / "objects" / "blob"
    return p.read_text() if p.exists() else None


def _cdir(root: Path) -> Path:
    return layout.connector_dir(root, "o", "c")


def _state(root: Path) -> str:
    return (_cdir(root) / STAMP_FILE).read_text("ascii")


def _dir_of(root: Path, name: str) -> str:
    return layout.repo_dir(root, K[name]).name


class _Holder:
    """A live second process that owns one repository (its owner file in the repo dir)."""

    def __init__(self, root: Path, name: str) -> None:
        self.proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        owner = dataclasses.replace(new_owner(), pid=self.proc.pid, start_ticks=start_ticks_of(self.proc.pid) or 0)
        self.file = reader_owner_file(layout.repo_dir(root, K[name]), self.proc.pid)
        write_owner(self.file, owner)

    def free(self) -> None:
        self.proc.kill()
        self.proc.wait()
        self.file.unlink(missing_ok=True)


@pytest.fixture
def holders() -> Iterator[list[_Holder]]:
    made: list[_Holder] = []
    yield made
    for h in made:
        if h.proc.poll() is None:
            h.proc.kill()
            h.proc.wait()


def _start(root: Path, *names: str, who: str = "A") -> CacheAccess:
    acc = CacheAccess(root)
    assert acc.check("o", "c", A)
    for n in names:
        _fill(root, n, who)
    return acc


def test_the_first_look_records_the_account_before_the_connector_has_any_directory(tmp_path: Path) -> None:
    root = tmp_path / "never-created"
    result = CacheAccess(root).check("o", "c", A)
    assert result and result.busy == frozenset()
    assert _state(root) == f"{A} settled"
    assert _cdir(root).stat().st_mode & 0o777 == 0o700
    _fill(root, "r1")  # what the first account fills afterwards goes when another account arrives
    assert CacheAccess(root).check("o", "c", B)
    assert _who(root, "r1") is None


def test_the_first_look_keeps_what_is_already_there_and_records_the_account(tmp_path: Path) -> None:
    _fill(tmp_path, "r1")  # a cache from before the state file existed
    assert CacheAccess(tmp_path).check("o", "c", A) and _who(tmp_path, "r1") == "x"
    assert _state(tmp_path) == f"{A} settled"


def test_hidden_entries_of_the_connector_directory_are_not_repositories(tmp_path: Path) -> None:
    acc = _start(tmp_path, "r1")
    (_cdir(tmp_path) / ".idle-age").write_text("60.0")
    (_cdir(tmp_path) / ".git-home").mkdir()
    assert acc.check("o", "c", B)
    assert (_cdir(tmp_path) / ".idle-age").exists() and (_cdir(tmp_path) / ".git-home").is_dir() and _who(tmp_path, "r1") is None


def test_the_same_account_keeps_everything(tmp_path: Path) -> None:
    acc = _start(tmp_path, "r1", "r2")
    assert acc.check("o", "c", A) and _who(tmp_path, "r1") == "A" and _who(tmp_path, "r2") == "A"


def test_another_account_drops_what_nobody_uses_and_settles(tmp_path: Path) -> None:
    acc = _start(tmp_path, "r1", "r2")
    result = acc.check("o", "c", B)
    assert result and not result.busy
    assert _who(tmp_path, "r1") is None and _who(tmp_path, "r2") is None
    assert _state(tmp_path) == f"{B} settled"


def test_a_busy_repository_stays_named_and_the_state_is_unsettled_until_it_is_free(tmp_path: Path, holders: list[_Holder]) -> None:
    acc = _start(tmp_path, "r1", "r2", "r3")
    holder = _Holder(tmp_path, "r1")
    holders.append(holder)
    result = acc.check("o", "c", B)
    assert not result and result.busy == frozenset({_dir_of(tmp_path, "r1")})
    assert _who(tmp_path, "r1") == "A" and _who(tmp_path, "r2") is None and _who(tmp_path, "r3") is None
    assert _state(tmp_path) == f"{B} unsettled"
    assert not acc.owns("o", "c", B) and not acc.owns("o", "c", A)
    # still busy: still unsettled, still named; a repository the new account filled meanwhile goes too (accepted loss)
    _fill(tmp_path, "r2", "B")
    again = acc.check("o", "c", B)
    assert not again and again.busy == result.busy and _who(tmp_path, "r2") is None
    holder.free()
    done = acc.check("o", "c", B)
    assert done and not done.busy
    assert _who(tmp_path, "r1") is None, "the previous account's busy repository was never dropped"
    assert _state(tmp_path) == f"{B} settled" and acc.owns("o", "c", B)
    _fill(tmp_path, "r2", "B")  # settled: the new account's fills stay
    assert acc.check("o", "c", B) and _who(tmp_path, "r2") == "B"


def test_a_b_back_to_a_while_busy_does_not_keep_the_second_accounts_fills(tmp_path: Path, holders: list[_Holder]) -> None:
    acc = _start(tmp_path, "r1", "r2")
    holder = _Holder(tmp_path, "r1")
    holders.append(holder)
    assert not acc.check("o", "c", B)
    _fill(tmp_path, "r4", "B")
    assert not acc.check("o", "c", A), "back to A: B's state is unsettled, so A is not settled either"
    assert _who(tmp_path, "r4") is None, "B's fetch is served under A's stamp"
    holder.free()
    assert acc.check("o", "c", A) and _who(tmp_path, "r1") is None


def test_a_b_c_every_change_drops_everything_that_is_not_busy(tmp_path: Path, holders: list[_Holder]) -> None:
    acc = _start(tmp_path, "r1", "r2")
    holder = _Holder(tmp_path, "r1")
    holders.append(holder)
    assert not acc.check("o", "c", B)
    _fill(tmp_path, "r2", "B")
    assert not acc.check("o", "c", C)
    assert _who(tmp_path, "r2") is None, "the second account's fill survived into the third account's cache"
    assert _state(tmp_path) == f"{C} unsettled"
    holder.free()
    assert acc.check("o", "c", C) and _who(tmp_path, "r1") is None


def test_a_b_a_b_a_with_two_busy_repositories_never_keeps_the_other_accounts_fetch(tmp_path: Path, holders: list[_Holder]) -> None:
    acc = _start(tmp_path, "r1")
    h1 = _Holder(tmp_path, "r1")
    holders.append(h1)
    assert not acc.check("o", "c", B)
    _fill(tmp_path, "r2", "B")
    h2 = _Holder(tmp_path, "r2")
    holders.append(h2)
    assert not acc.check("o", "c", A)
    assert not acc.check("o", "c", B)
    assert not acc.check("o", "c", A)
    h1.free()
    h2.free()
    assert acc.check("o", "c", A)
    assert _who(tmp_path, "r2") is None, "A settled and kept B's fetch"


def test_the_busy_repository_is_deleted_meanwhile_and_the_state_settles(tmp_path: Path, holders: list[_Holder]) -> None:
    acc = _start(tmp_path, "r1", "r2")
    holder = _Holder(tmp_path, "r1")
    holders.append(holder)
    assert not acc.check("o", "c", B)
    holder.free()
    shutil.rmtree(layout.repo_dir(tmp_path, K["r1"]))
    assert acc.check("o", "c", B)
    assert _state(tmp_path) == f"{B} settled"


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_a_repository_that_cannot_be_removed_is_set_aside_and_the_cache_settles(tmp_path: Path) -> None:
    acc = _start(tmp_path, "r1")
    repo = layout.repo_dir(tmp_path, K["r1"])
    (repo / "content.git" / "objects" / "pack").write_text("A")
    repo.chmod(0o500)  # nothing in it can be removed, and it cannot change its parent
    try:
        result = acc.check("o", "c", B)
        assert result and not result.busy and not repo.exists()
        assert _state(tmp_path) == f"{B} settled" and acc.owns("o", "c", B)
        aside = [p for p in _cdir(tmp_path).iterdir() if p.name.startswith(".trash.")]
        assert len(aside) == 1, "kept next to where it was until the sweeper can delete it"
    finally:
        for p in _cdir(tmp_path).glob(".trash.*"):
            p.chmod(0o700)


def test_a_repository_that_cannot_be_removed_or_moved_counts_as_busy_and_is_named_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from app.connectors.core.base.content_cache import access as access_mod

    acc = _start(tmp_path, "r1", "r2")
    stuck = layout.repo_dir(tmp_path, K["r1"])
    real_rmtree = shutil.rmtree
    monkeypatch.setattr(access_mod.shutil, "rmtree", lambda p, *a, **k: None if os.fspath(p) == os.fspath(stuck) else real_rmtree(p, *a, **k))
    monkeypatch.setattr(access_mod.os, "rename", lambda *_a, **_k: (_ for _ in ()).throw(PermissionError("no")))
    access_mod._WARNED_STUCK.clear()
    with caplog.at_level("WARNING"):
        first, second = acc.check("o", "c", B), acc.check("o", "c", B)
    for result in (first, second):
        assert not result and result.busy == frozenset({stuck.name})
    assert _state(tmp_path) == f"{B} unsettled" and not acc.owns("o", "c", B)
    assert [r.message for r in caplog.records if "cannot_be_removed" in r.message] == [
        f"content_cache.access_repo_cannot_be_removed repo={stuck.name}"
    ], "one warning per process, naming the repository"
    monkeypatch.undo()
    assert acc.check("o", "c", B) and _who(tmp_path, "r1") is None


def test_drop_repo_refuses_a_repository_another_process_uses(tmp_path: Path, holders: list[_Holder]) -> None:
    acc = _start(tmp_path, "r1", "r2")
    holder = _Holder(tmp_path, "r1")
    holders.append(holder)
    assert acc.drop_repo(K["r1"]) is False and _who(tmp_path, "r1") == "A", "a repository in use is kept"
    assert acc.drop_repo(K["r2"]) is True and _who(tmp_path, "r2") is None
    holder.free()
    assert acc.drop_repo(K["r1"]) is True and _who(tmp_path, "r1") is None
    assert acc.drop_repo(K["r3"]) is True, "nothing there: nothing to keep"


# -- unreadable state is an unknown account: everything goes, nothing is settled ------------------------------------------
@pytest.mark.parametrize(
    "content",
    [b"", b"\n", b"\xff\xfe", b"\x00\x00", A.encode(), f"{A} maybe".encode(), f"{A} settled extra".encode(), f"{UNKNOWN} settled".encode(), A.encode()[:9]],
    ids=["empty", "newline", "bad-utf8", "nul", "stamp-only", "bad-flag", "extra-word", "unknown-settled", "torn"],
)
def test_an_unreadable_state_file_is_owned_by_nobody_and_drops_the_cache(tmp_path: Path, content: bytes) -> None:
    acc = _start(tmp_path, "r1", "r2")
    (_cdir(tmp_path) / STAMP_FILE).write_bytes(content)
    assert not acc.owns("o", "c", A) and not acc.owns("o", "c", B)
    result = acc.check("o", "c", B)  # never raises
    assert result and _who(tmp_path, "r1") is None and _who(tmp_path, "r2") is None
    assert _state(tmp_path) == f"{B} settled" and acc.owns("o", "c", B)


def test_a_corrupt_state_between_a_and_bs_fill_drops_bs_fill(tmp_path: Path) -> None:
    """Reading the unreadable state as 'settled' would keep what B fetched into the previous account's cache."""
    acc = _start(tmp_path, "r1")
    (_cdir(tmp_path) / STAMP_FILE).write_bytes(b"\xff\xfe")
    _fill(tmp_path, "r2", "B")
    assert acc.check("o", "c", B) and _who(tmp_path, "r2") is None and _who(tmp_path, "r1") is None


def test_owns_is_true_only_for_the_settled_stamp(tmp_path: Path, holders: list[_Holder]) -> None:
    acc = CacheAccess(tmp_path)
    assert not acc.owns("o", "c", A), "nothing stored yet"
    acc = _start(tmp_path, "r1", "r2")
    assert acc.owns("o", "c", A) and not acc.owns("o", "c", B)
    holder = _Holder(tmp_path, "r1")
    holders.append(holder)
    assert not acc.check("o", "c", B)
    assert not acc.owns("o", "c", B) and not acc.owns("o", "c", A)
    holder.free()
    assert acc.check("o", "c", B) and acc.owns("o", "c", B) and not acc.owns("o", "c", A)


# -- crashes ---------------------------------------------------------------------------------------------------------
def test_a_crash_before_the_state_is_written_drops_again_next_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    acc = _start(tmp_path, "r1", "r2")
    real = CacheAccess._write

    def die(path, text, enc):  # noqa: ANN202
        raise SystemExit("killed")

    monkeypatch.setattr(CacheAccess, "_write", staticmethod(die))
    with pytest.raises(SystemExit):
        acc.check("o", "c", B)
    monkeypatch.setattr(CacheAccess, "_write", staticmethod(real))
    assert _state(tmp_path) == f"{A} settled"
    _fill(tmp_path, "r2", "B")
    assert CacheAccess(tmp_path).check("o", "c", B) and _who(tmp_path, "r2") is None


def test_a_crash_after_the_drops_loses_the_new_accounts_own_fills_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    acc = _start(tmp_path, "r1", "r2")
    real = shutil.rmtree
    calls: list[str] = []

    def rmtree_once(p, *a, **k):  # noqa: ANN202
        calls.append(str(p))
        if len(calls) == 2:
            raise SystemExit("killed")
        return real(p, *a, **k)

    monkeypatch.setattr(shutil, "rmtree", rmtree_once)
    with pytest.raises(SystemExit):
        acc.check("o", "c", B)
    monkeypatch.setattr(shutil, "rmtree", real)
    assert _state(tmp_path) == f"{B} unsettled", "the new account's state was written before the scan, unsettled"
    assert not acc.owns("o", "c", A) and not acc.owns("o", "c", B)
    assert CacheAccess(tmp_path).check("o", "c", B)
    assert _who(tmp_path, "r1") is None and _who(tmp_path, "r2") is None


# -- writes ----------------------------------------------------------------------------------------------------------
def test_every_write_has_a_temp_file_of_its_own(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two writers of one file (two threads, two processes) never share a temp name: one's replace cannot move a file the
    other has just truncated, which a reader would see as empty."""
    seen: list[str] = []
    real = os.replace

    def spy(src: object, dst: object) -> None:
        seen.append(str(src))
        real(src, dst)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "replace", spy)
    target = tmp_path / STAMP_FILE
    CacheAccess._write(target, "a", "ascii")
    CacheAccess._write(target, "b", "ascii")
    assert len(set(seen)) == 2 and target.read_text("ascii") == "b"
    assert sorted(p.name for p in tmp_path.iterdir()) == [STAMP_FILE]


def test_a_failed_write_leaves_no_temp_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(src: object, dst: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError, match="space"):
        CacheAccess._write(tmp_path / STAMP_FILE, "a", "ascii")
    assert list(tmp_path.iterdir()) == []


def test_eight_threads_check_at_once_and_leave_one_readable_state(tmp_path: Path, holders: list[_Holder]) -> None:
    _start(tmp_path, "r1", "r2", "r3")
    holder = _Holder(tmp_path, "r1")
    holders.append(holder)
    errors: list[BaseException] = []
    barrier = threading.Barrier(8)

    def run() -> None:
        try:
            barrier.wait()
            for _ in range(20):
                CacheAccess(tmp_path).check("o", "c", B)
        except BaseException as e:
            errors.append(e)

    ts = [threading.Thread(target=run) for _ in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert not errors, errors
    assert _state(tmp_path) == f"{B} unsettled"
    holder.free()
    assert CacheAccess(tmp_path).check("o", "c", B)
    assert [p.name for p in _cdir(tmp_path).iterdir() if p.name.endswith(".tmp")] == []


def test_two_os_processes_race_the_same_settle(tmp_path: Path) -> None:
    _start(tmp_path, "r1", "r2", "r3")
    code = (
        "import sys; from pathlib import Path; "
        "from app.connectors.core.base.content_cache.access import CacheAccess; "
        f"[CacheAccess(Path(sys.argv[1])).check('o', 'c', '{B}') for _ in range(50)]"
    )
    procs = [subprocess.Popen([sys.executable, "-c", code, str(tmp_path)], cwd=os.getcwd()) for _ in range(4)]
    assert all(p.wait() == 0 for p in procs)
    assert _state(tmp_path) == f"{B} settled"
    assert all(_who(tmp_path, n) is None for n in ("r1", "r2", "r3"))


# -- random bytes in the state file never raise and never keep another account's cache ---------------------------------
def _junk(rng: random.Random) -> bytes:
    kind = rng.randrange(7)
    if kind == 0:
        return b""
    if kind == 1:
        return bytes(rng.randrange(256) for _ in range(rng.randrange(1, 80)))
    if kind == 2:
        return (rng.choice([A, B, C]) + " settled\n").encode() + bytes(rng.randrange(128, 256) for _ in range(5))
    if kind == 3:
        return " ".join([rng.choice([A, B, C, "", " "]), rng.choice(["settled", "unsettled", "x", ""])]).encode()
    if kind == 4:
        return f"{rng.choice([A, B, C])} settled".encode()[: rng.randrange(1, 40)]  # torn
    if kind == 5:
        return "é".encode() + A.encode()
    return b"\x00" * rng.randrange(1, 40)


@pytest.mark.parametrize("seed", [1521810232, 2598097995, *range(120)])
def test_random_bytes_never_raise_and_never_keep_another_accounts_cache(tmp_path: Path, seed: int) -> None:
    rng = random.Random(seed)
    acc = _start(tmp_path, "r1")
    (_cdir(tmp_path) / STAMP_FILE).write_bytes(_junk(rng))
    who = rng.choice([A, B])
    stored = (_cdir(tmp_path) / STAMP_FILE).read_bytes()
    owned = acc.owns("o", "c", who)
    assert owned == (stored == f"{who} settled".encode()), f"seed={seed}"
    result = acc.check("o", "c", who)  # never raises
    assert result, f"seed={seed}: nothing is busy, so it settles"
    assert _state(tmp_path) == f"{who} settled" and acc.owns("o", "c", who)
    if stored != f"{who} settled".encode() and who == B:
        assert _who(tmp_path, "r1") is None, f"seed={seed}: B kept A's r1 after junk {stored!r}"


@pytest.mark.parametrize("mixed", [False, True])
def test_eight_threads_with_mixed_accounts_leave_a_readable_state_and_no_temp_file(tmp_path: Path, mixed: bool) -> None:
    rng = random.Random(7)
    _start(tmp_path)
    errors: list[BaseException] = []
    for rnd in range(30):
        for n in ("r1", "r2", "r3"):
            _fill(tmp_path, n)
        stamps = [rng.choice([A, B, C]) if mixed else (B if rnd % 2 == 0 else A) for _ in range(8)]
        barrier = threading.Barrier(8)

        def go(s: str, barrier: threading.Barrier = barrier) -> None:
            try:
                barrier.wait()
                CacheAccess(tmp_path).check("o", "c", s)
                CacheAccess(tmp_path).owns("o", "c", s)
            except BaseException as e:
                errors.append(e)

        ts = [threading.Thread(target=go, args=(s,)) for s in stamps]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        assert [p.name for p in _cdir(tmp_path).iterdir() if p.name.endswith(".tmp")] == []
        assert not errors, repr(errors[0])
        assert _state(tmp_path) in {f"{x} settled" for x in (A, B, C)}



@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
async def test_the_sweeper_empties_what_was_set_aside_even_when_it_cannot_be_written(tmp_path: Path) -> None:
    from app.connectors.core.base.content_cache.sweeper import Sweeper

    async def live(_org: str, _connector: str) -> str:
        return "ACTIVE"

    for place in (tmp_path / ".trash" / "aaaa", _cdir(tmp_path) / ".trash.bbbb"):
        (place / "content.git" / "objects").mkdir(parents=True)
        (place / "content.git" / "objects" / "pack").write_text("A")
        place.chmod(0o500)
    _fill(tmp_path, "r1", "B")
    await Sweeper(tmp_path).run_once(0.0, live)
    assert list((tmp_path / ".trash").iterdir()) == [] and not [p for p in _cdir(tmp_path).iterdir() if p.name.startswith(".trash.")]
    assert _who(tmp_path, "r1") == "B", "a live repository is not touched"


# -- the lease: the busy marker a caller holds while git works in a repository -------------------------------------------
def test_a_lease_makes_the_repository_busy_for_every_check_until_released(tmp_path: Path) -> None:
    acc = _start(tmp_path, "r1", "r2")
    lease = acc.claim(K["r1"])
    result = acc.check("o", "c", B)
    assert not result and result.busy == frozenset({_dir_of(tmp_path, "r1")})
    assert _who(tmp_path, "r1") == "A" and _who(tmp_path, "r2") is None
    lease.release()
    lease.release()  # idempotent
    assert acc.check("o", "c", B) and _who(tmp_path, "r1") is None


def test_the_lease_marker_stays_until_the_last_of_two_leases_is_released(tmp_path: Path) -> None:
    from app.connectors.core.base.content_cache import access as access_mod

    acc = _start(tmp_path, "r1")
    first, second = acc.claim(K["r1"]), acc.claim(K["r1"])
    first.release()
    first.release()  # twice: still one lease of the two
    assert not acc.check("o", "c", B), "one lease is still held"
    second.release()
    assert acc.check("o", "c", B) and access_mod._LEASES == {}


def test_current_is_the_stored_stamp_settled_or_not(tmp_path: Path) -> None:
    acc = _start(tmp_path, "r1")
    lease = acc.claim(K["r1"])
    assert acc.current("o", "c", A) and not acc.current("o", "c", B)
    assert not acc.check("o", "c", B)  # unsettled for B
    assert acc.current("o", "c", B) and not acc.owns("o", "c", B) and not acc.current("o", "c", A)
    lease.release()


def test_the_stuck_warning_is_per_connector_and_per_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    from app.connectors.core.base.content_cache import access as access_mod

    stuck = {layout.repo_dir(tmp_path, RepoKey("o", c, "r1")) for c in ("c", "c2")}
    for p in stuck:
        (p / "content.git").mkdir(parents=True)
    real_rmtree = shutil.rmtree
    monkeypatch.setattr(access_mod.shutil, "rmtree", lambda p, *a, **k: None if os.fspath(p) in {os.fspath(x) for x in stuck} else real_rmtree(p, *a, **k))
    monkeypatch.setattr(access_mod.os, "rename", lambda *_a, **_k: (_ for _ in ()).throw(PermissionError("no")))
    access_mod._WARNED_STUCK.clear()
    acc = CacheAccess(tmp_path)
    for connector in ("c", "c2"):
        assert acc.check("o", connector, A)
        for p in stuck:
            (p / "content.git").mkdir(parents=True, exist_ok=True)
    with caplog.at_level("WARNING"):
        for connector in ("c", "c2", "c", "c2"):
            acc.check("o", connector, B)
        first_run = [r.message for r in caplog.records if "cannot_be_removed" in r.message]
        CacheAccess.start_run()
        acc.check("o", "c", B)
        second_run = [r.message for r in caplog.records if "cannot_be_removed" in r.message]
    assert len(first_run) == 2, "one per connector and repository, the same repository id of another connector included"
    assert len(second_run) == 3, "named again in the next run"


# -- the state is written (unsettled) before the scan --------------------------------------------------------------
def test_the_new_state_is_written_unsettled_before_the_scan_and_settled_after(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    acc = _start(tmp_path, "r1", "r2")
    seen: list[tuple[str, str]] = []
    real_in_use = CacheAccess._in_use

    def spy(self: CacheAccess, repo: Path) -> bool:
        seen.append((repo.name, _state(tmp_path)))
        return real_in_use(self, repo)

    monkeypatch.setattr(CacheAccess, "_in_use", spy)
    assert acc.check("o", "c", B)
    assert seen and all(state == f"{B} unsettled" for _name, state in seen), seen
    assert _state(tmp_path) == f"{B} settled"


def test_an_old_account_claiming_during_the_scan_is_not_owner_and_the_check_does_not_settle_over_its_fill(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """B's check has dropped r1 and goes on to r2; A (old instance) claims r1 then asks owns(A): the state is B's, unsettled, so
    A is not owner. A's own check meanwhile finds B's running (contended): nothing is used, and B's settle does not hold A's fill."""
    acc = _start(tmp_path, "r1", "r2")
    outcome: list[object] = []
    real_in_use = CacheAccess._in_use
    r1 = _dir_of(tmp_path, "r1")

    def hook(self: CacheAccess, repo: Path) -> bool:
        if repo.name != r1 and not outcome:
            lease = self.claim(K["r1"])
            outcome.append(self.owns("o", "c", A))
            outcome.append(CacheAccess(tmp_path).check("o", "c", A))  # A's check while B's runs
            lease.release()
        return real_in_use(self, repo)

    monkeypatch.setattr(CacheAccess, "_in_use", hook)
    assert acc.check("o", "c", B)
    owned, a_check = outcome
    assert owned is False, "A read its old settled state during B's scan"
    assert not a_check and a_check.contended, "two checks of one connector ran together"
    assert acc.owns("o", "c", B)


def test_a_check_that_finds_another_running_uses_nothing_this_time(tmp_path: Path) -> None:
    import fcntl

    acc = _start(tmp_path, "r1")
    fd = os.open(_cdir(tmp_path) / ".access.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        result = acc.check("o", "c", B)
        assert not result and result.contended and _who(tmp_path, "r1") == "A" and _state(tmp_path) == f"{A} settled"
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    assert acc.check("o", "c", B)


# -- a claim of another host: its age counts, from either side of now; the sweeper agrees with the check -----------------------
def _foreign_claim_file(root: Path, name: str, age_s: float) -> Path:
    repo = layout.repo_dir(root, K[name])
    (repo / "content.git").mkdir(parents=True, exist_ok=True)
    owner = new_owner()
    data = {k: getattr(owner, k) for k in owner.__slots__}
    data["hostname"] = "other-host-" + data["hostname"]
    claim = reader_owner_file(repo, 4244)
    claim.write_text(json.dumps(data))
    when = time.time() - age_s
    os.utime(claim, (when, when))
    return claim


def _beatless_watcher(root: Path, name: str) -> HeartbeatWatcher:
    """A watcher that has seen the repository's owner files once and whose clock then moved on: no heartbeat came, so only the
    claim's own age can keep a claim of another host alive."""
    from app.connectors.core.base.content_cache.owner import judge_dir

    now = [100.0]
    watcher = HeartbeatWatcher(lambda: now[0])
    judge_dir(layout.repo_dir(root, K[name]), watcher)
    now[0] = 200.0
    return watcher


def _other_account_checks(root: Path) -> object:
    (_cdir(root) / STAMP_FILE).write_text(f"{A} settled")
    return CacheAccess(root, _beatless_watcher(root, "r1")).check("o", "c", B)


@pytest.mark.parametrize(
    ("age", "live"),
    [(0.0, True), (FOREIGN_CLAIM_TTL_S - 30, True), (FOREIGN_CLAIM_TTL_S + 30, False), (-60.0, True), (-(FOREIGN_CLAIM_SKEW_S + 60), False), (-10 * 365 * 86400.0, False)],
)
def test_a_claim_of_another_host_is_live_inside_the_ttl_and_the_clock_skew_and_stale_outside_it(tmp_path: Path, age: float, live: bool) -> None:
    _fill(tmp_path, "r1")
    _foreign_claim_file(tmp_path, "r1", age)
    got = _other_account_checks(tmp_path)
    assert bool(got) is (not live)
    assert layout.repo_dir(tmp_path, K["r1"]).exists() is live, "a claim dated far ahead keeps the repository for ever"


def _idle_sweeper(root: Path):  # noqa: ANN202
    from app.connectors.core.base.content_cache.sweeper import Sweeper

    return Sweeper(root, watcher=_beatless_watcher(root, "r1"), idle_repo_s=3600.0)


@pytest.mark.parametrize(("age", "kept"), [(60.0, True), (FOREIGN_CLAIM_TTL_S + 60, False)])
def test_the_sweepers_idle_drop_follows_the_same_rule_for_a_claim_of_another_host(tmp_path: Path, age: float, kept: bool) -> None:
    from app.connectors.core.base.content_cache.sweeper import SweepReport

    repo = _fill(tmp_path, "r1")
    _foreign_claim_file(tmp_path, "r1", age)
    old = time.time() - 10 * 86400
    for path in (repo, repo / "content.git", repo / "content.git" / "objects", repo / "content.git" / "objects" / "blob"):
        os.utime(path, (old, old))
    _idle_sweeper(tmp_path)._idle(repo, time.time(), SweepReport(), 3600.0)
    assert repo.exists() is kept


# -- the temp files of a state write that was killed ------------------------------------------------------------------------------
def test_old_temp_files_of_a_killed_state_write_are_removed_by_the_next_check_and_by_the_sweeper(tmp_path: Path) -> None:
    from app.connectors.core.base.content_cache.sweeper import SweepReport

    _fill(tmp_path, "r1")
    (_cdir(tmp_path) / STAMP_FILE).write_text(f"{A} settled")
    old, fresh = _cdir(tmp_path) / f"{STAMP_FILE}.old1.tmp", _cdir(tmp_path) / f"{STAMP_FILE}.fresh.tmp"
    old.write_text("x")
    fresh.write_text("x")
    gone = time.time() - STATE_LEFTOVER_S - 60
    os.utime(old, (gone, gone))
    CacheAccess(tmp_path, HeartbeatWatcher()).check("o", "c", B)
    assert not old.exists() and fresh.exists(), "an old leftover stays, or a young temp file (a write in progress) was removed"
    again = _cdir(tmp_path) / f"{STAMP_FILE}.old2.tmp"
    again.write_text("x")
    os.utime(again, (gone, gone))
    _idle_sweeper(tmp_path)._sweep_live(_cdir(tmp_path), time.time(), SweepReport(), None)
    assert not again.exists()


# -- a claim cannot land between the question "is it in use" and the delete ---------------------------------------------------------
def test_a_claim_that_comes_between_the_in_use_test_and_the_delete_waits_and_lands_in_a_fresh_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.connectors.core.base.content_cache.access import _LEASES, Lease

    repo = _fill(tmp_path, "r1", "maya")
    (_cdir(tmp_path) / STAMP_FILE).write_text(f"{A} settled")
    real, order, leases = CacheAccess._in_use, [], []

    def claim() -> None:
        leases.append(Lease.claim(repo))
        order.append("claimed")

    def in_use(self: CacheAccess, path: Path) -> bool:
        found = real(self, path)
        if path == repo and not order:  # the gate's claim arrives right after the answer "free", before the delete
            order.append("asked")
            thread = threading.Thread(target=claim)
            thread.start()
            thread.join(0.5)
            assert order == ["asked"], "the claim was written while the delete was under way"
            leases.append(thread)
        return found

    monkeypatch.setattr(CacheAccess, "_in_use", in_use)
    got = CacheAccess(tmp_path, HeartbeatWatcher()).check("o", "c", B)
    leases[0].join(10)
    try:
        assert got and order == ["asked", "claimed"]
        assert _who(tmp_path, "r1") is None, "maya's bytes stayed under a claim of the new account"
        assert reader_owner_file(repo, os.getpid()).exists() and _LEASES.get(str(repo)) == 1, "the claim has no file in the fresh directory"
    finally:
        leases[1].release()


def test_a_claim_that_was_there_first_keeps_the_repository(tmp_path: Path) -> None:
    from app.connectors.core.base.content_cache.access import Lease

    repo = _fill(tmp_path, "r1", "maya")
    (_cdir(tmp_path) / STAMP_FILE).write_text(f"{A} settled")
    lease = Lease.claim(repo)
    try:
        got = CacheAccess(tmp_path, HeartbeatWatcher()).check("o", "c", B)
        assert not got and _dir_of(tmp_path, "r1") in got.busy and _who(tmp_path, "r1") == "maya"
    finally:
        lease.release()


# -- an owner of the staging or listing area alone keeps the repository -------------------------------------------------------------
@pytest.mark.parametrize("area", ["staging", "listing"])
def test_a_live_owner_of_a_staging_or_listing_directory_alone_keeps_the_repository_and_the_state_unsettled(tmp_path: Path, area: str) -> None:
    repo = _fill(tmp_path, "r1", "maya")
    (_cdir(tmp_path) / STAMP_FILE).write_text(f"{A} settled")
    work = repo / area / "w1"
    work.mkdir(parents=True)
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    try:
        write_owner(reader_owner_file(work, proc.pid), dataclasses.replace(new_owner(), pid=proc.pid, start_ticks=start_ticks_of(proc.pid) or 0))
        got = CacheAccess(tmp_path, HeartbeatWatcher()).check("o", "c", B)
        assert not got and _who(tmp_path, "r1") == "maya" and _state(tmp_path) == f"{B} unsettled"
    finally:
        proc.kill()
        proc.wait()


# -- the state is read again once the check lock is held ---------------------------------------------------------------------------
def test_a_check_that_waited_for_the_lock_finds_the_account_already_settled_and_keeps_its_fills(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Another check of the same account settled the cache between this check's first read and its taking the lock: this one
    must not drop what that account filled since."""
    _fill(tmp_path, "r1", "rita")
    (_cdir(tmp_path) / STAMP_FILE).write_text(f"{A} settled")
    from app.connectors.core.base.content_cache import access

    real = access._check_lock

    import contextlib

    @contextlib.contextmanager
    def exclusive(directory):  # noqa: ANN202
        (directory / STAMP_FILE).write_text(f"{B} settled")  # the other check ends just before this one has the lock
        with real(directory) as running:
            yield running

    monkeypatch.setattr(access, "_check_lock", exclusive)
    assert CacheAccess(tmp_path, HeartbeatWatcher()).check("o", "c", B)
    assert _who(tmp_path, "r1") == "rita", "the second check dropped the same account's fills"
