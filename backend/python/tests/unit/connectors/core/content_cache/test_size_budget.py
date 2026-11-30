"""Chunk sizing from measured resources (S8a part 2; TG-14 model use, TG-31/TG-44 planning rules)."""

import os
from collections.abc import Iterator
from types import SimpleNamespace

from app.connectors.core.base.content_cache import size_budget as sb
from app.connectors.core.base.content_cache.size_budget import (
    BootstrapRss,
    ChunkCursor,
    ChunkPlan,
    Need,
    VolumeWatch,
    chunk_floor,
    halve,
    measure_budget,
    plan_chunks,
)
from app.connectors.core.base.content_cache.types import Budget, HeldBlob

MIB = 1024 * 1024
GIB = 1024 * MIB
ROOMY = Budget(disk_bytes=10 * GIB, mem_anon_bytes=8 * GIB, mem_cache_bytes=GIB, inodes=10**6)


def blob(n: int, size: int | None) -> HeldBlob:
    return HeldBlob(path=f"f{n}".encode(), sha=f"{n:040x}", size_est=size, chunk=None)


def test_known_sizes_pack_up_to_the_disk_budget_and_every_blob_lands_in_exactly_one_chunk() -> None:
    held = [blob(i, 10 * MIB) for i in range(100)]
    budget = Budget(250 * MIB, 8 * GIB, 0, 10**6)
    plans = list(plan_chunks(held, budget, blob_cap=20 * MIB))
    assert len(plans) > 1
    assert all(p.est_bytes <= 250 * MIB and not p.below_floor for p in plans)
    assert [s for p in plans for s in p.shas] == [b.sha for b in held]
    assert [p.index for p in plans] == list(range(len(plans)))


def test_one_unknown_blob_is_costed_at_the_floor_and_the_rest_at_p99() -> None:
    held = [blob(i, None) for i in range(5)]
    plan = next(plan_chunks(held, ROOMY, blob_cap=100 * MIB, p99=2 * MIB))
    assert plan.est_bytes == 100 * MIB + 4 * 2 * MIB
    assert plan.unknown == 5


def test_budget_below_the_floor_sends_unknown_sized_members_to_rest_not_to_an_error() -> None:
    held = [blob(i, None) for i in range(3)]
    plans = list(plan_chunks(held, Budget(50 * MIB, 8 * GIB, 0, 10**6), blob_cap=sb.PLATFORM_MAX_BLOB))
    assert [p.below_floor for p in plans] == [True]
    assert plans[0].fsize_bytes == 0 and len(plans[0].shas) == 3


def test_a_known_blob_larger_than_the_budget_is_its_own_rest_chunk_between_git_chunks() -> None:
    held = [blob(1, MIB), blob(2, 500 * MIB), blob(3, MIB)]
    plans = list(plan_chunks(held, Budget(100 * MIB, 8 * GIB, 0, 10**6), blob_cap=20 * MIB))
    assert [(p.below_floor, p.shas) for p in plans] == [
        (False, (held[0].sha,)),
        (True, (held[1].sha,)),
        (False, (held[2].sha,)),
    ]


def test_inodes_below_one_chunks_need_send_everything_to_rest() -> None:
    plans = list(plan_chunks([blob(1, 10)], Budget(10 * GIB, 8 * GIB, 0, 3), blob_cap=MIB))
    assert plans and all(p.below_floor for p in plans)


def test_memory_model_limits_the_object_count_and_the_floor_stands_in_for_the_largest_unknown() -> None:
    model = BootstrapRss()
    mem = model.expected(10, 5 * MIB)
    held = [blob(i, 5 * MIB) for i in range(50)]
    plan = next(plan_chunks(held, Budget(100 * GIB, mem, 0, 10**6), blob_cap=5 * MIB))
    assert len(plan.shas) == 10
    # An unknown member must be priced at the floor: 100 MiB of floor does not fit a 64 MiB anonymous budget.
    tight = Budget(100 * GIB, 64 * MIB, 0, 10**6)
    assert next(plan_chunks([blob(1, None)], tight, blob_cap=sb.PLATFORM_MAX_BLOB)).below_floor


