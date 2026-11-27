"""The content half of the git source: held blobs in, settled steps out, one chunk at a time.

Each step is safe to persist the moment it is yielded: a ``present`` step's blobs are in ``content.git`` with
measured sizes, so the caller may publish their records; ``oversize`` is judged only from a measured size; ``rest``
and ``deferred`` say who decides the rest. The stop signals are checked before every fetch and again before every
step is yielded, so a deleted connector gets no record written after its delete.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING

from app.connectors.core.base.content_cache.size_budget import (
    BOOTSTRAP_P99,
    ChunkCursor,
    ChunkPlan,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterable, Mapping, Sequence

    from app.connectors.core.base.content_cache.content_fetch import (
        ContentCache,
        StopSignal,
    )
    from app.connectors.core.base.content_cache.types import (
        Budget,
        HeldBlob,
        RepoKey,
        StopReason,
    )


class StepKind(Enum):
    PRESENT = "present"  # in content.git, within the size limit: persist the records
    OVERSIZE = "oversize"  # in content.git, measured over the limit: AUTO_INDEX_OFF with the reason
    REST = "rest"  # per-file REST by sha decides (below floor, absent after fetch, not our ref, breach, failure)
    DEFERRED = "deferred"  # left to a fresh listing at the next sync


@dataclass(frozen=True, slots=True)
class ContentStep:
    kind: StepKind
    shas: tuple[str, ...]
    sizes: Mapping[str, int]
    plan: ChunkPlan
    reason: str


class FetchStopped(Exception):
    def __init__(self, reason: StopReason) -> None:
        super().__init__(reason.value)
        self.reason = reason


def _check(stop: StopSignal) -> None:
    reason = stop.reason()
    if reason is not None:
        raise FetchStopped(reason)


async def content_steps(
    cache: ContentCache,
    key: RepoKey,
    held: Iterable[HeldBlob],
    *,
    measure: Callable[[], Budget],
    blob_cap: int,
    oversize_above: int,
    stop: StopSignal,
    members_for: Callable[[Sequence[str]], Mapping[str, Sequence[str]]] | None = None,
    p99: int = BOOTSTRAP_P99,
    silence_s: float | None = None,
) -> AsyncIterator[ContentStep]:
    """``blob_cap`` is the chunk floor, ``oversize_above`` the largest indexable blob, ``measure`` reads the budget
    again before each chunk and ``members_for`` maps a chunk's shas to the record ids written in its pack manifest."""
    cursor = ChunkCursor(held, blob_cap=blob_cap, p99=p99)
    while True:
        _check(stop)
        plan = cursor.next(measure())
        if plan is None:
            return
        members = members_for(plan.shas) if members_for is not None else None
        parts = cache.fetch_plan(key, plan, stop=stop, budget=measure(), members=members, silence_s=silence_s)
        async with contextlib.aclosing(parts):
            async for part in parts:
                _check(stop)
                if part.disposition == "present":
                    big = tuple(s for s in part.shas if part.sizes[s] > oversize_above)
                    ok = tuple(s for s in part.shas if part.sizes[s] <= oversize_above)
                    if ok:
                        yield ContentStep(StepKind.PRESENT, ok, {s: part.sizes[s] for s in ok}, part.plan, part.reason)
                    if big:
                        yield ContentStep(StepKind.OVERSIZE, big, {s: part.sizes[s] for s in big}, part.plan, part.reason)
                else:
                    kind = StepKind.DEFERRED if part.disposition == "deferred" else StepKind.REST
                    yield ContentStep(kind, part.shas, {}, part.plan, part.reason)
