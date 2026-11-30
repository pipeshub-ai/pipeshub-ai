"""What memory limit a container has: reads cgroup v2 and v1 files and the Kubernetes marker, nothing else."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from tests.support.store_memory.budget import ContainerMemory

if TYPE_CHECKING:
    from collections.abc import Mapping

UNLIMITED_FLOOR = 2**62  # a limit at or above this is "no limit" (cgroup v1 reports it as a number near 2^63)
KUBERNETES_MARKER = "KUBERNETES_SERVICE_HOST"


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return None


def _number(text: str | None) -> int | None:
    return int(text) if text is not None and text.isdigit() else None


def _hierarchical_limit(stat: str | None) -> int | None:
    for line in (stat or "").splitlines():
        key, _, value = line.partition(" ")
        if key == "hierarchical_memory_limit":
            return _number(value.strip())
    return None


def host_memory_bytes(meminfo: Path) -> int | None:
    for line in (_read(meminfo) or "").splitlines():
        if line.startswith("MemTotal:"):
            parts = line.split()
            return int(parts[1]) * 1024 if len(parts) >= 2 and parts[1].isdigit() else None
    return None


def _min(a: int | None, b: int | None) -> int | None:
    """The smaller of two limits, None meaning "no limit"."""
    return b if a is None else a if b is None else min(a, b)


def _limit(text: str | None) -> int | None:
    """A cgroup limit in bytes; None for "max", unreadable, or at or above 2^62 ("no limit")."""
    value = _number(text)
    return None if value is None or value >= UNLIMITED_FLOOR else value


def probe(
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    env: Mapping[str, str] | None = None,
    meminfo: Path = Path("/proc/meminfo"),
    proc_cgroup: Path = Path("/proc/self/cgroup"),
) -> ContainerMemory:
    """The limit of this container's own cgroup.

    With a private cgroup namespace its cgroup is the mount's root (``memory.max``). With the host's namespace
    (Docker's ``default-cgroupns-mode=host``) the root has no ``memory.max``: the container's cgroup is the path
    ``/proc/self/cgroup`` names below the mount, and the smallest limit from there up to the root counts. cgroup v1 reads
    ``memory.limit_in_bytes`` and ``hierarchical_memory_limit`` of the memory hierarchy the same way. A limit at or above 2^62 is
    "none". When the cgroup cannot be read although it is not the root, the result is ``determined=False`` (fail closed), never
    "unlimited"."""
    kubernetes = bool((env or {}).get(KUBERNETES_MARKER))
    host = host_memory_bytes(meminfo)

    def result(limit: int | None, source: str, *, determined: bool = True) -> ContainerMemory:
        return ContainerMemory(limit, source, kubernetes, host, determined)

    def walk(directory: Path, *, include_top: bool) -> tuple[int | None, bool, bool]:
        """(smallest limit from ``directory`` up to the mount root, a limit was found, a limit file could not be read). Each file is read once."""
        limit: int | None = None
        found = False
        while True:
            if include_top or directory != cgroup_root:
                leaf = directory / "memory.max"
                if leaf.exists():
                    text = _read(leaf)
                    if text is None:
                        return None, found, True  # there and unreadable: an unknown limit, whatever an ancestor says
                    found, limit = True, _min(limit, _limit(text))
            if directory == cgroup_root or cgroup_root not in directory.parents:
                return limit, found, False
            directory = directory.parent

    rel = next((ln[3:] for ln in (_read(proc_cgroup) or "").splitlines() if ln.startswith("0::")), "")
    directory = cgroup_root / rel.lstrip("/")
    at_root = not rel.strip("/")
    own = _read(cgroup_root / "memory.max")
    if own is not None:
        # A process in a child group of that namespace (``0::/child``) is held by the tighter of the child's and its ancestors' limits too.
        # A path that does not resolve below the mount is NOT an unknown limit: the mount root has its own memory.max, so the mount IS the
        # container's group (a runtime that bind-mounts the container's cgroup there while /proc/self/cgroup still names the host path).
        limit = _limit(own)
        if not at_root and directory.is_dir():
            below, _found, unreadable = walk(directory, include_top=False)
            if unreadable:
                return result(None, f"cannot read a memory.max between {directory} and {cgroup_root}", determined=False)
            limit = _min(limit, below)
        return result(limit, "cgroup v2 memory.max")
    controllers = _read(cgroup_root / "cgroup.controllers")
    if controllers is not None and "memory" in controllers.split():
        # The group must exist below the mount (a path that does not resolve would otherwise read "max" from some parent and size the store
        # from the host). It may have no memory.max of its own and inherit its ancestors'; one that is there and cannot be read is unknown.
        if not at_root and not directory.is_dir():
            return result(None, f"{rel} does not resolve under {cgroup_root}", determined=False)
        limit, found, unreadable = walk(directory if not at_root else cgroup_root, include_top=True)
        if unreadable or not (found or at_root):
            return result(None, f"no readable memory.max for {rel or 'this cgroup'} under {cgroup_root}", determined=False)
        return result(limit, "cgroup v2 (host namespace)")
    memory_dir = cgroup_root / "memory"
    if memory_dir.is_dir():
        rel = next((ln.split(":", 2)[2] for ln in (_read(proc_cgroup) or "").splitlines()
                    if len(ln.split(":", 2)) == 3 and "memory" in ln.split(":", 2)[1].split(",")), "")
        # The container's own memory group when the host's hierarchy is visible (it resolves below the mount); else the mount's root.
        own = memory_dir / rel.lstrip("/")
        directory = own if rel.strip("/") and (own / "memory.limit_in_bytes").exists() else memory_dir
        text = _read(directory / "memory.limit_in_bytes")
        if text is None:
            return result(None, f"no memory.limit_in_bytes under {directory}", determined=False)
        return result(_min(_limit(text), _limit(str(_hierarchical_limit(_read(directory / "memory.stat")) or ""))), "cgroup v1")
    return result(None, "no cgroup memory file")


def _quota_cpus(quota: str | None, period: str | None) -> int | None:
    """CPUs a quota/period pair allows, rounded up; None for "max", a missing file or a quota that is not positive."""
    q, p = _number(quota), _number(period)
    return None if not q or not p else -(-q // p)


def cpus(
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    proc_cgroup: Path = Path("/proc/self/cgroup"),
    nproc: int = 1,
) -> int:
    """How many CPUs this container may use: its CPU quota (cgroup ``cpu.max``, or v1 ``cpu.cfs_quota_us``) rounded up,
    never more than ``nproc`` (the CPUs the process is allowed to run on), and at least 1. Like the memory limit, the
    smallest quota from the container's own group up to the root counts."""
    best = max(1, nproc)

    def take(value: int | None) -> None:
        nonlocal best
        if value is not None:
            best = max(1, min(best, value))

    def v2(directory: Path) -> None:
        text = _read(directory / "cpu.max")
        if text is not None:
            quota, _, period = text.partition(" ")
            take(_quota_cpus(quota, period.strip() or "100000"))

    if (cgroup_root / "cpu.max").exists() or (cgroup_root / "cgroup.controllers").exists():
        rel = next((ln[3:] for ln in (_read(proc_cgroup) or "").splitlines() if ln.startswith("0::")), "")
        directory = cgroup_root / rel.lstrip("/")
        if not rel.strip("/") or not directory.is_dir():
            directory = cgroup_root  # the mount root is the container's group (private namespace), or the path does not resolve
        while directory == cgroup_root or cgroup_root in directory.parents:
            v2(directory)  # a quota is enforced hierarchically: the process's own group and every ancestor's
            if directory == cgroup_root:
                break
            directory = directory.parent
    else:
        lines = [ln.split(":", 2) for ln in (_read(proc_cgroup) or "").splitlines() if len(ln.split(":", 2)) == 3]
        for sub in ("cpu", "cpu,cpuacct"):
            base = cgroup_root / sub
            if (base / "cpu.cfs_quota_us").exists():
                rel = next((ln[2] for ln in lines if set(sub.split(",")) <= set(ln[1].split(","))), "")
                directory = base / rel.lstrip("/")
                if not rel.strip("/") or not (directory / "cpu.cfs_quota_us").exists():
                    directory = base
                while directory == base or base in directory.parents:
                    take(_quota_cpus(_read(directory / "cpu.cfs_quota_us"), _read(directory / "cpu.cfs_period_us")))
                    if directory == base:
                        break
                    directory = directory.parent
                break
    return best
