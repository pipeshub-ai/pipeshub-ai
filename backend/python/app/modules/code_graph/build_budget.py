"""How much memory a code-graph build may use, and how big its next unit is.

The reservation is a ceiling, not a grant: before every pre-pass batch and every partition the build re-reads what the
container can still give and sizes the unit as ``min(what is left of its reservation, a share of current headroom)``.
Below the floor it waits (``WaitingOnMemory``), it never runs on a guess.

Where headroom comes from, in order: the cgroup (limit minus usage, plus reclaimable file cache), else the pod's memory
request minus usage when there is no limit, else what the OS reports as available (psutil: Linux, macOS, Windows),
never total memory. ``PIPESHUB_MEMORY_BUDGET`` caps it. Under ``PIPESHUB_CAPACITY_PROFILE=legacy`` other services in
the container are not ledger members, so this is best effort against other processes that do not cooperate; only a ledger
reservation makes it a guarantee.
"""
from __future__ import annotations

import asyncio
import os
import re
import threading
import weakref
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

from app.capacity import cgroup
from app.capacity.knobs import parse_bytes

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

__all__ = ["BuildBudget", "CgroupMemory", "MemorySource", "UnitSizer", "WaitingOnMemory"]

_MIB = 1 << 20


class WaitingOnMemory(RuntimeError):
    """Headroom stayed below the floor for the whole wait: the build is retried later, not failed."""


class MemorySource(Protocol):
    def available(self) -> int | None:
        """Bytes the container can still allocate, or None when unknown."""


class CgroupMemory:
    """Headroom from the cgroup, the pod request, or the OS, in that order."""

    def available(self) -> int | None:
        cap = parse_bytes(os.environ.get("PIPESHUB_MEMORY_BUDGET", ""))
        found = self._cgroup_available()
        if found is None:       # 0 is a measurement (a cgroup at its limit), not an absence: only None falls back to the node
            found = self._os_available()
        if found is None:
            return None      # nothing measured: a configured cap is a ceiling on a measurement, not a measurement
        return min(found, cap) if cap else found

    @staticmethod
    def _usage() -> tuple[int | None, int]:
        current = cgroup.read_int(cgroup.resolve_path("memory", "memory.usage_in_bytes", "memory.current"))
        stat = cgroup.read_text(cgroup.resolve_path("memory", "memory.stat", "memory.stat")) or ""
        match = re.search(r"^(?:total_)?inactive_file\s+(\d+)", stat, re.MULTILINE)
        return current, int(match.group(1)) if match else 0

    def _cgroup_available(self) -> int | None:
        limit, kind = cgroup.memory_limit()
        current, reclaimable = self._usage()
        if limit is None:
            request = parse_bytes(os.environ.get("PIPESHUB_MEMORY_REQUEST", ""))
            limit = request or None
        if limit is None:
            return None         # no limit visible: the node's headroom is the answer (the caller's fallback)
        if current is None:
            return 0            # a limit applies and what is used under it is unknown: no headroom is known, so the build waits
        own = max(0, limit - max(0, current - reclaimable))
        # One headroom per finite limit in the hierarchy, each from the usage of the cgroup that carries it: ``limit`` is the smallest of
        # them, which belongs to the member or to an ancestor, and the member's usage cannot be set against an ancestor's limit.
        return min(self._limit_headrooms(kind) or [own])

    @staticmethod
    def _limit_headrooms(kind: str) -> list[int]:
        """Headroom under the member's and each visible ancestor cgroup's own finite limit, from that cgroup's own usage and reclaimable
        cache. A finite limit whose usage cannot be read counts as no headroom."""
        if kind not in ("v1", "v2"):
            return []
        v2 = kind == "v2"
        files = cgroup._with_ancestors(
            cgroup.resolve_path("memory", "memory.max" if v2 else "memory.limit_in_bytes", "memory.max"), cgroup.CGROUP_ROOT if v2 else cgroup.CGROUP_ROOT / "memory")
        out: list[int] = []
        for f in files:
            raw = cgroup.read_text(f)
            try:
                limit = None if raw is None or raw == "max" else int(raw)
            except ValueError:
                limit = None
            if limit is None or limit >= cgroup.MEM_V1_NO_LIMIT_SENTINEL:
                continue
            used = cgroup.read_int(f.parent / ("memory.current" if v2 else "memory.usage_in_bytes"))
            if used is None:
                out.append(0)
                continue
            stat = cgroup.read_text(f.parent / "memory.stat") or ""
            match = re.search(r"^(?:total_)?inactive_file\s+(\d+)", stat, re.MULTILINE)
            out.append(max(0, limit - max(0, used - (int(match.group(1)) if match else 0))))
        return out

    @staticmethod
    def _os_available() -> int | None:
        try:
            import psutil
            return int(psutil.virtual_memory().available)
        except Exception:
            return None


