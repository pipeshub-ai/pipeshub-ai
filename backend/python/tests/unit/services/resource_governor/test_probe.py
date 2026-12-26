"""Tests for the cross-platform probe chain (plan section 5).

cgroup/proc paths are module-level ``Path`` constants read fresh on every
call, so pointing them at ``tmp_path`` fixtures via monkeypatch exercises the
real parsing logic without touching the actual host's cgroup.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import pytest

from app.services.resource_governor import probe as probe_mod
from app.services.resource_governor.policy import MEM_HARD, MEM_SOFT
from app.services.resource_governor.probe import (
    BaselineMemoryTracker,
    SystemResourceProbe,
)
from tests.support.log_capture import assert_not_logged, logged_line

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


@pytest.fixture(autouse=True)
def _fresh_cpu_cache() -> Iterator[None]:
    probe_mod._resolve_effective_cpus.cache_clear()
    yield
    probe_mod._resolve_effective_cpus.cache_clear()


@pytest.fixture(autouse=True)
def _isolate_probe_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Every test gets an empty fake cgroup root by default; individual
    tests populate the files they need.

    This module specifically exercises the Linux cgroup/proc probe paths,
    so ``sys.platform`` is pinned to "linux" for the duration of each test
    regardless of the host running the suite (macOS/Windows dev machines
    included) — otherwise these paths are silently skipped in favour of the
    macOS/Windows branches.
    """
    monkeypatch.setattr(probe_mod.sys, "platform", "linux")
    monkeypatch.setattr(probe_mod, "_CGROUP_ROOT", tmp_path)
    monkeypatch.setattr(probe_mod, "_PROC_SELF_CGROUP", tmp_path / "no_such_cgroup_file")
    monkeypatch.setattr(probe_mod, "_PROC_MEMINFO", tmp_path / "no_such_meminfo_file")
    monkeypatch.setattr(probe_mod, "_PROC_STAT", tmp_path / "no_such_stat_file")
    # A stray override on the host/CI running this suite must never leak
    # into tests that assume auto-calibration (the default) is in effect.
    monkeypatch.delenv(probe_mod._BASELINE_MEMORY_ENV_VAR, raising=False)
    return tmp_path


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


class TestCgroupV2Memory:
    def test_reads_limit_and_working_set(self, tmp_path: Path) -> None:
        _write(tmp_path / "memory.max", "8589934592")  # 8 GiB
        _write(tmp_path / "memory.current", "1073741824")  # 1 GiB
        # `file` is all page cache; `inactive_file` is the reclaimed-first half
        # of it. The whole of it is discounted, because the kernel frees it on
        # demand and braking concurrency on it pins every pool at its floor
        # while memory is genuinely available.
        _write(
            tmp_path / "memory.stat",
            "file 314572800\ninactive_file 104857600\nother_field 1\n",
        )

        limit, working_set, source = probe_mod._resolve_memory()

        assert source == "cgroup_v2"
        assert limit == 8589934592
        assert working_set == 1073741824 - 314572800

    def test_hot_page_cache_does_not_read_as_pressure(self, tmp_path: Path) -> None:
        """The regression this guards: a container whose cache is hot — blobs
        read in, vectors written out — reported 9.4 GiB used of 10 when only
        7.8 GiB was unreclaimable, tripping the hard brake and pinning every
        pool at its floor with 2 GiB genuinely free."""
        gib = 1024 ** 3
        _write(tmp_path / "memory.max", str(10 * gib))
        _write(tmp_path / "memory.current", str(int(9.43 * gib)))
        _write(
            tmp_path / "memory.stat",
            f"file {int(1.38 * gib)}\ninactive_file {int(0.05 * gib)}\n",
        )

        limit, working_set, _ = probe_mod._resolve_memory()

        old_convention = int(9.43 * gib) - int(0.05 * gib)  # current - inactive_file
        assert working_set == int(9.43 * gib) - int(1.38 * gib)
        assert working_set < old_convention, "hot cache still counted as pressure"
        # The overstatement this removes is the whole active_file, ~13% of the
        # cap here — the difference between a pool at its ceiling and one
        # pinned at its floor.
        assert (old_convention - working_set) / limit > 0.12

    def test_swapped_out_memory_counts_toward_working_set(self, tmp_path: Path) -> None:
        """``memory.current`` excludes pages already swapped out, so a container
        that is thrashing swap would read as having plenty of headroom. The
        swapped bytes are still live memory and must count."""
        gib = 1024 ** 3
        _write(tmp_path / "memory.max", str(4 * gib))
        _write(tmp_path / "memory.current", str(2 * gib))
        _write(tmp_path / "memory.swap.current", str(1 * gib))
        _write(tmp_path / "memory.stat", f"file {int(0.5 * gib)}\n")

        _, working_set, source = probe_mod._resolve_memory()

        assert source == "cgroup_v2"
        assert working_set == 2 * gib - int(0.5 * gib) + 1 * gib

    def test_missing_swap_file_adds_nothing(self, tmp_path: Path) -> None:
        gib = 1024 ** 3
        _write(tmp_path / "memory.max", str(4 * gib))
        _write(tmp_path / "memory.current", str(2 * gib))
        _write(tmp_path / "memory.stat", f"file {int(0.5 * gib)}\n")

        _, working_set, _ = probe_mod._resolve_memory()

        assert working_set == 2 * gib - int(0.5 * gib)

    def test_max_sentinel_falls_through(self, tmp_path: Path) -> None:
        _write(tmp_path / "memory.max", "max")
        _write(tmp_path / "memory.current", "1073741824")

        limit, working_set, source = probe_mod._resolve_memory()

        # No cgroup limit anywhere -> falls all the way through to whatever
        # host-level source is available in this environment (not cgroup_v2).
        assert source != "cgroup_v2"