def test_the_want_list_is_bounded_and_duplicate_shas_are_wanted_once() -> None:
    same = [HeldBlob(f"p{i}".encode(), "a" * 40, 5, None) for i in range(10)]
    plan = next(plan_chunks(same, ROOMY, blob_cap=MIB))
    assert plan.shas == ("a" * 40,)
    many = [blob(i, 1) for i in range(30)]
    cursor = ChunkCursor(many, blob_cap=MIB, max_wants=10)
    assert [len(cursor.next(ROOMY).shas) for _ in range(3)] == [10, 10, 10]  # type: ignore[union-attr]
    assert cursor.next(ROOMY) is None


def test_the_cursor_is_lazy_so_a_huge_listing_is_never_materialised() -> None:
    pulled = []

    def stream() -> Iterator[HeldBlob]:
        for i in range(10**9):
            pulled.append(i)
            yield blob(i, 1)

    cursor = ChunkCursor(stream(), blob_cap=MIB, max_wants=100)
    cursor.next(ROOMY)
    assert len(pulled) <= 102


def test_the_budget_is_read_again_for_each_chunk() -> None:
    cursor = ChunkCursor([blob(i, 10 * MIB) for i in range(20)], blob_cap=MIB)
    first = cursor.next(Budget(100 * MIB, 8 * GIB, 0, 10**6))
    second = cursor.next(Budget(30 * MIB, 8 * GIB, 0, 10**6))
    assert first and second and len(first.shas) > len(second.shas)


def test_halving_keeps_members_sizes_and_the_budget_and_stops_at_one() -> None:
    plan = ChunkPlan(0, ("a" * 40, "b" * 40, "c" * 40), 30, 999, False, 1, (("a" * 40, 10), ("b" * 40, 20)))
    left, right = halve(plan)  # type: ignore[misc]
    assert (left.shas, right.shas) == (("a" * 40,), ("b" * 40, "c" * 40))
    assert left.fsize_bytes == right.fsize_bytes == 999 and right.unknown == 1 and left.est_bytes == 10
    assert halve(left) is None


def test_floor_is_the_largest_measured_blob_only_when_all_are_measured() -> None:
    assert chunk_floor(20 * MIB, all_measured=True) == 20 * MIB
    assert chunk_floor(20 * MIB, all_measured=False) == sb.PLATFORM_MAX_BLOB
    assert chunk_floor(None, all_measured=True) == sb.PLATFORM_MAX_BLOB


def _vfs(blocks: int, avail: int, files: int, favail: int) -> SimpleNamespace:
    return SimpleNamespace(f_frsize=4096, f_blocks=blocks, f_bavail=avail, f_files=files, f_favail=favail)


