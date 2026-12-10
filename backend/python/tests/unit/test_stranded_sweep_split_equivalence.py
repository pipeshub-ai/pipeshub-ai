"""T12: the sweep that reads only the indexes of the three kinds of waiting record sends exactly what the sweep that walks the whole waiting set sends.

Generated worlds (fixed seeds, in the repo): records in both waiting statuses on two connectors, connector and upload origins, clocks around the age cutoff, rate-limit
waits pending and spent, restored and pushed uploads that may be re-sent and uploads that may not, placeholders, back-off counts and earlier re-sends. Each world
satisfies what the marker and the backfill guarantee (every waiting record has a numeric queue time, except a pushed upload, which the upload seek finds). The rule is
the real one (``republish_eligible``, ``deferral_due``, the age and back-off tests of the sweep), run over the whole waiting set by the legacy walk; the split
sweep runs with the walk off and reads only the seeks. Their sets of sent records are compared, with the lane backlog unreadable (age and back-off alone).
"""
from __future__ import annotations

import random
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.indexing_main import _BACKFILL_CLEAN_CYCLES, _republish_stranded_records
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.support.fake_record_graph import FakeRecordGraph
from tests.support.waiting_split_reference import split_page

HOUR = 3_600_000
_FROZEN: dict[str, int] = {"now": 0}
SEEDS = [11, 202, 3003, 40004, 505005, 6060606, 70707070, 808080808]
PUSHED = "pb1:" + "a" * 64 + ":" + "b" * 16


def _world(seed: int, now: int) -> FakeRecordGraph:
    rng = random.Random(seed)
    graph = FakeRecordGraph()
    for i in range(160):
        key = f"r{i:04d}"
        connector = rng.choice(["c1", "c2"])
        status = rng.choice(["QUEUED", "NOT_STARTED"])
        queued = now - int(rng.choice([0.2, 0.9, 1.0, 1.1, 2.0, 30.0, 400.0]) * HOUR) + rng.randint(-1000, 1000)
        fields: dict = {"queuedAtTimestamp": queued, "updatedAtTimestamp": queued - rng.choice([0, HOUR, 90 * HOUR])}
        kind = rng.choice(["connector"] * 6 + ["deferred", "spent", "restored", "pushed", "plain_upload", "placeholder", "legacy_deferred", "legacy_deferred_no_clock"])
        if kind == "connector":
            if rng.random() < 0.4:
                fields["lastRepublishedAt"] = now - int(rng.choice([0.1, 0.5, 1.5, 5.0, 40.0]) * HOUR)
                fields["republishCount"] = rng.choice([1, 2, 3])
        elif kind == "deferred":
            fields.update(retryNotBefore=now + rng.choice([-2 * HOUR, -1000, 5000, 3 * HOUR]), rateLimitedSince=queued, deferralPending=True)
        elif kind == "legacy_deferred":
            # written by a release before the flag: a wait pending (or just ended), no deferralPending, a queue time before it
            fields.update(retryNotBefore=now + rng.choice([-2 * HOUR, -1000, 5000, 3 * HOUR]), rateLimitedSince=queued)
            fields["queuedAtTimestamp"] = fields["retryNotBefore"] - rng.choice([HOUR, 10 * HOUR])
            queued = fields["queuedAtTimestamp"]
        elif kind == "legacy_deferred_no_clock":
            # no queue time at all, and an update time after the wait ends: the repaired clock must not void the wait
            fields.update(retryNotBefore=now - rng.choice([2 * HOUR, 1000]), rateLimitedSince=now - 30 * HOUR)
            fields["queuedAtTimestamp"] = None
            fields["updatedAtTimestamp"] = now - 100
        elif kind == "spent":
            fields.update(retryNotBefore=now - 5 * HOUR, rateLimitedSince=queued - HOUR, lastRepublishedAt=now - 4 * HOUR, republishCount=1)
        elif kind == "restored":
            fields.update(origin="UPLOAD", restoredAtTimestamp=queued, strandRepublish=True)
            status = "NOT_STARTED"
        elif kind == "pushed":
            fields.update(origin="UPLOAD", externalRevisionId=PUSHED, strandRepublish=True)
            if rng.random() < 0.5:
                fields["queuedAtTimestamp"] = None            # a push writes no queue time: the upload seek finds it, and its age falls back to updatedAt
            fields["updatedAtTimestamp"] = now - int(rng.choice([0.2, 2.0]) * HOUR)
        elif kind == "plain_upload":
            fields.update(origin="UPLOAD")
        elif kind == "placeholder":
            fields.update(isPlaceholder=True)
        graph.add_queued(key, connector, queued, **fields)
        graph.records[key]["indexingStatus"] = status
        graph.records[key].update({k: v for k, v in fields.items() if k in ("queuedAtTimestamp", "origin")})
        if graph.records[key].get("queuedAtTimestamp") is None:
            graph.records[key].pop("queuedAtTimestamp", None)
    return graph


