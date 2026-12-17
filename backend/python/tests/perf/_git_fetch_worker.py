"""The process the memory-limit test (``test_git_fetch_under_memory_max.py``) runs inside a cgroup with ``memory.max`` set.

``python _git_fetch_worker.py <url> <ca file> <cache dir> <shas file> <result file>``: fetches every sha in the file as one chunk
through ``ContentCache`` (so through the production spawn chain) while sampling the anonymous memory of every other process
in its cgroup (git and its children), then writes what happened to the result file as JSON. Not collected by pytest.
"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.connectors.core.base.content_cache.content_fetch import ContentCache, GitRemote
from app.connectors.core.base.content_cache.size_budget import BOOTSTRAP_P99, ChunkPlan
from app.connectors.core.base.content_cache.source_choice import (
    ObservedRates,
    chunk_expected_bytes,
    fetch_limits,
)
from app.connectors.core.base.content_cache.types import Budget, RepoKey


def own_cgroup() -> Path:
    line = next(entry for entry in Path("/proc/self/cgroup").read_text().splitlines() if entry.startswith("0::"))
    return Path("/sys/fs/cgroup") / line.split("::", 1)[1].lstrip("/")


def rss_anon_kib(pid: int) -> int:
    try:
        for row in Path(f"/proc/{pid}/status").read_text().splitlines():
            if row.startswith("RssAnon:"):
                return int(row.split()[1])
    except OSError:
        pass
    return 0


class Sampler(threading.Thread):
    """The most the other processes of the cgroup held in anonymous memory at one moment."""

    def __init__(self, cgroup: Path, me: int) -> None:
        super().__init__(daemon=True)
        self.cgroup, self.me, self.peak_kib, self.stop = cgroup, me, 0, threading.Event()

    def run(self) -> None:
        while not self.stop.is_set():
            try:
                pids = [int(p) for p in (self.cgroup / "cgroup.procs").read_text().split()]
            except OSError:
                pids = []
            self.peak_kib = max(self.peak_kib, sum(rss_anon_kib(p) for p in pids if p != self.me))
            self.stop.wait(0.02)


class Never:
    def reason(self) -> None:
        return None


async def main(url: str, ca: str, cache: str, shas_file: str, result_file: str) -> None:
    shas = Path(shas_file).read_text().split()
    cgroup = own_cgroup()
    sampler = Sampler(cgroup, __import__("os").getpid())
    sampler.start()

    async def remote(_key: RepoKey) -> GitRemote:
        return GitRemote(url, None)

    # the product's own stall rule from its priors (nothing learned yet), not a fixed number
    observed: list[dict[str, float | None]] = []
    runs: list[dict[str, object]] = []
    from app.connectors.core.base.content_cache import content_fetch

    real_run_git = content_fetch.run_git

    async def traced(*args: object, **kw: object) -> object:
        result = await real_run_git(*args, **kw)  # type: ignore[arg-type]
        runs.append({
            "elapsed_s": result.elapsed_s, "first_progress_s": result.first_progress_s,
            "stalled": result.stalled, "returncode": result.returncode, "first_byte_s": kw.get("first_byte_s"), "deadline_s": kw.get("deadline_s"),
        })
        return result

    content_fetch.run_git = traced  # type: ignore[assignment]
    content = ContentCache(
        Path(cache), remote, ca_file=ca, tick_s=0.2,
        observer=lambda o: observed.append({"first_progress_s": o.first_progress_s, "elapsed_s": o.elapsed_s}),
        liveness=lambda plan: fetch_limits(
            ObservedRates(), units=len(plan.shas), expected_bytes=chunk_expected_bytes(ObservedRates(), plan.known, plan.unknown, BOOTSTRAP_P99), key="run_bps"
        ),
    )
    key = RepoKey("org", "conn", "repo")
    plan = ChunkPlan(0, tuple(shas), 0, 0, False, len(shas), ())
    try:
        result = await content.fetch_chunk(key, plan, stop=Never(), budget=Budget(1 << 40, 1 << 40, 0, 10**7))
    finally:
        sampler.stop.set()
        sampler.join(2)
        await content.close()
    events = dict(row.split() for row in (cgroup / "memory.events").read_text().splitlines())
    Path(result_file).write_text(json.dumps({
        "fetched": result.fetched, "missing": len(result.missing), "failure": None if result.failure is None else result.failure.kind,
        "received": result.bytes_received, "observed": observed, "runs": runs, "git_anon_peak_bytes": sampler.peak_kib * 1024,
        "events": {k: int(v) for k, v in events.items()}, "memory_max": (cgroup / "memory.max").read_text().strip(),
        "memory_peak": int((cgroup / "memory.peak").read_text()) if (cgroup / "memory.peak").exists() else None,
    }))


if __name__ == "__main__":
    asyncio.run(main(*sys.argv[1:6]))
