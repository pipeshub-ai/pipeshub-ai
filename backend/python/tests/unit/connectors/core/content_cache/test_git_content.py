# ruff: noqa: F811
"""The content half of the git source end to end over a local host (TG-1 fetch half, TG-41, TG-44, TG-31 shape)."""

from __future__ import annotations

import pytest

from app.connectors.core.base.content_cache.types import Budget, HeldBlob, StopReason
from app.connectors.sources.github_teams.git_content import (
    FetchStopped,
    StepKind,
    content_steps,
)
from tests.unit.connectors.core.content_cache.test_content_fetch import (  # noqa: F401
    BUDGET,
    KEY,
    Flag,
    Never,
    Rig,
    rig,
)


def held(rig: Rig, *names: str, unknown: tuple[str, ...] = ()) -> list[HeldBlob]:
    return [HeldBlob(n.encode(), rig.sha[n], None if n in unknown else len(rig.blobs[n]), None) for n in names]


async def test_oversize_is_judged_only_from_the_measured_size_of_a_blob_that_arrived(rig: Rig) -> None:
    """TG-41 (ii): size unknown at planning, measured in content.git after the fetch, then marked."""
    cache = rig.cache()
    names = ("a.txt", "c.bin", "d.bin")
    steps = [
        s
        async for s in content_steps(
            cache, KEY, held(rig, *names, unknown=names), measure=lambda: BUDGET, blob_cap=10**6,
            oversize_above=100_000, stop=Never(),
        )
    ]
    by = {s.kind: s for s in steps}
    assert set(by[StepKind.PRESENT].shas) == {rig.sha["a.txt"], rig.sha["c.bin"]}
    assert by[StepKind.OVERSIZE].shas == (rig.sha["d.bin"],) and by[StepKind.OVERSIZE].sizes[rig.sha["d.bin"]] == 300_000
    assert StepKind.REST not in by


async def test_a_small_disk_budget_gives_several_chunks_and_every_blob_arrives_exactly_once(rig: Rig) -> None:
    """TG-31 shape: the chunk is sized from the measured budget, which is read again before each chunk."""
    names = ("d.bin", "e.bin", "f.bin", "g.bin")
    reads = []
    cache = rig.cache()

    def measure() -> Budget:
        reads.append(1)
        return Budget(700_000, 8 * 1024**3, 0, 10**6)

    steps = [
        s async for s in content_steps(
            cache, KEY, held(rig, *names), measure=measure, blob_cap=300_000,
            oversize_above=10**9, stop=Never(),
        )
    ]
    got = [sha for s in steps for sha in s.shas]
    assert sorted(got) == sorted(rig.sha[n] for n in names) and {s.kind for s in steps} == {StepKind.PRESENT}
    assert len({s.plan.index for s in steps}) >= 2 and len(reads) > 2
    assert rig.uploads >= 2
    assert await cache.read_blob(KEY, rig.sha["g.bin"]) == rig.blobs["g.bin"]
    await cache.close()


async def test_a_budget_below_the_floor_sends_unknown_members_to_rest_with_no_request(rig: Rig) -> None:
    """TG-44 (iii): budget below the floor, git not attempted, nothing left unresolved."""
    names = ("a.txt", "c.bin")
    steps = [
        s async for s in content_steps(
            rig.cache(), KEY, held(rig, *names, unknown=names), measure=lambda: Budget(1000, 8 * 1024**3, 0, 10**6),
            blob_cap=100 * 1024**2, oversize_above=10**9, stop=Never(),
        )
    ]
    assert [(s.kind, s.reason) for s in steps] == [(StepKind.REST, "below_floor")]
    assert set(steps[0].shas) == {rig.sha[n] for n in names} and rig.host.paths == []


async def test_a_stop_is_checked_before_each_chunk_and_before_each_step(rig: Rig) -> None:
    flag = Flag()
    names = ("d.bin", "e.bin", "f.bin")
    seen = []
    with pytest.raises(FetchStopped) as raised:
        async for step in content_steps(
            rig.cache(), KEY, held(rig, *names), measure=lambda: Budget(400_000, 8 * 1024**3, 0, 10**6),
            blob_cap=300_000, oversize_above=10**9, stop=flag,
        ):
            seen.append(step)
            flag.on = True  # the delete lands after the first chunk was handed over
    assert raised.value.reason is StopReason.EVENT and len(seen) == 1