async def _sent(graph: FakeRecordGraph, monkeypatch: pytest.MonkeyPatch, *, legacy: bool, split: bool) -> set[str]:
    # One instant for both sweeps of a world: the worlds put records within a second of the age cutoff, and two sweeps a few milliseconds apart (more on a loaded host)
    # would otherwise decide a record on either side of it.
    monkeypatch.setattr("app.indexing_main.get_epoch_timestamp_in_ms", lambda: _FROZEN["now"])
    monkeypatch.setenv("STRANDED_RECORD_REPUBLISH_AFTER_SECONDS", "3600")
    monkeypatch.setenv("STRANDED_SWEEP_LEGACY_WALK", "true" if legacy else "false")
    graph.split_reads = []  # type: ignore[attr-defined]
    if split:
        # With the walk flag off the sweep still walks until its own backfill has had two cycles in a row repair nothing (``_pages_waiting``);
        # ``_backfill`` above did the repair, so the sweep is put where two such cycles leave it, and the spy below shows the seeks were read.
        monkeypatch.setitem(_BACKFILL_CLEAN_CYCLES, "org-1", 2)
        read = graph.get_waiting_split_page

        async def spied(org_id, kind, *args, **kwargs):  # noqa: ANN202
            graph.split_reads.append(kind)  # type: ignore[attr-defined]
            return await read(org_id, kind, *args, **kwargs)

        graph.get_waiting_split_page = spied  # type: ignore[method-assign]
    if not split:
        async def nothing(*_args, **_kwargs):  # noqa: ANN202
            return split_page([], "org-1", "due", "QUEUED", "c", 0, None, 1)

        graph.get_waiting_split_page = nothing  # type: ignore[method-assign]
    producer = AsyncMock()

    async def run_coordination(coro):  # noqa: ANN202
        return await coro

    await _republish_stranded_records(
        graph_provider=graph, logger=MagicMock(), producer=producer, run_coordination=run_coordination, concurrency_manager=None, page_size=7, org_id="org-1",
    )
    return {c.kwargs["key"] for c in producer.send_event.await_args_list}


async def _backfill(graph: FakeRecordGraph, now: int) -> None:
    """One finished backfill cycle, as the sweep runs it (a few pages a pass) before the legacy walk is turned off."""
    from app.modules.indexing.waiting_backfill import (
        BackfillState,
        backfill_waiting_markers,
    )

    connectors = ["c1", "c2"]
    state = BackfillState()
    while not state.cycle_done(connectors):
        await backfill_waiting_markers(graph, MagicMock(), "org-1", connectors, state, page_size=7, max_pages=5, now_ms=now)


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", SEEDS)
async def test_the_seeks_alone_send_what_the_walk_of_the_waiting_set_sends(seed: int, monkeypatch: pytest.MonkeyPatch) -> None:
    now = get_epoch_timestamp_in_ms()
    _FROZEN["now"] = now
    walk = await _sent(_world(seed, now), monkeypatch, legacy=True, split=False)
    backfilled = _world(seed, now)
    await _backfill(backfilled, now)
    seeks = await _sent(backfilled, monkeypatch, legacy=False, split=True)
    assert {"due", "upload", "deferral"} <= set(backfilled.split_reads), (
        f"the seek reader did not run for every kind of waiting record (it ran for {sorted(set(backfilled.split_reads))}); with the walk off the sweep still walks "
        "until two backfill cycles in a row have repaired nothing"
    )
    assert walk, "the world sends nothing: the case would pass for any seek"
    assert seeks == walk, f"missed by the seeks: {sorted(walk - seeks)}; sent only by them: {sorted(seeks - walk)}"


@pytest.mark.asyncio
async def test_the_walk_and_the_seeks_together_send_each_record_once(monkeypatch: pytest.MonkeyPatch) -> None:
    now = get_epoch_timestamp_in_ms()
    _FROZEN["now"] = now
    graph = _world(SEEDS[0], now)
    monkeypatch.setenv("STRANDED_RECORD_REPUBLISH_AFTER_SECONDS", "3600")
    monkeypatch.setenv("STRANDED_SWEEP_LEGACY_WALK", "true")
    producer = AsyncMock()

    async def run_coordination(coro):  # noqa: ANN202
        return await coro

    await _republish_stranded_records(
        graph_provider=graph, logger=MagicMock(), producer=producer, run_coordination=run_coordination, concurrency_manager=None, page_size=7, org_id="org-1",
    )
    keys = [c.kwargs["key"] for c in producer.send_event.await_args_list]
    assert keys and len(keys) == len(set(keys))
