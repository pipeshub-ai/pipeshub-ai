"""Item 12 of the linux scale run: does a full git-mode sync hold the whole listing, or every record, in memory?

The connector process peaked at 2.3 GB during a 103k-file sync. This runs a full sync of the same repository shape at two
sizes with a processor that keeps nothing (so the rig's own storage is not counted) and measures the Python heap's peak
twice: when the listing is complete (before any content step) and over the whole sync. A phase that held per-file state
would grow with the file count; a streaming one stays flat. It also records the largest batch handed to
``on_new_records``.
"""

from __future__ import annotations

import gc
import tracemalloc
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import pytest

from tests.support.git_sync_rig import FakeProcessor, make_rig
from tests.support.setpriv import needs_setpriv

if TYPE_CHECKING:
    from pathlib import Path

# stress: the 2,000- and 20,000-file syncs take minutes, too long for the per-PR shards (per-PR batch check: test_git_sync.py).
pytestmark = [
    pytest.mark.stress,
    needs_setpriv,
    pytest.mark.filterwarnings("error::pytest.PytestUnraisableExceptionWarning"),
    pytest.mark.timeout(600),
]

SMALL, LARGE = 2_000, 20_000
PER_FILE_LIMIT = 1024  # bytes of heap per extra file: one Record object alone is several KB


class CountingProcessor(FakeProcessor):
    """Keeps no record: counts what it is handed and the largest single batch."""

    def __init__(self) -> None:
        super().__init__()
        self.saved = 0
        self.largest_batch = 0

    async def on_new_records(self, items: list[tuple[Any, Any]]) -> None:
        self.saved += len(items)
        self.largest_batch = max(self.largest_batch, len(items))


@dataclass
class Run:
    listing_peak: int
    sync_peak: int
    proc: CountingProcessor


def tree(n: int) -> dict[str, bytes]:
    # linux's shape: folders two deep, short source files
    return {f"d{i % 40}/s{i % 25}/f{i}.c": f"int f{i};\n".encode() for i in range(n)}


def folders(n: int) -> int:
    parents = {path.rsplit("/", 1)[0] for path in tree(n)}
    return len(parents | {p.split("/", 1)[0] for p in parents})


async def measured_full_sync(tmp_path: Path, n: int) -> Run:
    rig = await make_rig(tmp_path, {7: tree(n)})
    try:
        rig.proc = CountingProcessor()
        repos, _ = rig.repos()
        listing_peak: list[int] = []
        evict = repos.git._evict_terminal

        async def at_listing_end(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401
            # _full_sync calls this once, right after the listing is complete and before classification and content
            listing_peak.append(tracemalloc.get_traced_memory()[1])
            await evict(*args, **kwargs)

        repos.git._evict_terminal = at_listing_end  # type: ignore[method-assign]
        gc.collect()
        tracemalloc.start()
        try:
            assert await repos._full_sync(rig.source.repo(), rig.source.head()) is True
            sync_peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        assert listing_peak, "the listing did not complete"
        return Run(listing_peak[0], sync_peak, rig.proc)
    finally:
        await rig.close()
        await rig.host.stop()


def per_extra_file(small: int, large: int) -> float:
    return (large - small) / (LARGE - SMALL)


async def test_the_listing_streams_and_the_content_steps_persist_in_bounded_batches(tmp_path: Path) -> None:
    """One test, so the two syncs run once (a module-scoped fixture inflates the first sync's heap peak and hides growth).

    The listing check is a guard (passes on main): the ls-tree listing goes to the on-disk RepoIndex in pages. The batch and
    heap checks fail on main: a content step builds a Record for every path it holds and persists them in one call, and a
    step can hold the whole repository, so the heap grows with the file count."""
    (tmp_path / "s").mkdir()
    (tmp_path / "l").mkdir()
    small = await measured_full_sync(tmp_path / "s", SMALL)
    large = await measured_full_sync(tmp_path / "l", LARGE)
    assert small.proc.saved == SMALL + folders(SMALL)
    assert large.proc.saved == LARGE + folders(LARGE)
    print(  # the measurement is the point; -s shows it
        f"\nlisting peak: {small.listing_peak / 2**20:.1f} MiB ({SMALL} files), {large.listing_peak / 2**20:.1f} MiB ({LARGE})"
        f"\nsync peak: {small.sync_peak / 2**20:.1f} MiB ({SMALL} files), {large.sync_peak / 2**20:.1f} MiB ({LARGE})"
        f"\nlargest persist batch: {small.proc.largest_batch} ({SMALL} files), {large.proc.largest_batch} ({LARGE})"
    )
    grow = per_extra_file(small.listing_peak, large.listing_peak)
    assert grow < PER_FILE_LIMIT, f"the listing's peak heap grows {grow:.0f} B per file"
    # The REST full sync and the no-content path persist batch_size * 4 records a call (batch_size is 100 in the rig).
    assert large.proc.largest_batch <= 400, f"one persist call took {large.proc.largest_batch} records"
    grow = per_extra_file(small.sync_peak, large.sync_peak)
    assert grow < PER_FILE_LIMIT, f"the sync's peak heap grows {grow:.0f} B per file"