class TestCgroupV1Memory:
    def test_reads_limit_and_working_set(self, tmp_path: Path) -> None:
        _write(tmp_path / "memory" / "memory.limit_in_bytes", "4294967296")  # 4 GiB
        _write(tmp_path / "memory" / "memory.usage_in_bytes", "2147483648")  # 2 GiB
        # total_cache is v1's spelling of all page cache; see the v2 test.
        _write(
            tmp_path / "memory" / "memory.stat",
            "total_cache 157286400\ntotal_inactive_file 52428800\n",
        )

        limit, working_set, source = probe_mod._resolve_memory()

        assert source == "cgroup_v1"
        assert limit == 4294967296
        assert working_set == 2147483648 - 157286400

    def test_no_limit_sentinel_treated_as_unlimited(self, tmp_path: Path) -> None:
        _write(tmp_path / "memory" / "memory.limit_in_bytes", str(9223372036854771712))
        _write(tmp_path / "memory" / "memory.usage_in_bytes", "2147483648")

        limit, working_set, source = probe_mod._resolve_memory()

        assert source != "cgroup_v1"


class TestProcMeminfoFallback:
    def test_used_when_no_cgroup_present(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        meminfo = tmp_path / "meminfo"
        meminfo.write_text("MemTotal:       16384000 kB\nMemAvailable:    8192000 kB\n")
        monkeypatch.setattr(probe_mod, "_PROC_MEMINFO", meminfo)

        limit, working_set, source = probe_mod._resolve_memory()

        assert source == "proc_meminfo"
        assert limit == 16384000 * 1024
        assert working_set == (16384000 - 8192000) * 1024


class TestAllReadsFail:
    def test_returns_none_fields_not_an_exception(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(probe_mod, "psutil", None)
        monkeypatch.setattr(probe_mod, "_sysconf_memory_total", lambda: None)

        limit, working_set, source = probe_mod._resolve_memory()

        # On Linux with nothing else available this legitimately resolves to
        # unknown; the important property is it never raises.
        assert source in {"unknown", "proc_meminfo", "psutil", "sysconf"}
        if source == "unknown":
            assert limit is None
            assert working_set is None


class TestCgroupV2CpuQuota:
    def test_parses_quota_over_period(self, tmp_path: Path) -> None:
        _write(tmp_path / "cpu.max", "400000 100000")
        assert probe_mod._resolve_cpu_quota() == 4.0

    def test_max_quota_falls_through_to_affinity(self, tmp_path: Path) -> None:
        _write(tmp_path / "cpu.max", "max 100000")
        quota = probe_mod._resolve_cpu_quota()
        assert quota > 0


class TestGovernorQuotaFollowsAffinity:
    """G-12: the governor's quota and ``effective_cpu_count()`` agree."""

    @pytest.fixture(autouse=True)
    def _host(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(probe_mod.os, "cpu_count", lambda: 64)
        monkeypatch.setattr(probe_mod, "_affinity_cpu_count", lambda: 2)

    def test_governor_quota_follows_smaller_affinity(self, tmp_path: Path) -> None:
        _write(tmp_path / "cpu.max", "400000 100000")
        assert probe_mod._resolve_cpu_quota() == 2.0
        assert probe_mod.effective_cpu_count() == 2

    def test_v1_quota_follows_smaller_affinity(self, tmp_path: Path) -> None:
        _write(tmp_path / "cpu" / "cpu.cfs_quota_us", "400000")
        _write(tmp_path / "cpu" / "cpu.cfs_period_us", "100000")
        assert probe_mod._resolve_cpu_quota() == 2.0

    def test_smaller_quota_still_wins_over_affinity(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(probe_mod, "_affinity_cpu_count", lambda: 8)
        _write(tmp_path / "cpu.max", "300000 100000")
        assert probe_mod._resolve_cpu_quota() == 3.0

    @pytest.mark.parametrize("cpu_max", ["0 100000", "-100000 100000"])
    def test_non_positive_quota_is_no_limit(self, tmp_path: Path, cpu_max: str) -> None:
        _write(tmp_path / "cpu.max", cpu_max)
        assert probe_mod._resolve_cpu_quota() == 2.0  # falls back to the affinity mask

    def test_fractional_quota_kept_for_utilisation(self, tmp_path: Path) -> None:
        _write(tmp_path / "cpu.max", "150000 100000")
        assert probe_mod._resolve_cpu_quota() == 1.5

    def test_fractional_quota_below_affinity_is_not_floored_early(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(probe_mod, "_affinity_cpu_count", lambda: 1)
        _write(tmp_path / "cpu.max", "150000 100000")
        assert probe_mod._resolve_cpu_quota() == 1.0  # min(1.5, 1): the mask is the bound

    @pytest.mark.parametrize(
        ("cpu_max", "affinity"),
        [("150000 100000", 16), ("400000 100000", 2), ("250000 100000", 4), ("max 100000", 3)],
    )
    def test_ceilings_floor_the_fraction(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cpu_max: str, affinity: int,
    ) -> None:
        from app.services.resource_governor.policy import ceiling_cpus

        monkeypatch.setattr(probe_mod, "_affinity_cpu_count", lambda: affinity)
        _write(tmp_path / "cpu.max", cpu_max)
        assert ceiling_cpus(probe_mod._resolve_cpu_quota()) == probe_mod.effective_cpu_count()

    def test_sub_one_quota_keeps_its_fraction_for_ceilings(self) -> None:
        from app.services.resource_governor.policy import ceiling_cpus

        assert ceiling_cpus(0.5) == 0.5  # the existing sub-1 sizing; heavy is floored at 1 either way

    def test_ceilings_from_a_fractional_snapshot(self) -> None:
        from app.services.resource_governor.models import ResourceSnapshot
        from app.services.resource_governor.policy import resolve_ceilings

        def snap(quota: float) -> ResourceSnapshot:
            return ResourceSnapshot(
                cpu_quota=quota, cpu_utilisation=None, cpu_throttled_ratio=None, cpu_pressure=None,
                mem_limit_bytes=None, mem_working_set_bytes=None, source="t",
            )

        assert resolve_ceilings(snap(1.5), None, None) == resolve_ceilings(snap(1.0), None, None)
        assert resolve_ceilings(snap(3.9), None, None) == resolve_ceilings(snap(3.0), None, None)

    def test_plain_host_is_unchanged(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """No cgroup files: the quota is the affinity count, as before."""
        monkeypatch.setattr(probe_mod, "_affinity_cpu_count", lambda: 6)
        assert probe_mod._resolve_cpu_quota() == 6.0
        monkeypatch.setattr(probe_mod, "_affinity_cpu_count", lambda: None)
        monkeypatch.setattr(probe_mod.os, "cpu_count", lambda: 12)
        assert probe_mod._resolve_cpu_quota() == 12.0
        monkeypatch.setattr(probe_mod.os, "cpu_count", lambda: None)
        assert probe_mod._resolve_cpu_quota() == 1.0


class TestCgroupV1CpuQuota:
    def test_parses_quota_over_period(self, tmp_path: Path) -> None:
        _write(tmp_path / "cpu" / "cpu.cfs_quota_us", "200000")
        _write(tmp_path / "cpu" / "cpu.cfs_period_us", "100000")
        assert probe_mod._resolve_cpu_quota() == 2.0


class TestEffectiveCpuCount:
    @pytest.fixture(autouse=True)
    def _host(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(probe_mod.os, "cpu_count", lambda: 64)
        monkeypatch.setattr(probe_mod, "_affinity_cpu_count", lambda: 16)

    def test_v2_quota(self, tmp_path: Path) -> None:
        _write(tmp_path / "cpu.max", "200000 100000")
        assert probe_mod.effective_cpu_count() == 2
        assert probe_mod.effective_cpu_source() == "cgroup_v2"

    def test_v2_fractional_quota_rounds_down(self, tmp_path: Path) -> None:
        _write(tmp_path / "cpu.max", "150000 100000")
        assert probe_mod.effective_cpu_count() == 1
        _write(tmp_path / "cpu.max", "350000 100000")
        probe_mod._resolve_effective_cpus.cache_clear()
        assert probe_mod.effective_cpu_count() == 3

    def test_sub_one_quota_floors_at_one(self, tmp_path: Path) -> None:
        _write(tmp_path / "cpu.max", "50000 100000")
        assert probe_mod.effective_cpu_count() == 1

    def test_v2_max_falls_through_to_affinity(self, tmp_path: Path) -> None:
        _write(tmp_path / "cpu.max", "max 100000")
        assert probe_mod.effective_cpu_count() == 16
        assert probe_mod.effective_cpu_source() == "affinity"

    def test_v1_quota(self, tmp_path: Path) -> None:
        _write(tmp_path / "cpu" / "cpu.cfs_quota_us", "250000")
        _write(tmp_path / "cpu" / "cpu.cfs_period_us", "100000")
        assert probe_mod.effective_cpu_count() == 2
        assert probe_mod.effective_cpu_source() == "cgroup_v1"

    def test_v1_unlimited_quota_is_ignored(self, tmp_path: Path) -> None:
        _write(tmp_path / "cpu" / "cpu.cfs_quota_us", "-1")
        _write(tmp_path / "cpu" / "cpu.cfs_period_us", "100000")
        assert probe_mod.effective_cpu_count() == 16

    def test_v2_wins_over_v1(self, tmp_path: Path) -> None:
        _write(tmp_path / "cpu.max", "300000 100000")
        _write(tmp_path / "cpu" / "cpu.cfs_quota_us", "100000")
        _write(tmp_path / "cpu" / "cpu.cfs_period_us", "100000")
        assert probe_mod.effective_cpu_count() == 3

    def test_smaller_affinity_beats_quota(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _write(tmp_path / "cpu.max", "800000 100000")
        monkeypatch.setattr(probe_mod, "_affinity_cpu_count", lambda: 3)
        assert probe_mod.effective_cpu_count() == 3
        assert probe_mod.effective_cpu_source() == "affinity"

    def test_larger_affinity_does_not_raise_quota(self, tmp_path: Path) -> None:
        _write(tmp_path / "cpu.max", "200000 100000")
        assert probe_mod.effective_cpu_count() == 2

    def test_no_cgroup_files_uses_affinity(self) -> None:
        assert probe_mod.effective_cpu_count() == 16

    def test_no_affinity_uses_os_cpu_count(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(probe_mod, "_affinity_cpu_count", lambda: None)
        assert probe_mod.effective_cpu_count() == 64
        assert probe_mod.effective_cpu_source() == "os_cpu_count"

    def test_nothing_known_is_one(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(probe_mod, "_affinity_cpu_count", lambda: None)
        monkeypatch.setattr(probe_mod.os, "cpu_count", lambda: None)
        assert probe_mod.effective_cpu_count() == 1

    def test_malformed_files_are_ignored(self, tmp_path: Path) -> None:
        _write(tmp_path / "cpu.max", "garbage")
        assert probe_mod.effective_cpu_count() == 16

    def test_result_is_cached(self, tmp_path: Path) -> None:
        _write(tmp_path / "cpu.max", "200000 100000")
        assert probe_mod.effective_cpu_count() == 2
        _write(tmp_path / "cpu.max", "400000 100000")
        assert probe_mod.effective_cpu_count() == 2

    def test_bare_host_matches_governor_quota(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """With no cgroup limit, the helper and the governor's cpu_quota agree."""
        assert float(probe_mod.effective_cpu_count()) == probe_mod._resolve_cpu_quota()


class TestCpuUsageUsec:
    def test_cgroup_v2_usage_usec(self, tmp_path: Path) -> None:
        _write(tmp_path / "cpu.stat", "usage_usec 5000000\nuser_usec 4000000\nsystem_usec 1000000\n")
        usage, source = probe_mod._resolve_cpu_usage_usec()
        assert usage == 5000000
        assert source == "cgroup_v2"

    def test_cgroup_v1_usage_from_nanoseconds(self, tmp_path: Path) -> None:
        _write(tmp_path / "cpuacct" / "cpuacct.usage", "5000000000")  # 5s in ns
        usage, source = probe_mod._resolve_cpu_usage_usec()
        assert usage == 5_000_000
        assert source == "cgroup_v1"

    def test_falls_back_to_os_times_when_nothing_else_present(self) -> None:
        usage, source = probe_mod._resolve_cpu_usage_usec()
        assert usage is not None
        assert source in {"os_times", "proc_stat", "psutil"}

    def test_container_scoped_quota_does_not_pair_with_host_wide_proc_stat(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """When usage falls back to host-wide /proc/stat (cgroup v1 cpuacct
        missing), utilisation is divided by the host CPU count, never by this
        container's quota — pairing the two would report an idle container as
        pegged on a large host."""
        _write(tmp_path / "cpu" / "cpu.cfs_quota_us", "200000")
        _write(tmp_path / "cpu" / "cpu.cfs_period_us", "100000")
        proc_stat = tmp_path / "proc_stat"
        _write(proc_stat, "cpu  100 0 0 0 0 0 0 0 0 0\n")
        monkeypatch.setattr(probe_mod, "_PROC_STAT", proc_stat)
        monkeypatch.setattr(probe_mod, "_clock_ticks_per_second", lambda: 100.0)
        monkeypatch.setattr(probe_mod, "_host_cpu_count", lambda: 8)

        assert probe_mod._resolve_cpu_quota() == 2.0
        usage, source = probe_mod._resolve_cpu_usage_usec()
        assert source == "proc_stat"
        assert usage == 1_000_000

        times = iter([0.0, 1.0])
        sut = SystemResourceProbe(clock=lambda: next(times))
        first = sut.snapshot()
        assert first.cpu_utilisation is None
        assert first.cpu_quota == 2.0

        # +100 jiffies in 1s at USER_HZ=100 is 1s of CPU time.
        # Host-wide: 1.0 / (1s * 8 cpus) = 0.125
        # If wrongly divided by the container quota of 2: 0.5
        _write(proc_stat, "cpu  200 0 0 0 0 0 0 0 0 0\n")
        second = sut.snapshot()
        assert second.cpu_utilisation == pytest.approx(0.125, rel=1e-6)


class TestNestedCgroupfs:
    def test_resolves_via_proc_self_cgroup_v2(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        cgroup_self = tmp_path / "self_cgroup"
        cgroup_self.write_text("0::/docker/abc123\n")
        monkeypatch.setattr(probe_mod, "_PROC_SELF_CGROUP", cgroup_self)
        _write(tmp_path / "docker" / "abc123" / "memory.max", "1073741824")
        _write(tmp_path / "docker" / "abc123" / "memory.current", "536870912")

        limit, working_set, source = probe_mod._resolve_memory()

        assert source == "cgroup_v2"
        assert limit == 1073741824

    def test_resolves_via_proc_self_cgroup_v1(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        cgroup_self = tmp_path / "self_cgroup"
        cgroup_self.write_text("5:memory:/docker/abc123\n")
        monkeypatch.setattr(probe_mod, "_PROC_SELF_CGROUP", cgroup_self)
        _write(tmp_path / "memory" / "docker" / "abc123" / "memory.limit_in_bytes", "1073741824")
        _write(tmp_path / "memory" / "docker" / "abc123" / "memory.usage_in_bytes", "536870912")

        limit, working_set, source = probe_mod._resolve_memory()

        assert source == "cgroup_v1"
        assert limit == 1073741824


class TestSystemResourceProbeUtilisation:
    def test_utilisation_is_none_on_first_sample(self, tmp_path: Path) -> None:
        _write(tmp_path / "cpu.max", "400000 100000")
        _write(tmp_path / "cpu.stat", "usage_usec 1000000\n")
        clock = iter([0.0])
        sut = SystemResourceProbe(clock=lambda: next(clock))
        snap = sut.snapshot()
        assert snap.cpu_utilisation is None

    def test_utilisation_from_counter_delta_over_two_samples(self, tmp_path: Path) -> None:
        cpu_max = tmp_path / "cpu.max"
        cpu_stat = tmp_path / "cpu.stat"
        _write(cpu_max, "400000 100000")  # quota = 4 cores
        _write(cpu_stat, "usage_usec 1000000\n")

        times = iter([0.0, 5.0])
        sut = SystemResourceProbe(clock=lambda: next(times))

        first = sut.snapshot()
        assert first.cpu_utilisation is None

        # 5s elapsed, +10,000,000 usec of usage on a 4-core quota:
        # utilisation = 10s-of-cpu-time / (5s * 4 cores) = 0.5
        _write(cpu_stat, "usage_usec 11000000\n")
        second = sut.snapshot()
        assert second.cpu_utilisation == pytest.approx(0.5, rel=1e-6)

    def test_snapshot_never_raises_even_if_probe_internals_explode(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def _boom() -> float:
            raise RuntimeError("clock is broken")

        sut = SystemResourceProbe(clock=_boom)
        snap = sut.snapshot()
        assert snap.source == "error"
        assert snap.mem_limit_bytes is None
        assert snap.cpu_utilisation is None


class TestBaselineMemoryTracker:
    """Plan: "Fix 1 — Baseline Memory Reservation". A sibling service's idle
    memory (e.g. Docling's model weights) sitting in the same cgroup must
    not permanently inflate mem_pressure past MEM_SOFT."""

    def test_explicit_override_applies_from_the_first_sample(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("GOVERNOR_BASELINE_MEMORY_MB", "100")
        tracker = BaselineMemoryTracker()

        adjusted, baseline = tracker.adjust(500 * 1024 * 1024)

        assert baseline == 100 * 1024 * 1024
        assert adjusted == 400 * 1024 * 1024

    def test_explicit_override_of_zero_is_a_valid_no_baseline_choice(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("GOVERNOR_BASELINE_MEMORY_MB", "0")
        tracker = BaselineMemoryTracker()

        adjusted, baseline = tracker.adjust(500 * 1024 * 1024)

        assert baseline == 0
        assert adjusted == 500 * 1024 * 1024

    def test_malformed_override_falls_back_to_auto_calibration(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("GOVERNOR_BASELINE_MEMORY_MB", "not-a-number")
        tracker = BaselineMemoryTracker(calibration_samples=2)

        # First sample of a 2-sample warm-up: auto mode still returns no
        # adjustment on the sample that only seeds the low-water mark.
        adjusted, baseline = tracker.adjust(500 * 1024 * 1024)

        assert baseline is None
        assert adjusted == 500 * 1024 * 1024

    def test_auto_mode_does_not_adjust_during_the_warmup_window(self) -> None:
        # calibration_samples=3: only the first 2 readings are pure warm-up
        # (no adjustment yet) — the 3rd is where calibration completes.
        tracker = BaselineMemoryTracker(calibration_samples=3)

        for reading in (300, 250):
            adjusted, baseline = tracker.adjust(reading)
            assert baseline is None
            assert adjusted == reading

    def test_auto_mode_applies_low_water_mark_once_warmup_completes(self) -> None:
        tracker = BaselineMemoryTracker(calibration_samples=3)
        for reading in (300, 250, 400):
            tracker.adjust(reading)

        adjusted, baseline = tracker.adjust(600)

        assert baseline == 250
        assert adjusted == 350

    def test_low_water_mark_keeps_ratcheting_down_after_warmup(self) -> None:
        tracker = BaselineMemoryTracker(calibration_samples=2)
        tracker.adjust(300)
        tracker.adjust(300)  # warmup complete, baseline=300

        _, baseline_before = tracker.adjust(500)
        assert baseline_before == 300

        # A later, lower idle reading (e.g. Docling's model unloaded/GC'd)
        # should lower the baseline instead of getting stuck at the
        # calibration-window value forever.
        tracker.adjust(200)
        _, baseline_after = tracker.adjust(500)
        assert baseline_after == 200

    def test_low_water_mark_never_increases_from_a_higher_later_reading(self) -> None:
        tracker = BaselineMemoryTracker(calibration_samples=2)
        tracker.adjust(200)
        tracker.adjust(200)  # warmup complete, baseline=200

        tracker.adjust(900)  # a real workload spike, not a new baseline
        _, baseline_after_spike = tracker.adjust(500)

        assert baseline_after_spike == 200

    def test_adjust_floors_at_zero_when_baseline_exceeds_current_reading(self) -> None:
        tracker = BaselineMemoryTracker(calibration_samples=1)
        tracker.adjust(500)  # warmup, baseline=500

        adjusted, baseline = tracker.adjust(300)  # reading dropped below baseline

        assert baseline == 300  # low-water mark also ratcheted down to 300
        assert adjusted == 0

    def test_adjust_returns_none_for_unknown_working_set(self) -> None:
        tracker = BaselineMemoryTracker()

        adjusted, baseline = tracker.adjust(None)

        assert adjusted is None
        assert baseline is None

    def test_negative_override_is_treated_as_malformed(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("GOVERNOR_BASELINE_MEMORY_MB", "-5")
        tracker = BaselineMemoryTracker(calibration_samples=2)

        adjusted, baseline = tracker.adjust(500)

        # Falls back to auto mode (still calibrating) rather than a
        # nonsensical negative baseline.
        assert baseline is None
        assert adjusted == 500


class TestSystemResourceProbeBaselineIntegration:
    def test_snapshot_exposes_raw_and_adjusted_working_set(self, tmp_path: Path) -> None:
        _write(tmp_path / "memory.max", "8589934592")  # 8 GiB
        _write(tmp_path / "memory.current", "6000000000")

        tracker = BaselineMemoryTracker()
        tracker.adjust(6000000000)
        tracker.adjust(6000000000)
        # Third call below happens inside snapshot() itself.

        sut = SystemResourceProbe(baseline_tracker=tracker)
        snap = sut.snapshot()

        assert snap.mem_working_set_raw_bytes == 6000000000
        # The low-water mark is the entire 6 GB working set, but the probe
        # caps the baseline at half the 8 GiB limit so the pressure ratio
        # keeps a usable denominator instead of attributing every byte in
        # the cgroup to co-located services.
        assert snap.mem_baseline_bytes == 4 * 1024 ** 3
        assert snap.mem_working_set_bytes == 6000000000 - 4 * 1024 ** 3

    def test_snapshot_uses_raw_working_set_while_baseline_still_calibrating(
        self, tmp_path: Path,
    ) -> None:
        _write(tmp_path / "memory.max", "8589934592")
        _write(tmp_path / "memory.current", "6000000000")

        sut = SystemResourceProbe(baseline_tracker=BaselineMemoryTracker(calibration_samples=3))
        snap = sut.snapshot()

        assert snap.mem_baseline_bytes is None
        assert snap.mem_working_set_bytes == snap.mem_working_set_raw_bytes == 6000000000

    def test_snapshot_applies_explicit_baseline_override_end_to_end(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("GOVERNOR_BASELINE_MEMORY_MB", "3000")  # 3000 MiB
        _write(tmp_path / "memory.max", "12884901888")  # 12 GiB
        _write(tmp_path / "memory.current", "9700000000")  # ~9.03 GiB raw -> ~75% raw pressure

        sut = SystemResourceProbe()
        snap = sut.snapshot()

        raw_pressure = snap.mem_working_set_raw_bytes / snap.mem_limit_bytes
        assert raw_pressure > MEM_SOFT
        # Crediting the co-located 3000 MiB pulls the growth reading back
        # under MEM_SOFT, which is the whole point of the baseline (the
        # shrink brake reads mem_pressure_raw and still trips here — see
        # test_policy.TestBrakeUsesRawPressure)...
        assert snap.mem_pressure < MEM_SOFT
        # ...but only just: the container really is ~78% full, so the reading
        # must stay well clear of idle rather than collapsing toward zero.
        assert snap.mem_pressure > 0.65

    def test_pressure_still_reaches_one_on_a_full_cgroup_despite_a_baseline(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The regression that let the all-in-one container OOM.

        Subtracting the baseline from the working set but not the limit caps
        mem_pressure at ``1 - baseline / limit``. With a 5 GiB baseline in a
        12 GiB container that ceiling is 0.58 — below both MEM_SOFT and
        MEM_HARD — so neither brake could fire however full the cgroup got.
        """
        monkeypatch.setenv("GOVERNOR_BASELINE_MEMORY_MB", "5120")  # 5 GiB
        limit = 12 * 1024 ** 3
        _write(tmp_path / "memory.max", str(limit))
        _write(tmp_path / "memory.current", str(limit))  # cgroup completely full

        snap = SystemResourceProbe().snapshot()

        assert snap.mem_pressure == pytest.approx(1.0)
        assert snap.mem_pressure > MEM_HARD

    def test_baseline_is_capped_at_half_the_limit(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("GOVERNOR_BASELINE_MEMORY_MB", str(11 * 1024))  # 11 GiB of a 12 GiB limit
        limit = 12 * 1024 ** 3
        _write(tmp_path / "memory.max", str(limit))
        _write(tmp_path / "memory.current", str(limit))

        snap = SystemResourceProbe().snapshot()

        assert snap.mem_baseline_bytes == limit // 2
        assert snap.mem_usable_bytes == limit // 2
        assert snap.mem_pressure == pytest.approx(1.0)


PSI_V2 = (
    "some avg10=12.50 avg60=3.00 avg300=1.00 total=123\n"
    "full avg10=4.00 avg60=0.50 avg300=0.10 total=45\n"
)


class TestPressureSample:
    def test_cpu_and_memory_psi_with_full_and_oom_kill(self, tmp_path: Path) -> None:
        _write(tmp_path / "cpu.pressure", PSI_V2)
        _write(tmp_path / "memory.pressure", PSI_V2.replace("12.50", "30.00"))
        _write(tmp_path / "memory.events", "low 0\nhigh 0\nmax 4\noom 2\noom_kill 3\noom_group_kill 0\n")
        sample = probe_mod.read_pressure(cpu_utilisation=0.5, mem_ratio=0.95)
        assert (sample.cpu_psi_some_avg10, sample.cpu_psi_some_avg60) == (0.125, 0.03)
        assert (sample.cpu_psi_full_avg10, sample.cpu_psi_full_avg60) == (0.04, 0.005)
        assert (sample.mem_psi_some_avg10, sample.mem_psi_full_avg60) == (0.30, 0.005)
        assert sample.oom_kills_total == 3
        assert sample.cpu_saturated is False
        assert sample.mem_saturated is True

    def test_cpu_saturated_by_psi_or_utilisation(self, tmp_path: Path) -> None:
        _write(tmp_path / "cpu.pressure", "some avg10=0.00 avg60=20.00 avg300=0.00 total=1\n")
        assert probe_mod.read_pressure(cpu_utilisation=0.1, mem_ratio=None).cpu_saturated is True
        _write(tmp_path / "cpu.pressure", "some avg10=0.00 avg60=19.90 avg300=0.00 total=1\n")
        assert probe_mod.read_pressure(cpu_utilisation=0.1, mem_ratio=None).cpu_saturated is False
        assert probe_mod.read_pressure(cpu_utilisation=0.90, mem_ratio=None).cpu_saturated is True

    def test_some_without_full_leaves_full_unknown(self, tmp_path: Path) -> None:
        _write(tmp_path / "memory.pressure", "some avg10=1.00 avg60=2.00 avg300=3.00 total=9\n")
        sample = probe_mod.read_pressure(None, None)
        assert sample.mem_psi_some_avg60 == 0.02
        assert sample.mem_psi_full_avg60 is None

    def test_cgroup_v1_and_missing_files_are_unknown_not_zero(self, tmp_path: Path) -> None:
        _write(tmp_path / "cpu" / "cpu.stat", "nr_periods 1\n")  # a v1 layout: no PSI files at all
        sample = probe_mod.read_pressure(None, None)
        assert sample == probe_mod.PressureSample()
        assert sample.cpu_saturated is None and sample.mem_saturated is None

    def test_v1_oom_control_oom_kill(self, tmp_path: Path) -> None:
        _write(tmp_path / "memory" / "memory.oom_control", "oom_kill_disable 0\nunder_oom 0\noom_kill 7\n")
        assert probe_mod.read_pressure(None, None).oom_kills_total == 7

    @pytest.mark.parametrize("text", ["", "garbage", "some avg10=abc avg60=\nfull\n", "some avg10=-\n"])
    def test_garbage_is_unknown(self, tmp_path: Path, text: str) -> None:
        _write(tmp_path / "cpu.pressure", text)
        _write(tmp_path / "memory.events", "oom_kill notanumber\n")
        sample = probe_mod.read_pressure(None, None)
        assert sample.cpu_psi_some_avg10 is None and sample.cpu_psi_some_avg60 is None
        assert sample.oom_kills_total is None

    @pytest.mark.parametrize(
        "text",
        [
            "some avg10=99999999 avg60=500.00\n",  # a percentage over 100 is not a reading
            "some avg10=1e3 avg60=1.0.0\n",  # a partial number must not parse as 1
            "some avg10=12.5x avg60=3.0abc\n",
            "some avg10=NaN avg60=inf\n",
            "some avg10=100.01 avg60=-1.00\n",
        ],
    )
    def test_psi_outside_zero_to_one_or_malformed_is_unknown(self, tmp_path: Path, text: str) -> None:
        _write(tmp_path / "cpu.pressure", text)
        sample = probe_mod.read_pressure(0.1, 0.1)
        assert sample.cpu_psi_some_avg10 is None and sample.cpu_psi_some_avg60 is None

    def test_psi_at_the_bounds_is_kept(self, tmp_path: Path) -> None:
        _write(tmp_path / "cpu.pressure", "some avg10=0.00 avg60=100.00 avg300=0.00 total=1\n")
        sample = probe_mod.read_pressure(None, None)
        assert (sample.cpu_psi_some_avg10, sample.cpu_psi_some_avg60) == (0.0, 1.0)

    def test_nan_inputs_do_not_make_a_saturation_flag_known(self) -> None:
        sample = probe_mod.read_pressure(float("nan"), float("nan"))
        assert sample.mem_saturated is None
        assert sample.cpu_saturated is None

    def test_not_linux_reads_nothing(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _write(tmp_path / "cpu.pressure", PSI_V2)
        monkeypatch.setattr(probe_mod.sys, "platform", "darwin")
        sample = probe_mod.read_pressure(0.2, 0.2)
        assert sample.cpu_psi_some_avg10 is None and sample.oom_kills_total is None
        assert (sample.cpu_saturated, sample.mem_saturated) == (False, False)


class TestHostMemoryShortfall:
    """The cgroup's limit may be larger than what the host can still give it (container limits that
    add up to more than the machine, no swap). The probe then counts the missing memory as used, so
    the brake trips on the host's headroom before the host stalls."""

    GIB = 1024 ** 3

    def _cgroup(self, tmp_path: Path, limit_gib: int, used_gib: int) -> None:
        _write(tmp_path / "memory.max", str(limit_gib * self.GIB))
        _write(tmp_path / "memory.current", str(used_gib * self.GIB))
        _write(tmp_path / "memory.stat", "file 0\n")

    def _meminfo(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, available_gib: float) -> None:
        meminfo = tmp_path / "meminfo"
        _write(meminfo, f"MemTotal: {32 * 1024 * 1024} kB\nMemAvailable: {int(available_gib * 1024 * 1024)} kB\n")
        monkeypatch.setattr(probe_mod, "_PROC_MEMINFO", meminfo)

    def test_host_short_of_cgroup_headroom_counts_as_used(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # A 27 GiB cgroup half used while the host has 2 GiB left.
        self._cgroup(tmp_path, limit_gib=27, used_gib=14)
        self._meminfo(tmp_path, monkeypatch, available_gib=2)

        snap = SystemResourceProbe(baseline_tracker=BaselineMemoryTracker(calibration_samples=3)).snapshot()

        assert snap.mem_host_short_bytes == 11 * self.GIB
        assert snap.mem_working_set_raw_bytes == 25 * self.GIB
        assert snap.mem_working_set_bytes == 25 * self.GIB
        assert snap.mem_pressure_raw is not None and snap.mem_pressure_raw >= MEM_HARD

    def test_free_memory_is_the_hosts_when_that_is_smaller(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from app.services.resource_governor.policy import _free_memory_gb

        self._cgroup(tmp_path, limit_gib=27, used_gib=14)
        self._meminfo(tmp_path, monkeypatch, available_gib=2)

        snap = SystemResourceProbe(baseline_tracker=BaselineMemoryTracker(calibration_samples=3)).snapshot()

        assert _free_memory_gb(snap) == pytest.approx(2.0)

    def test_host_with_room_changes_nothing(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self._cgroup(tmp_path, limit_gib=10, used_gib=4)
        self._meminfo(tmp_path, monkeypatch, available_gib=20)

        snap = SystemResourceProbe(baseline_tracker=BaselineMemoryTracker(calibration_samples=3)).snapshot()

        assert snap.mem_host_short_bytes == 0
        assert snap.mem_working_set_raw_bytes == 4 * self.GIB
        assert snap.mem_pressure_raw is not None and snap.mem_pressure_raw < MEM_SOFT

    def test_unreadable_meminfo_changes_nothing(self, tmp_path: Path) -> None:
        self._cgroup(tmp_path, limit_gib=27, used_gib=14)

        snap = SystemResourceProbe(baseline_tracker=BaselineMemoryTracker(calibration_samples=3)).snapshot()

        assert snap.mem_host_short_bytes == 0
        assert snap.mem_working_set_raw_bytes == 14 * self.GIB

    def test_meminfo_source_is_not_counted_twice(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # No cgroup limit: the reading is already the host's own.
        self._meminfo(tmp_path, monkeypatch, available_gib=2)

        snap = SystemResourceProbe(baseline_tracker=BaselineMemoryTracker(calibration_samples=3)).snapshot()

        assert "mem=proc_meminfo" in snap.source
        assert snap.mem_host_short_bytes == 0
        assert snap.mem_working_set_raw_bytes == 30 * self.GIB

    def test_baseline_is_calibrated_on_the_cgroup_alone(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self._cgroup(tmp_path, limit_gib=8, used_gib=2)
        self._meminfo(tmp_path, monkeypatch, available_gib=1)
        tracker = BaselineMemoryTracker(calibration_samples=1)

        snap = SystemResourceProbe(baseline_tracker=tracker).snapshot()

        assert snap.mem_baseline_bytes == 2 * self.GIB
        assert snap.mem_host_short_bytes == 5 * self.GIB
        assert snap.mem_working_set_raw_bytes == 7 * self.GIB

    def test_logs_once_when_short_and_once_when_cleared(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        self._cgroup(tmp_path, limit_gib=27, used_gib=14)
        self._meminfo(tmp_path, monkeypatch, available_gib=2)
        sut = SystemResourceProbe(baseline_tracker=BaselineMemoryTracker(calibration_samples=3))

        with caplog.at_level("INFO", logger=probe_mod.logger.name):
            sut.snapshot()
            sut.snapshot()
            self._meminfo(tmp_path, monkeypatch, available_gib=20)
            sut.snapshot()

        events = [r.getMessage() for r in caplog.records if r.getMessage().startswith("resource_governor.host_memory")]
        assert events == ["resource_governor.host_memory_short", "resource_governor.host_memory_short_cleared"]
        assert logged_line(caplog.records, logging.WARNING, "resource_governor.host_memory_short").getMessage() == (
            "resource_governor.host_memory_short"
        )
        assert logged_line(caplog.records, logging.INFO, "resource_governor.host_memory_short_cleared")

    def test_an_unreadable_host_reading_is_not_the_host_recovering(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        self._cgroup(tmp_path, limit_gib=27, used_gib=14)
        self._meminfo(tmp_path, monkeypatch, available_gib=2)
        sut = SystemResourceProbe(baseline_tracker=BaselineMemoryTracker(calibration_samples=3))

        def events() -> list[str]:
            return [r.getMessage() for r in caplog.records if r.getMessage().startswith("resource_governor.host_memory")]

        with caplog.at_level("INFO", logger=probe_mod.logger.name):
            sut.snapshot()
            monkeypatch.setattr(probe_mod, "_PROC_MEMINFO", tmp_path / "gone")
            blind = sut.snapshot()
            assert blind.mem_host_short_bytes == 0  # nothing is added on a guess
            assert_not_logged(caplog.records, "resource_governor.host_memory_short_cleared")  # and no recovery on one either
            self._meminfo(tmp_path, monkeypatch, available_gib=20)
            sut.snapshot()

        assert events() == ["resource_governor.host_memory_short", "resource_governor.host_memory_short_cleared"]

    def test_a_lost_cgroup_reading_is_not_the_host_recovering(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        # The other side of the comparison: the cgroup's working set goes unreadable (the probe may fall back to another
        # source). Nothing can be compared, so nothing is said about the host.
        self._cgroup(tmp_path, limit_gib=27, used_gib=14)
        self._meminfo(tmp_path, monkeypatch, available_gib=2)
        sut = SystemResourceProbe(baseline_tracker=BaselineMemoryTracker(calibration_samples=3))

        def events() -> list[str]:
            return [r.getMessage() for r in caplog.records if r.getMessage().startswith("resource_governor.host_memory")]

        with caplog.at_level("INFO", logger=probe_mod.logger.name):
            sut.snapshot()
            (tmp_path / "memory.current").unlink()
            sut.snapshot()
            assert_not_logged(caplog.records, "resource_governor.host_memory_short_cleared")
            self._cgroup(tmp_path, limit_gib=27, used_gib=14)
            self._meminfo(tmp_path, monkeypatch, available_gib=20)
            sut.snapshot()

        assert events() == ["resource_governor.host_memory_short", "resource_governor.host_memory_short_cleared"]
        assert logged_line(caplog.records, logging.WARNING, "resource_governor.host_memory_short")
        assert logged_line(caplog.records, logging.INFO, "resource_governor.host_memory_short_cleared")

    def test_a_peek_counts_the_shortfall_and_commits_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        # The look before the first sample (policy.startup_brake) and the committed-memory ledger read peek(): a short host
        # must read as short there too, or a start on a short host admits against room the host does not have.
        self._cgroup(tmp_path, limit_gib=8, used_gib=2)
        self._meminfo(tmp_path, monkeypatch, available_gib=1)
        sut = SystemResourceProbe(baseline_tracker=BaselineMemoryTracker(calibration_samples=3))

        with caplog.at_level("INFO", logger=probe_mod.logger.name):
            peeked = sut.peek()

        assert peeked.mem_host_short_bytes == 5 * self.GIB
        assert peeked.mem_working_set_raw_bytes == 7 * self.GIB
        assert peeked.mem_working_set_bytes == 7 * self.GIB
        assert peeked.mem_own_bytes == 2 * self.GIB
        assert not [r for r in caplog.records if r.getMessage().startswith("resource_governor.host_memory")]
        with caplog.at_level("INFO", logger=probe_mod.logger.name):
            sut.snapshot()  # the transition is still the first sample's to log
        assert logged_line(caplog.records, logging.WARNING, "resource_governor.host_memory_short")