@dataclass
class UnitSizer:
    """Files per unit from accounted bytes: an EWMA of the live bytes one file's facts take, never process RSS."""

    bytes_per_file: float = 0.0
    alpha: float = 0.3

    def observe(self, files: int, live_bytes: int) -> None:
        if files <= 0 or live_bytes <= 0:
            return
        per = live_bytes / files
        self.bytes_per_file = per if not self.bytes_per_file else (1 - self.alpha) * self.bytes_per_file + self.alpha * per

    def files_for(self, budget_bytes: int, default: int = 64) -> int:
        if not self.bytes_per_file:
            return default
        return max(1, int(budget_bytes // self.bytes_per_file))


# What the builds of this process have reserved, by budget: the headroom a build is admitted against is what the others have left.
_LEDGER: dict[int, int] = {}
_LEDGER_LOCK = threading.Lock()


@dataclass
class BuildBudget:
    source: MemorySource = field(default_factory=CgroupMemory)
    share: float = 0.5                  # of the headroom of the moment, a ratio, not a size
    floor_bytes: int = 64 * _MIB        # below this a unit does not run: one file's bindings and one block's facts
    wait_seconds: float = 600.0
    poll_seconds: float = 2.0
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    reservation: int = 0
    # Share of the reservation the units may use for their own state (the rest is the cache and slack).
    unit_fraction: float = 1.0
    # The reservation is a ceiling on how far the process may grow from where the build began: units shrink to keep to it.
    hard_ceiling: bool = False
    sizer: UnitSizer = field(default_factory=UnitSizer)

    def headroom(self) -> int:
        free = self.source.available()
        if free is None:
            raise WaitingOnMemory("memory headroom is unknown; not running a build on a guess")
        return free

    def admit(self, needed: int) -> int:
        """Set the reservation (a ceiling) for a build that wants ``needed`` bytes."""
        with _LEDGER_LOCK:
            # Another build of this process has reserved memory it may not have touched yet, which the host's free memory still shows:
            # a build is admitted against what the others' reservations leave, so two builds never reserve the same bytes.
            others = sum(held for owner, held in _LEDGER.items() if owner != id(self))
            free = max(0, self.headroom() - others)
            self.reservation = int(min(max(needed, self.floor_bytes), free * self.share))
            if self.reservation < self.floor_bytes:
                _LEDGER.pop(id(self), None)
                share = int(free * self.share)
                raise WaitingOnMemory(
                    f"{free} bytes free of the host's headroom after the {others} other builds of this process reserved, of which a build may "
                    f"take {self.share:.0%} ({share}): below the {self.floor_bytes} it needs, so it waits for {int(self.floor_bytes / self.share)} free")
            if id(self) not in _LEDGER:
                weakref.finalize(self, _LEDGER.pop, id(self), None)     # a budget that is dropped without ``release`` holds nothing
            _LEDGER[id(self)] = self.reservation
        return self.reservation

    def would_fit(self, needed: int, ignoring: BuildBudget | None = None) -> bool:
        """Whether ``admit(needed)`` would reserve ``needed`` now (a build that does is built in process), without reserving anything.

        ``ignoring``: a build whose reservation will be given back before this one admits (the one holding the in-process slot it waits for)."""
        with _LEDGER_LOCK:
            others = sum(held for owner, held in _LEDGER.items() if owner != id(self) and (ignoring is None or owner != id(ignoring)))
            try:
                free = max(0, self.headroom() - others)
            except WaitingOnMemory:
                return False
            return needed <= int(free * self.share)

    def release(self) -> None:
        """The build is over (however it ended): its reservation is free for the next one."""
        with _LEDGER_LOCK:
            _LEDGER.pop(id(self), None)

    async def unit_bytes(self) -> int:
        """Bytes the next unit may use: re-read now, capped by the reservation. Waits while headroom is below the floor."""
        waited = 0.0
        while True:
            now = int(self.headroom() * self.share)
            allowed = min(self.reservation or now, now)
            if allowed >= self.floor_bytes:
                return allowed
            if waited >= self.wait_seconds:
                raise WaitingOnMemory(f"headroom stayed at {now} bytes for {waited:.0f}s")
            await self.sleep(self.poll_seconds)
            waited += self.poll_seconds

    async def files_for_next_unit(self, default: int = 64) -> int:
        return self.sizer.files_for(await self.unit_bytes(), default)