def test_measured_budget_is_free_space_less_the_job_need_split_between_concurrent_fetches(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(os, "statvfs", lambda _p: _vfs(1000, 600, 1000, 500))
    need = Need(disk_bytes=100 * 4096, inodes=100)
    one = measure_budget(tmp_path, concurrent_fetches=1, need=need)
    two = measure_budget(tmp_path, concurrent_fetches=2, need=need)
    assert one.disk_bytes == (600 - 100) * 4096 and one.inodes == 400
    assert two.disk_bytes == one.disk_bytes // 2 and two.inodes == 200


def test_there_is_no_fixed_percentage_reserve_on_a_nearly_full_volume(tmp_path, monkeypatch) -> None:
    """A laptop disk at 95 % used: a fixed 10 % reserve left it no budget at all (git mode silently became REST
    everywhere). The budget is what is free less what the job needs and what other writers of the volume are seen to take."""
    monkeypatch.setattr(os, "statvfs", lambda _p: _vfs(1_000_000, 50_000, 1_000_000, 40_000))
    monkeypatch.setenv("PIPESHUB_CONNECTOR_CACHE_RESERVE_PERCENT", "10")  # a removed knob: ignored
    budget = measure_budget(tmp_path, concurrent_fetches=1)
    assert budget.disk_bytes == 50_000 * 4096 and budget.inodes == 40_000
    assert not hasattr(sb, "DEFAULT_RESERVE_PERCENT") and not hasattr(sb, "reserve_percent")
    assert measure_budget(tmp_path, concurrent_fetches=1, need=Need(disk_bytes=20_000 * 4096)).disk_bytes == 30_000 * 4096


def test_the_reserve_is_what_other_writers_are_observed_to_take(tmp_path, monkeypatch) -> None:
    watch = VolumeWatch()
    free = {"avail": 900}
    monkeypatch.setattr(os, "statvfs", lambda _p: _vfs(1000, free["avail"], 1000, 900))
    first = measure_budget(tmp_path, concurrent_fetches=1, watch=watch)
    assert first.disk_bytes == 900 * 4096  # nothing observed yet: no reserve
    free["avail"] = 700  # another writer took 200 blocks, this job wrote nothing
    second = measure_budget(tmp_path, concurrent_fetches=1, watch=watch)
    assert second.disk_bytes == (700 - 200) * 4096
    free["avail"] = 600  # this job's own tree grew by 100 blocks: that is not another writer's drain
    third = measure_budget(tmp_path, concurrent_fetches=1, watch=watch, used_bytes=100 * 4096)
    assert watch.disk == 200 * 4096 and third.disk_bytes == (600 - 200) * 4096
    free["avail"] = 650  # space came back: the budget grows with it, the observed drain stays the largest seen
    assert measure_budget(tmp_path, concurrent_fetches=1, watch=watch, used_bytes=100 * 4096).disk_bytes == (650 - 200) * 4096


def test_the_operator_cap_and_a_full_disk_are_respected(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(os, "statvfs", lambda _p: _vfs(1000, 600, 1000, 500))
    assert measure_budget(tmp_path, concurrent_fetches=1, cap_bytes=MIB, used_bytes=MIB - 5).disk_bytes == 5
    monkeypatch.setattr(os, "statvfs", lambda _p: _vfs(1000, 0, 1000, 0))
    assert measure_budget(tmp_path, concurrent_fetches=1).disk_bytes == 0


def test_the_budget_and_the_ledger_agree_on_free_memory_beside_a_running_fetch(tmp_path, monkeypatch) -> None:
    """R3-6: the cursor sizes a chunk to what is free after the other fetches' commitments (``mem_anon_bytes``) and the
    ledger is asked about the same memory before them (``mem_anon_bytes + mem_committed``), taking the live commitments off
    itself: a chunk sized beside a committed fetch is admitted, one that no longer fits is refused, nothing is subtracted
    twice."""
    from app.connectors.core.base.content_cache import rss_ledger
    from app.connectors.core.base.content_cache.rss_ledger import RssLedger

    monkeypatch.setattr(rss_ledger, "group_rss_anon", lambda _pid: 0)  # nothing of the commitment is resident yet
    # the memory reading is the host's, and moves between two calls on a busy host: the test fixes it (R9-2)
    monkeypatch.setattr(sb, "memory_limit", lambda: 8 * GIB)
    monkeypatch.setattr(sb, "_anonymous_in_use", lambda _limit: GIB)
    ledger = RssLedger(tmp_path / "ledger")
    held = ledger.admit(256 * MIB, available=10**15)
    assert held is not None
    free = measure_budget(tmp_path, concurrent_fetches=1)
    beside = measure_budget(tmp_path, concurrent_fetches=1, ledger=ledger)
    assert beside.mem_committed == 256 * MIB and beside.mem_anon_bytes == max(0, free.mem_anon_bytes - 256 * MIB)
    gross = beside.mem_anon_bytes + beside.mem_committed
    want = beside.mem_anon_bytes // 2
    assert want > 0
    ticket = ledger.admit(want, available=gross)
    assert ticket is not None, "a chunk sized to what is free beside the running fetch was refused"
    assert ledger.admit(beside.mem_anon_bytes, available=gross) is None, "the live commitments are still the ledger's to subtract"


def test_a_chunk_is_priced_the_same_by_the_cursor_and_by_the_admission() -> None:
    """R2-1: one definition of a chunk's largest object (``ChunkPlan.largest``: the floor when a member's size is
    unknown); the fetch used to price the whole chunk's byte estimate as one object and refuse what the cursor sized."""
    model = BootstrapRss()
    budget = Budget(8 * GIB, 400 * MIB, 0, 10**6)
    held = [HeldBlob(f"f{i}".encode(), f"{i:040x}", None, None) for i in range(3000)]
    plan = ChunkCursor(held, blob_cap=100 * MIB, model=model).next(budget)
    assert plan is not None and not plan.below_floor and len(plan.shas) > 1
    assert plan.largest == 100 * MIB
    assert model.expected(len(plan.shas), plan.largest) <= budget.mem_anon_bytes
    sized = ChunkPlan(0, ("a" * 40, "b" * 40), 0, known=(("a" * 40, 5), ("b" * 40, 9)))
    assert sized.largest == 9


def test_effective_cpus_is_at_least_one() -> None:
    assert sb.effective_cpus() >= 1


def test_a_chunk_the_budget_sized_is_admitted_when_two_fetches_share_the_memory(tmp_path, monkeypatch) -> None:
    """R4-6: with ``concurrent_fetches=2`` each gets half of what is free after the commitments; the ledger takes off all the
    commitments once, so admission must be asked about the gross figure whole (``mem_committed`` is the total, not a share)."""
    from app.connectors.core.base.content_cache import rss_ledger
    from app.connectors.core.base.content_cache.rss_ledger import RssLedger

    monkeypatch.setattr(rss_ledger, "group_rss_anon", lambda _pid: 0)
    limit = 8 * GIB
    monkeypatch.setattr(sb, "memory_limit", lambda: limit)
    monkeypatch.setattr(sb, "_anonymous_in_use", lambda _limit: GIB)
    ledger = RssLedger(tmp_path / "ledger")
    assert ledger.admit(2 * GIB, available=limit) is not None
    budget = measure_budget(tmp_path, concurrent_fetches=2, ledger=ledger)
    assert ledger.admit(budget.mem_anon_bytes, available=budget.mem_anon_bytes + budget.mem_committed) is not None


def test_a_running_fetch_at_its_peak_is_counted_once_and_only_its_own_group_counts(tmp_path) -> None:
    """R4-6 / R5-7: what a fetch committed and its own git group already holds is in the cgroup's anonymous memory, so the ledger
    counts only the part not yet resident. Another child of the same process (a cat-file server, anything) is not the fetch's
    and takes nothing off the commitment."""
    import subprocess
    import sys

    from app.connectors.core.base.content_cache.rss_ledger import RssLedger

    code = "import time\nb = bytearray(200 * 1024 * 1024)\nfor i in range(0, len(b), 4096): b[i] = 1\nprint('up', flush=True)\ntime.sleep(60)"
    mine = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE)
    other = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE)
    try:
        assert mine.stdout.readline().strip() == b"up" and other.stdout.readline().strip() == b"up"
        ledger = RssLedger(tmp_path / "ledger")
        ticket = ledger.admit(300 * MIB, available=10**15)  # this process committed 300 MiB
        assert ticket is not None
        assert ledger.committed() == 300 * MIB, "a child that is not the fetch's was counted as the fetch's"
        ledger.attach(ticket, mine.pid)  # the fetch's own git group holds 200 MiB
        assert 50 * MIB <= ledger.committed() <= 300 * MIB - 180 * MIB, ledger.committed() / MIB
    finally:
        for child in (mine, other):
            child.kill()
            child.wait()
