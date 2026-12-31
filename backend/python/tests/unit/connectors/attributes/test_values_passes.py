"""Values chunks past the first: stored placement, the background passes that read them, and the coverage they earn.

A key's chunk is stored on its definition and kept by every definitions pass, so the passes read the same keys for
the same chunk on every sync. A chunk's keys read ``indexed`` only after its pass finished over every record, and only
the keys that pass asked the source for; a stop, an outage or a spent budget promotes nothing.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import threading
from dataclasses import replace
from typing import Any
from unittest.mock import patch

import pytest

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.attributes import kit as kit_module
from app.connectors.core.attributes import values_passes as vps
from app.connectors.core.attributes.kit import AttributeKit
from app.modules.attributes import coverage as cov
from app.modules.attributes.catalog_store import (
    NO_GENERATION,
    CatalogScopeMoved,
    GenerationalCatalogStore,
)
from app.modules.attributes.claims import SOURCE_ATTRIBUTES, VALUES_AS_OF
from app.modules.attributes.definition import Visibility
from app.modules.attributes.values_pass import (
    CHUNK_SIZE,
    MAX_VALUE_PASSES,
    ChunkRead,
    write_chunk,
)
from tests.support.catalog_seal_cases import SCOPE as V1_SCOPE
from tests.support.catalog_seal_cases import frozen_defs, v1_build
from tests.support.deferred_cancels import cancel_and_wait, deferred_cancels
from tests.support.in_memory_config import InMemoryConfigService
from tests.support.log_capture import assert_text_free, failure_line, logged_line
from tests.unit.connectors.attributes.fakes import FakeTicketsSource
from tests.unit.modules.attributes.test_values_pass_and_serialisation import (
    _Graph,
    _node,
)

ORG, CONNECTOR = "org-1", "conn-fake-1"
LOG = logging.getLogger("values-passes-test")


class _Config:
    def __init__(self) -> None:
        self.saved: dict[str, Any] = {}
        self.down = False

    async def get_config(self, key: str, *_: object, **__: object) -> Any:  # noqa: ANN401
        if self.down:
            raise ConnectionError("store down 10.0.0.9")
        return self.saved.get(key)

    async def compare_and_set_config(self, key: str, expected: object, value: object) -> bool:
        if self.saved.get(key) != expected:
            return False
        self.saved[key] = value
        return True


def _field(n: int) -> dict[str, Any]:
    return {"id": n, "title": f"Field {n}", "type": "integer", "visible_in_portal": True}


def _site(count: int, start: int = 1_000) -> list[dict[str, Any]]:
    return [_field(n) for n in range(start, start + count)]


def _placed(found: Any) -> dict[str, int]:  # noqa: ANN401
    return {d.key: d.values_chunk for d in found.definitions}


class _Store:
    """The data store's claim writer over a fake graph."""

    def __init__(self, graph: _Graph) -> None:
        self.graph = graph

    async def write_claim_chunk(self, connector_id: str, chunk: int, keys: Any, reads: Any) -> Any:  # noqa: ANN401
        return await write_chunk(self.graph, CollectionNames.RECORDS.value, chunk, keys, reads, connector_id=connector_id)


def _store(graph: _Graph) -> _Store:
    return _Store(graph)


def _kit() -> AttributeKit:
    return AttributeKit(FakeTicketsSource(), CONNECTOR, "FAKE")


# ---- stored placement -----------------------------------------------------------------------------------------------


def test_a_field_added_ahead_of_the_window_moves_no_key_out_of_chunk_one() -> None:
    kit = _kit()
    first = kit.definitions(_site(CHUNK_SIZE + 10))
    again = kit.definitions([_field(1), *_site(CHUNK_SIZE + 10)], stored_chunks=_placed(first))
    before = {d.key: d.values_chunk for d in first.definitions}
    assert {d.key: d.values_chunk for d in again.definitions if d.key in before} == before
    assert set(again.fetched) == set(first.fetched), "the list call asks for the same fields"
    assert next(d for d in again.definitions if d.key == f"{CONNECTOR}/1").values_chunk == 2


def test_a_removed_fields_place_in_chunk_one_goes_to_the_next_new_key() -> None:
    kit = _kit()
    first = kit.definitions(_site(CHUNK_SIZE + 10))
    # The first field goes and a new one comes: it takes the free place in chunk 1, which the sync's own request reads.
    again = kit.definitions([*_site(CHUNK_SIZE + 9, start=1_001), _field(9_999)], stored_chunks=_placed(first))
    chunks = {d.key: d.values_chunk for d in again.definitions}
    assert chunks[f"{CONNECTOR}/9999"] == 1
    assert chunks[f"{CONNECTOR}/{1_000 + CHUNK_SIZE}"] == 2, "a chunk-2 key never moves into chunk 1"
    assert f"{CONNECTOR}/{1_000 + CHUNK_SIZE}" not in {d.key for d in again.fetched.values()}


def test_the_list_call_asks_for_exactly_the_stored_chunk_one() -> None:
    found = _kit().definitions(_site(CHUNK_SIZE * 2 + 3))
    assert {d.key for d in found.fetched.values()} == {d.key for d in found.definitions if d.values_chunk == 1}
    assert {d.values_chunk for d in found.definitions} == {1, 2, 3}


def test_keys_past_the_last_chunk_have_no_chunk_and_are_not_fetched() -> None:
    found = _kit().definitions(_site(CHUNK_SIZE * MAX_VALUE_PASSES + 2))
    unplaced = [d for d in found.definitions if d.values_chunk == 0]
    assert len(unplaced) == 2
    assert cov.plan(found.definitions, set())[unplaced[0].key] == cov.NOT_FETCHED


@pytest.mark.asyncio
async def test_register_keeps_each_keys_stored_chunk_across_saves_and_a_v1_rollback() -> None:
    config, kit = InMemoryConfigService(), _kit()
    first = await kit.register(config, ORG, _site(CHUNK_SIZE + 10))  # type: ignore[arg-type]
    assert first.carried == frozenset(), "nothing was stored before the first save"
    # A v1-only build rewrites the scope: it stores no chunk, and the generation still holds the placement.
    await v1_build(config).save_scope(ORG, CONNECTOR, [])
    again = await kit.register(config, ORG, [_field(1), *_site(CHUNK_SIZE + 10)])  # type: ignore[arg-type]
    assert {d.key: d.values_chunk for d in again.definitions if d.key in _placed(first)} == _placed(first)
    assert again.carried == frozenset(_placed(first))
    saved = await GenerationalCatalogStore(config).stored_chunks(ORG, CONNECTOR)  # type: ignore[arg-type]
    assert saved == _placed(again)


# ---- the passes -----------------------------------------------------------------------------------------------------


def _world(records: int = 150) -> _Graph:
    return _Graph({f"r{i}": _node({}, rev=1) | {"_key": f"r{i}"} for i in range(records)})


def _fetcher(records: int = 150, page: int = 100, calls: list | None = None, fail_on: tuple[int, int] | None = None,
             gate: asyncio.Event | None = None, started: asyncio.Event | None = None,
             stop_on: tuple[int, int, str, bool] | None = None,
             unread_on: tuple[int, int] | None = None) -> vps.PageFetcher:
    """Pages of ``page`` records, billed as Jira bills them (1 a call, 1 a record). ``stop_on``: (chunk, start, signal,
    after) has the source stop the passes at that page, refusing it (``after`` false) or after answering it."""

    def for_chunk(chunk: int, defs: list, budget: vps.PassBudget) -> vps.FetchPage:
        async def fetch(cursor: str | None) -> tuple[list[ChunkRead], str | None]:
            start = int(cursor or 0)
            budget.before_call(1 + page)
            if calls is not None:
                calls.append((chunk, start, tuple(sorted(d.key for d in defs))))
            if started is not None:
                started.set()
            if gate is not None:
                await gate.wait()
            if fail_on == (chunk, start):
                raise ConnectionError("Jira said: issue PROJ-7 for alice@example.com is gone")
            if stop_on is not None and stop_on[:2] == (chunk, start) and not stop_on[3]:
                budget.charge(1)
                raise vps.PassStopped(stop_on[2])
            ids = range(start, min(start + page, records))
            budget.charge(1 + len(ids))
            if stop_on is not None and stop_on[:2] == (chunk, start):
                budget.stop(stop_on[2])
            if unread_on == (chunk, start):
                budget.leave_unread(1)
            nxt = start + page
            return ([ChunkRead(f"r{i}", {d.key: i for d in defs}, 9, 0) for i in ids],
                    str(nxt) if nxt < records else None)

        return fetch

    return for_chunk


async def _baseline(config: _Config, kit: AttributeKit, fields: list[dict[str, Any]]) -> Any:  # noqa: ANN401
    found = kit.definitions(fields)
    await kit.record_coverage(config, ORG, found.definitions, found.fetched.values(), complete=True, log=LOG)
    return found


def _keys_of(found: Any, chunk: int) -> set[str]:  # noqa: ANN401
    return {d.key for d in found.definitions if d.values_chunk == chunk}


@pytest.mark.asyncio
async def test_each_later_chunk_is_read_with_its_own_keys_and_written_to_every_record(
        caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    config, kit, graph, calls = _Config(), _kit(), _world(), []
    found = await _baseline(config, kit, _site(CHUNK_SIZE * 2 + 3))
    out = await vps.run_values_passes(_store(graph), config, ORG, CONNECTOR, found.definitions, _fetcher(calls=calls),
                                      complete=True, log=LOG)
    assert out.finished == [2, 3] and out.unfinished == []
    assert out.api_calls == 4, "two pages a chunk, one call a page"
    assert {c[2] for c in calls if c[0] == 2} == {tuple(sorted(_keys_of(found, 2)))}
    assert {c[2] for c in calls if c[0] == 3} == {tuple(sorted(_keys_of(found, 3)))}
    node = graph.nodes["r149"]
    assert json.loads(node[VALUES_AS_OF]) == {"2": 9, "g2": 0, "3": 9, "g3": 0}
    assert set(json.loads(node[SOURCE_ATTRIBUTES])) == _keys_of(found, 2) | _keys_of(found, 3)
    end = logged_line(caplog.records, logging.INFO, "values_pass.run.end")
    assert (end.finished, end.api_calls, end.promoted) == (2, 4, CHUNK_SIZE + 3)


@pytest.mark.asyncio
async def test_a_finished_pass_of_a_complete_sync_indexes_exactly_the_keys_it_read() -> None:
    config, kit = _Config(), _kit()
    fields = _site(CHUNK_SIZE * MAX_VALUE_PASSES + 2)
    found = await _baseline(config, kit, fields)
    before = await cov.CoverageStore(config).load(ORG, CONNECTOR)
    assert {before[k] for k in _keys_of(found, 2)} == {cov.BUILDING}, "no completion is promised before the pass"
    await vps.run_values_passes(_store(_world()), config, ORG, CONNECTOR, found.definitions, _fetcher(), complete=True, log=LOG)
    after = await cov.CoverageStore(config).load(ORG, CONNECTOR)
    for chunk in range(1, MAX_VALUE_PASSES + 1):
        assert {after[k] for k in _keys_of(found, chunk)} == {cov.INDEXED}, chunk
    assert {after[k] for k in _keys_of(found, 0)} == {cov.NOT_FETCHED}


@pytest.mark.asyncio
async def test_a_pass_over_an_incomplete_sync_writes_values_but_promotes_nothing() -> None:
    config, kit, graph = _Config(), _kit(), _world()
    found = await _baseline(config, kit, _site(CHUNK_SIZE + 3))
    out = await vps.run_values_passes(_store(graph), config, ORG, CONNECTOR, found.definitions, _fetcher(), complete=False,
                                      log=LOG)
    assert out.finished == [2] and out.promoted == 0
    assert json.loads(graph.nodes["r0"][VALUES_AS_OF]) == {"2": 9, "g2": 0}
    state = await cov.CoverageStore(config).load(ORG, CONNECTOR)
    assert {state[k] for k in _keys_of(found, 2)} == {cov.BUILDING}


@pytest.mark.asyncio
async def test_an_outage_mid_pass_is_logged_once_and_never_read_as_no_values(caplog: pytest.LogCaptureFixture) -> None:
    config, kit = _Config(), _kit()
    found = await _baseline(config, kit, _site(CHUNK_SIZE * 2 + 3))
    out = await vps.run_values_passes(_store(_world()), config, ORG, CONNECTOR, found.definitions,
                                      _fetcher(fail_on=(3, 100)), complete=True, log=LOG)
    assert out.finished == [2] and out.unfinished == [3]
    state = await cov.CoverageStore(config).load(ORG, CONNECTOR)
    assert {state[k] for k in _keys_of(found, 2)} == {cov.INDEXED}, "the chunk that finished is promoted"
    assert {state[k] for k in _keys_of(found, 3)} == {cov.BUILDING}, "the chunk the outage cut short is not"
    fields = failure_line(caplog.records, "values_pass.failed", "unavailable", logging.WARNING,
                          "alice@example.com", "PROJ-7", handler="run_values_passes")
    assert (fields["connector_id"], fields["chunk"]) == (CONNECTOR, 3)


@pytest.mark.asyncio
async def test_a_stop_mid_pass_cancels_it_and_promotes_nothing() -> None:
    config, kit, graph = _Config(), _kit(), _world()
    found = await _baseline(config, kit, _site(CHUNK_SIZE + 3))
    gate, started = asyncio.Event(), asyncio.Event()
    task = asyncio.create_task(vps.run_values_passes(_store(graph), config, ORG, CONNECTOR, found.definitions,
                                                     _fetcher(gate=gate, started=started), complete=True, log=LOG))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    state = await cov.CoverageStore(config).load(ORG, CONNECTOR)
    assert {state[k] for k in _keys_of(found, 2)} == {cov.BUILDING}
    assert VALUES_AS_OF not in graph.nodes["r0"]


@pytest.mark.asyncio
async def test_a_spent_points_budget_leaves_the_chunk_unfinished(caplog: pytest.LogCaptureFixture) -> None:
    config, kit, calls = _Config(), _kit(), []
    found = await _baseline(config, kit, _site(CHUNK_SIZE + 3))
    # The first page costs 101 points; the second could cost 101 more, past 150, so it is never asked for.
    out = await vps.run_values_passes(_store(_world()), config, ORG, CONNECTOR, found.definitions, _fetcher(calls=calls),
                                      complete=True, log=LOG, max_points=150)
    assert (out.finished, out.unfinished, out.api_calls, out.points, out.promoted) == ([], [2], 1, 101, 0)
    assert len(calls) == 1
    line = logged_line(caplog.records, logging.WARNING, "values_pass.budget_spent")
    assert (line.api_calls, line.points) == (1, 101)
    state = await cov.CoverageStore(config).load(ORG, CONNECTOR)
    assert {state[k] for k in _keys_of(found, 2)} == {cov.BUILDING}


def test_the_default_budget_is_a_small_share_of_jiras_hourly_points_pool() -> None:
    # Jira Cloud's global app pool: 65,000 points an hour for every tenant of the app together
    # (https://developer.atlassian.com/cloud/jira/platform/rate-limiting/).
    assert vps.MAX_VALUE_PASS_POINTS <= 65_000 // 10


@pytest.mark.asyncio
async def test_a_refused_call_stops_the_passes_unfinished_and_promotes_nothing(
        caplog: pytest.LogCaptureFixture) -> None:
    config, kit, graph, calls = _Config(), _kit(), _world(), []
    found = await _baseline(config, kit, _site(CHUNK_SIZE * 2 + 3))
    out = await vps.run_values_passes(_store(graph), config, ORG, CONNECTOR, found.definitions,
                                      _fetcher(calls=calls, stop_on=(2, 100, "quota", False)), complete=True, log=LOG)
    assert (out.finished, out.unfinished, out.stopped, out.promoted) == ([], [2], "quota", 0)
    assert [c[:2] for c in calls] == [(2, 0), (2, 100)], "never retried, and chunk 3 is not started"
    line = logged_line(caplog.records, logging.WARNING, "values_pass.stopped")
    assert (line.connector_id, line.chunk, line.signal) == (CONNECTOR, 2, "quota")
    state = await cov.CoverageStore(config).load(ORG, CONNECTOR)
    assert {state[k] for k in _keys_of(found, 2) | _keys_of(found, 3)} == {cov.BUILDING}


@pytest.mark.asyncio
async def test_a_quota_running_low_writes_the_page_in_hand_then_stops_before_the_next_call() -> None:
    config, kit, graph, calls = _Config(), _kit(), _world(), []
    found = await _baseline(config, kit, _site(CHUNK_SIZE + 3))
    out = await vps.run_values_passes(_store(graph), config, ORG, CONNECTOR, found.definitions,
                                      _fetcher(calls=calls, stop_on=(2, 0, "quota_low", True)), complete=True, log=LOG)
    assert (out.finished, out.unfinished, out.stopped, out.api_calls) == ([], [2], "quota_low", 1)
    assert len(calls) == 1
    assert json.loads(graph.nodes["r0"][VALUES_AS_OF]) == {"2": 9, "g2": 0}, "the page already paid for is written"
    assert VALUES_AS_OF not in graph.nodes["r100"]
    state = await cov.CoverageStore(config).load(ORG, CONNECTOR)
    assert {state[k] for k in _keys_of(found, 2)} == {cov.BUILDING}


@pytest.mark.asyncio
async def test_a_quota_running_low_on_a_chunks_last_page_leaves_it_unfinished() -> None:
    # No call follows the last page to see the stop: the runner must, or the chunk would finish and promote.
    config, kit, graph = _Config(), _kit(), _world(100)
    found = await _baseline(config, kit, _site(CHUNK_SIZE + 3))
    out = await vps.run_values_passes(_store(graph), config, ORG, CONNECTOR, found.definitions,
                                      _fetcher(records=100, stop_on=(2, 0, "quota_low", True)), complete=True, log=LOG)
    assert (out.finished, out.unfinished, out.stopped, out.promoted) == ([], [2], "quota_low", 0)
    assert json.loads(graph.nodes["r99"][VALUES_AS_OF]) == {"2": 9, "g2": 0}, "the page already paid for is written"
    state = await cov.CoverageStore(config).load(ORG, CONNECTOR)
    assert {state[k] for k in _keys_of(found, 2)} == {cov.BUILDING}


@pytest.mark.asyncio
async def test_a_page_that_could_not_read_some_records_writes_the_rest_and_leaves_its_chunk_unfinished() -> None:
    config, kit, graph = _Config(), _kit(), _world()
    found = await _baseline(config, kit, _site(CHUNK_SIZE * 2 + 3))
    out = await vps.run_values_passes(_store(graph), config, ORG, CONNECTOR, found.definitions,
                                      _fetcher(unread_on=(2, 0)), complete=True, log=LOG)
    assert (out.finished, out.unfinished) == ([3], [2]), "a later chunk still runs"
    assert json.loads(graph.nodes["r0"][VALUES_AS_OF]) == {"2": 9, "g2": 0, "3": 9, "g3": 0}, "the page's reads are written"
    state = await cov.CoverageStore(config).load(ORG, CONNECTOR)
    assert {state[k] for k in _keys_of(found, 2)} == {cov.BUILDING}
    assert {state[k] for k in _keys_of(found, 3)} == {cov.INDEXED}


@pytest.mark.asyncio
async def test_a_budget_refusal_a_fetcher_caught_on_a_chunks_last_page_leaves_it_unfinished() -> None:
    config, kit = _Config(), _kit()
    found = await _baseline(config, kit, _site(CHUNK_SIZE + 3))

    def fetcher(chunk: int, defs: list, budget: vps.PassBudget) -> vps.FetchPage:
        async def fetch(_: str | None) -> tuple[list[ChunkRead], None]:
            budget.charge(2)
            with contextlib.suppress(vps.PassBudgetSpent):
                budget.before_call(budget.points)
            return [ChunkRead("r0", {d.key: 1 for d in defs}, 9, 0)], None
        return fetch

    graph = _world()
    out = await vps.run_values_passes(_store(graph), config, ORG, CONNECTOR, found.definitions, fetcher, complete=True,
                                      log=LOG)
    assert (out.finished, out.unfinished, out.promoted) == ([], [2], 0)
    assert json.loads(graph.nodes["r0"][VALUES_AS_OF]) == {"2": 9, "g2": 0}, "the page's reads are written"


@pytest.mark.asyncio
async def test_a_coverage_store_outage_after_the_pass_is_logged_and_promotes_nothing(
        caplog: pytest.LogCaptureFixture) -> None:
    config, kit = _Config(), _kit()
    found = await _baseline(config, kit, _site(CHUNK_SIZE + 3))
    config.down = True
    out = await vps.run_values_passes(_store(_world()), config, ORG, CONNECTOR, found.definitions, _fetcher(), complete=True,
                                      log=LOG)
    assert out.finished == [2] and out.promoted == 0
    failure_line(caplog.records, "values_pass.coverage_failed", "unavailable", logging.WARNING, "10.0.0.9",
                 handler="_promote")
    config.down = False
    state = await cov.CoverageStore(config).load(ORG, CONNECTOR)
    assert {state[k] for k in _keys_of(found, 2)} == {cov.BUILDING}


@pytest.mark.asyncio
async def test_a_connector_with_one_chunk_runs_no_pass() -> None:
    config, kit, calls = _Config(), _kit(), []
    found = await _baseline(config, kit, _site(10))
    out = await vps.run_values_passes(_store(_world()), config, ORG, CONNECTOR, found.definitions, _fetcher(calls=calls),
                                      complete=True, log=LOG)
    assert (out.finished, out.api_calls, calls) == ([], 0, [])


@pytest.mark.asyncio
async def test_a_later_chunks_indexed_keys_stay_indexed_through_the_next_syncs_chunk_one_pass() -> None:
    # The next sync stamps chunk 1 only: chunk 2's stamps still say which records hold its current values.
    config, kit = _Config(), _kit()
    fields = _site(CHUNK_SIZE + 3)
    found = await _baseline(config, kit, fields)
    await vps.run_values_passes(_store(_world()), config, ORG, CONNECTOR, found.definitions, _fetcher(), complete=True, log=LOG)
    again = kit.definitions(fields, stored_chunks=_placed(found))
    for complete in (False, True):
        await kit.record_coverage(config, ORG, again.definitions, again.fetched.values(), complete=complete, log=LOG,
                                  carried=again.carried)
        state = await cov.CoverageStore(config).load(ORG, CONNECTOR)
        assert {state[k] for k in _keys_of(found, 2)} == {cov.INDEXED}, complete


@pytest.mark.asyncio
async def test_a_key_new_to_a_finished_later_chunk_is_building_until_its_pass_reads_it() -> None:
    config, kit = _Config(), _kit()
    fields = _site(CHUNK_SIZE + 3)
    found = await _baseline(config, kit, fields)
    await vps.run_values_passes(_store(_world()), config, ORG, CONNECTOR, found.definitions, _fetcher(), complete=True, log=LOG)
    again = kit.definitions([*fields, _field(9_999)], stored_chunks=_placed(found))
    newcomer = f"{CONNECTOR}/9999"
    assert next(d for d in again.definitions if d.key == newcomer).values_chunk == 2
    await kit.record_coverage(config, ORG, again.definitions, again.fetched.values(), complete=True, log=LOG,
                              carried=again.carried)
    state = await cov.CoverageStore(config).load(ORG, CONNECTOR)
    assert state[newcomer] == cov.BUILDING
    assert {state[k] for k in _keys_of(found, 2)} == {cov.INDEXED}
    await vps.run_values_passes(_store(_world()), config, ORG, CONNECTOR, again.definitions, _fetcher(), complete=True, log=LOG)
    assert (await cov.CoverageStore(config).load(ORG, CONNECTOR))[newcomer] == cov.INDEXED


@pytest.mark.asyncio
async def test_a_key_placed_in_a_later_chunk_by_this_pass_does_not_keep_the_indexed_it_had_in_chunk_one() -> None:
    # A scope stored before chunks were stored has none: a field added ahead in the same sync places the last field
    # of the old window in chunk 2. Its records were read with chunk 1, never with chunk 2: it is building.
    config, kit = _Config(), _kit()
    fields = _site(CHUNK_SIZE)
    await _baseline(config, kit, fields)
    again = kit.definitions([_field(1), *fields], stored_chunks={})
    last = f"{CONNECTOR}/{1_000 + CHUNK_SIZE - 1}"
    assert next(d for d in again.definitions if d.key == last).values_chunk == 2 and last not in again.carried
    await kit.record_coverage(config, ORG, again.definitions, again.fetched.values(), complete=True, log=LOG,
                              carried=again.carried)
    assert (await cov.CoverageStore(config).load(ORG, CONNECTOR))[last] == cov.BUILDING


@pytest.mark.asyncio
async def test_a_sync_stopped_after_the_placement_is_saved_never_lets_a_moved_key_keep_its_old_indexed() -> None:
    config, kit = InMemoryConfigService(), _kit()
    fields = _site(CHUNK_SIZE)
    # A scope saved before chunks were stored, every key indexed in chunk 1.
    legacy = [replace(d, values_chunk=0) for d in kit.definitions(fields).definitions]
    await GenerationalCatalogStore(config).save_scope(ORG, CONNECTOR, legacy)  # type: ignore[arg-type]
    await cov.CoverageStore(config).update(ORG, CONNECTOR,  # type: ignore[arg-type]
                                           lambda _: dict.fromkeys((d.key for d in legacy), cov.INDEXED))
    last = f"{CONNECTOR}/{1_000 + CHUNK_SIZE - 1}"
    # A field added ahead places the old window's last key in chunk 2; the sync stops before it records coverage.
    moved = await kit.register(config, ORG, [_field(1), *fields])  # type: ignore[arg-type]
    assert next(d for d in moved.definitions if d.key == last).values_chunk == 2
    again = await kit.register(config, ORG, [_field(1), *fields])  # type: ignore[arg-type]
    assert last in again.carried
    await kit.record_coverage(config, ORG, again.definitions, again.fetched.values(),  # type: ignore[arg-type]
                              complete=True, log=LOG, carried=again.carried)
    assert (await cov.CoverageStore(config).load(ORG, CONNECTOR))[last] == cov.BUILDING  # type: ignore[arg-type]


def test_a_budget_refused_once_refuses_every_later_call() -> None:
    # A fetcher may catch the refusal to return the reads in hand; the next page must still not be asked for.
    budget = vps.PassBudget(10)
    budget.charge(9)
    with pytest.raises(vps.PassBudgetSpent):
        budget.before_call(5)
    with pytest.raises(vps.PassBudgetSpent):
        budget.before_call(1)


@pytest.mark.asyncio
async def test_every_unfinished_chunk_is_kept_and_logged(caplog: pytest.LogCaptureFixture) -> None:
    config, kit = _Config(), _kit()
    found = await _baseline(config, kit, _site(CHUNK_SIZE * 3 + 3))
    with caplog.at_level(logging.DEBUG):
        out = await vps.run_values_passes(_store(_world()), config, ORG, CONNECTOR, found.definitions,
                                          _fetcher(unread_on=(2, 0), fail_on=(3, 0)), complete=True, log=LOG)
    assert (out.finished, out.unfinished, out.promoted) == ([], [2, 3], 0)
    assert logged_line(caplog.records, logging.INFO, "values_pass.run.end").unfinished == "2,3"


@pytest.mark.asyncio
async def test_a_coverage_store_down_still_saves_the_definitions_without_the_new_placement() -> None:
    config, kit = InMemoryConfigService(), _kit()
    fields = _site(CHUNK_SIZE)
    await kit.register(config, ORG, fields)  # type: ignore[arg-type]

    async def down(*_: Any, **__: Any) -> None:  # noqa: ANN401
        raise ConnectionError("coverage store down")

    added = [*fields, *(_field(n) for n in range(5_000, 5_003))]
    with patch.object(cov.CoverageStore, "update", down):
        found = await kit.register(config, ORG, added)  # type: ignore[arg-type]
    assert len(found.definitions) == CHUNK_SIZE + 3, "discovery never waits on the coverage store"
    saved = await GenerationalCatalogStore(config).stored_chunks(ORG, CONNECTOR)  # type: ignore[arg-type]
    assert len(saved) == CHUNK_SIZE, "the new keys are saved without a later-chunk placement"
    assert set(saved.values()) == {1}
    again = await kit.register(config, ORG, added)  # type: ignore[arg-type]
    assert {d.values_chunk for d in again.definitions} == {1, 2}, "the next run places them"


class _KeepsRemoved(FakeTicketsSource):
    deprecates_removed = True


async def _indexed_scope(config: InMemoryConfigService, kit: AttributeKit, fields: list[dict[str, Any]]) -> Any:  # noqa: ANN401
    found = await kit.register(config, ORG, fields)  # type: ignore[arg-type]
    await kit.record_coverage(config, ORG, found.definitions, found.fetched.values(),  # type: ignore[arg-type]
                              complete=True, log=LOG)
    return found


async def _state(config: InMemoryConfigService, key: str) -> str | None:
    return (await cov.CoverageStore(config).load_stored(ORG, CONNECTOR)).get(key)  # type: ignore[arg-type]


@pytest.mark.asyncio
@pytest.mark.parametrize("source", [FakeTicketsSource, _KeepsRemoved], ids=["drops", "deprecates"])
async def test_a_removed_key_loses_indexed_before_the_scope_is_saved(source: type[FakeTicketsSource]) -> None:
    # The sync stops after the definitions pass, before it records coverage: the coverage the next run reads must
    # not say the key's values are current, since the records this run read were read without it.
    config, kit = InMemoryConfigService(), AttributeKit(source(), CONNECTOR, "FAKE")
    fields = _site(5)
    await _indexed_scope(config, kit, fields)
    gone = f"{CONNECTOR}/1002"
    assert await _state(config, gone) == cov.INDEXED
    await kit.register(config, ORG, [f for f in fields if f["id"] != 1_002])  # type: ignore[arg-type]
    assert await _state(config, gone) == cov.BUILDING
    assert await _state(config, f"{CONNECTOR}/1001") == cov.INDEXED, "only the removed key is demoted"


def _without(*field_ids: str) -> Any:  # noqa: ANN401
    def within(fetched: dict[str, Any]) -> dict[str, Any]:
        return {fid: d for fid, d in fetched.items() if fid not in field_ids}
    return within


@pytest.mark.asyncio
async def test_a_key_the_caller_cannot_select_loses_indexed_before_the_scope_is_saved() -> None:
    # The record writes that follow replace each record's map without the key: should the sync stop before it records
    # coverage, the next run must not read the key's values as current.
    config, kit = InMemoryConfigService(), AttributeKit(FakeTicketsSource(), CONNECTOR, "FAKE")
    fields = _site(5)
    await _indexed_scope(config, kit, fields)
    cut = f"{CONNECTOR}/1002"
    found = await kit.register(config, ORG, fields, fetch_within=_without("1002"))  # type: ignore[arg-type]
    assert "1002" not in found.fetched and found.cut == 1 and not found.values_deferred
    assert await _state(config, cut) == cov.BUILDING
    assert await _state(config, f"{CONNECTOR}/1001") == cov.INDEXED, "only the key left out is demoted"


@pytest.mark.asyncio
async def test_a_failed_demotion_of_a_key_the_caller_cannot_select_fetches_nothing(caplog: pytest.LogCaptureFixture) -> None:
    # A write of the other keys would replace each record's map without this one while it still reads indexed, so no
    # key is fetched: the record writes then keep every stored value until a demotion lands.
    config, kit = InMemoryConfigService(), AttributeKit(FakeTicketsSource(), CONNECTOR, "FAKE")
    fields = _site(5)
    await _indexed_scope(config, kit, fields)

    async def down(*_: Any, **__: Any) -> None:  # noqa: ANN401
        raise ConnectionError("coverage store down")

    with patch.object(cov.CoverageStore, "update", down), caplog.at_level(logging.WARNING):
        found = await kit.register(config, ORG, fields, fetch_within=_without("1002"))  # type: ignore[arg-type]
    deferred = failure_line(caplog.records, "attributes.adapter.placement_deferred", "unavailable", logging.WARNING)
    assert deferred["cut"] == 1
    assert found.fetched == {} and found.values_deferred, "an empty map alone would read as a source with no field"
    assert await _state(config, f"{CONNECTOR}/1002") == cov.INDEXED
    assert {d.values_chunk for d in found.definitions} == {1}, "the placement is still saved"


@pytest.mark.asyncio
async def test_a_removed_key_that_returns_to_chunk_one_is_building_until_a_full_pass(caplog: pytest.LogCaptureFixture) -> None:
    # The removal's demotion failed, so the key was saved deprecated with no chunk but still reads indexed; back in
    # chunk 1 it is not carried, and an incremental pass must not keep that indexed.
    config, kit = InMemoryConfigService(), AttributeKit(_KeepsRemoved(), CONNECTOR, "FAKE")
    fields = _site(5)
    await _indexed_scope(config, kit, fields)
    back = f"{CONNECTOR}/1002"

    async def down(*_: Any, **__: Any) -> None:  # noqa: ANN401
        raise ConnectionError("coverage store down")

    with patch.object(cov.CoverageStore, "update", down), caplog.at_level(logging.WARNING):
        found = await kit.register(config, ORG, [f for f in fields if f["id"] != 1_002])  # type: ignore[arg-type]
    deferred = failure_line(caplog.records, "attributes.adapter.placement_deferred", "unavailable", logging.WARNING)
    assert (deferred["keys"], deferred["removed"]) == (0, 1)
    assert found.fetched and not found.values_deferred, "with no key cut, the keys still fetched are read"
    assert await _state(config, back) == cov.INDEXED
    with patch.object(cov.CoverageStore, "update", down):
        unplaced = await kit.register(config, ORG, fields)  # type: ignore[arg-type]
    assert "1002" not in unplaced.fetched, "back with its demotion failed, no list call reads it"
    assert next(d for d in unplaced.definitions if d.key == back).values_chunk == 0
    returned = await kit.register(config, ORG, fields)  # type: ignore[arg-type]
    assert next(d for d in returned.definitions if d.key == back).values_chunk == 1
    assert await _state(config, back) == cov.BUILDING
    await kit.record_coverage(config, ORG, returned.definitions, returned.fetched.values(),  # type: ignore[arg-type]
                              complete=False, log=LOG, carried=returned.carried)
    assert await _state(config, back) == cov.BUILDING
    await kit.record_coverage(config, ORG, returned.definitions, returned.fetched.values(),  # type: ignore[arg-type]
                              complete=True, log=LOG, carried=returned.carried)
    assert await _state(config, back) == cov.INDEXED


@pytest.mark.asyncio
async def test_a_key_left_with_no_chunk_by_a_failed_demotion_is_restricted_until_a_demotion_lands() -> None:
    # Back with its demotion failed, the key still reads indexed and is answered from chunk 1, where a later chunk-1
    # write keeps its old value under a fresh stamp: until a demotion lands, no reader may be shown that value.
    config, kit = InMemoryConfigService(), AttributeKit(_KeepsRemoved(), CONNECTOR, "FAKE")
    fields = _site(CHUNK_SIZE)
    baseline = await _indexed_scope(config, kit, fields)
    # ``new`` lands past a full chunk 1: placed, and with no chunk of its own while its demotion is deferred.
    back, new = f"{CONNECTOR}/1002", f"{CONNECTOR}/9000"
    source_visibility = next(d for d in baseline.definitions if d.key == back).visibility
    assert source_visibility is not Visibility.RESTRICTED

    async def down(*_: Any, **__: Any) -> None:  # noqa: ANN401
        raise ConnectionError("coverage store down")

    with patch.object(cov.CoverageStore, "update", down):
        await kit.register(config, ORG, [f for f in fields if f["id"] != 1_002])  # type: ignore[arg-type]
        unplaced = await kit.register(config, ORG, [*fields, _field(9_000)])  # type: ignore[arg-type]
    assert await _state(config, back) == cov.INDEXED
    saved = {d.key: d for d in await GenerationalCatalogStore(config).load_scope(ORG, CONNECTOR)}  # type: ignore[arg-type]
    for key in (back, new):
        assert next(d for d in unplaced.definitions if d.key == key).visibility is Visibility.RESTRICTED
        assert (saved[key].values_chunk, saved[key].visibility) == (0, Visibility.RESTRICTED)
    assert saved[f"{CONNECTOR}/1001"].visibility is source_visibility, "a key whose placement held keeps its visibility"
    returned = await kit.register(config, ORG, [*fields, _field(9_000)])  # type: ignore[arg-type]
    assert await _state(config, back) == cov.BUILDING
    saved = {d.key: d for d in await GenerationalCatalogStore(config).load_scope(ORG, CONNECTOR)}  # type: ignore[arg-type]
    assert next(d for d in returned.definitions if d.key == back).visibility is source_visibility
    assert (saved[back].values_chunk, saved[back].visibility) == (1, source_visibility)
    assert (saved[new].values_chunk, saved[new].visibility) == (2, source_visibility)


@pytest.mark.asyncio
async def test_an_unconfirmed_scope_is_restricted_with_every_key_and_chunk_kept() -> None:
    config, kit = InMemoryConfigService(), _kit()
    found = await kit.register(config, ORG, _site(CHUNK_SIZE + 3))  # type: ignore[arg-type]
    opened = sum(1 for d in found.definitions if not d.fails_closed)
    assert opened
    started = await kit.scope_generation(config, ORG)  # type: ignore[arg-type]
    assert await kit.restrict_stored(config, ORG, only_over=started) == opened  # type: ignore[arg-type]
    stored = await GenerationalCatalogStore(config).load_scope(ORG, CONNECTOR)  # type: ignore[arg-type]
    assert {d.key: d.values_chunk for d in stored} == _placed(found)
    assert all(d.fails_closed for d in stored)
    now = await kit.scope_generation(config, ORG)  # type: ignore[arg-type]
    assert await kit.restrict_stored(config, ORG, only_over=now) == 0  # type: ignore[arg-type]
    again = await kit.register(config, ORG, _site(CHUNK_SIZE + 3))  # type: ignore[arg-type]
    assert sum(1 for d in again.definitions if not d.fails_closed) == opened, "a pass that finishes opens them again"


# A run that lost its lease restricts in its finally, and the run that took over may have saved the scope before that
# restriction read it, or while it saves. Only the generation the departing run started over may be restricted.

def _successor(config: InMemoryConfigService, scope: str = CONNECTOR) -> Any:  # noqa: ANN401
    return AttributeKit(FakeTicketsSource(), scope, "FAKE").register(config, ORG, _site(3, start=7_000))  # type: ignore[arg-type]


async def _successor_saves_during_the_restrict_save(config: InMemoryConfigService, kit: AttributeKit,
                                                    started: str, scope: str = CONNECTOR) -> int:
    real = GenerationalCatalogStore._write_pages
    fired = False

    async def then_successor_saves(store: GenerationalCatalogStore, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        nonlocal fired
        if not fired:
            fired = True
            await _successor(config, scope)
        await real(store, *args, **kwargs)

    with patch.object(GenerationalCatalogStore, "_write_pages", then_successor_saves):
        return await kit.restrict_stored(config, ORG, only_over=started)  # type: ignore[arg-type]


async def _successors_scope(config: InMemoryConfigService, scope: str = CONNECTOR) -> None:
    stored = await GenerationalCatalogStore(config).load_scopes(ORG, [scope])  # type: ignore[arg-type]
    assert sorted(d.key for d in stored) == [f"{scope}/{n}" for n in range(7_000, 7_003)]
    assert all(not d.fails_closed for d in stored), "the successor's definitions keep the visibility it saved"


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["before_the_read", "during_the_save"])
async def test_a_restrict_never_replaces_a_scope_a_successor_saved(when: str, caplog: pytest.LogCaptureFixture) -> None:
    config, kit = InMemoryConfigService(), _kit()
    await kit.register(config, ORG, _site(3))  # type: ignore[arg-type]
    started = await kit.scope_generation(config, ORG)  # type: ignore[arg-type]
    with caplog.at_level(logging.INFO, logger="app.connectors.core.attributes.kit"):
        if when == "before_the_read":
            await _successor(config)
            assert await kit.restrict_stored(config, ORG, only_over=started) == 0  # type: ignore[arg-type]
        else:
            assert await _successor_saves_during_the_restrict_save(config, kit, started) == 0
    await _successors_scope(config)
    logged_line(caplog.records, logging.INFO, "attributes.adapter.restrict_superseded")


# Readers fall back to v1 for a scope no v2 save wrote: restricting only v2 would leave those rows open.

@pytest.mark.asyncio
async def test_a_scope_only_v1_holds_is_restricted_where_readers_read_it() -> None:
    config, kit = InMemoryConfigService(), AttributeKit(FakeTicketsSource(), V1_SCOPE, "JIRA")
    await v1_build(config).save_scope(ORG, V1_SCOPE, frozen_defs("a", "b"))
    store = GenerationalCatalogStore(config)  # type: ignore[arg-type]
    assert all(not d.fails_closed for d in await store.load_scopes(ORG, [V1_SCOPE]))
    started = await kit.scope_generation(config, ORG)  # type: ignore[arg-type]
    assert started == NO_GENERATION
    assert await kit.restrict_stored(config, ORG, only_over=started) == 2  # type: ignore[arg-type]
    for read in (await store.load_scopes(ORG, [V1_SCOPE]), (await store.load_by_scope(ORG)).definitions()):
        assert sorted(d.key for d in read) == [f"{V1_SCOPE}/a", f"{V1_SCOPE}/b"]
        assert all(d.fails_closed for d in read)


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["before_the_read", "during_the_save"])
async def test_a_v1_restrict_never_replaces_a_first_v2_save(when: str) -> None:
    config, kit = InMemoryConfigService(), AttributeKit(FakeTicketsSource(), V1_SCOPE, "JIRA")
    await v1_build(config).save_scope(ORG, V1_SCOPE, frozen_defs("a", "b"))
    started = await kit.scope_generation(config, ORG)  # type: ignore[arg-type]
    if when == "before_the_read":
        await _successor(config, V1_SCOPE)
        assert await kit.restrict_stored(config, ORG, only_over=started) == 0  # type: ignore[arg-type]
    else:
        assert await _successor_saves_during_the_restrict_save(config, kit, started, V1_SCOPE) == 0
    await _successors_scope(config, V1_SCOPE)


@pytest.mark.asyncio
async def test_a_save_over_a_generation_the_scope_moved_past_is_refused() -> None:
    config = InMemoryConfigService()
    store = GenerationalCatalogStore(config)  # type: ignore[arg-type]
    await _kit().register(config, ORG, _site(2))  # type: ignore[arg-type]
    read, generation = await store.load_scope_generation(ORG, CONNECTOR)
    await _kit().register(config, ORG, _site(2, start=7_000))  # type: ignore[arg-type]
    with pytest.raises(CatalogScopeMoved):
        await store.save_scope(ORG, CONNECTOR, read, only_over=generation)
    current, now = await store.load_scope_generation(ORG, CONNECTOR)
    assert await store.save_scope(ORG, CONNECTOR, current[:1], only_over=now) == await store.generation(ORG, CONNECTOR)
    assert [d.key for d in await store.load_scope(ORG, CONNECTOR)] == [current[0].key]


@pytest.mark.asyncio
async def test_a_save_reports_the_generation_it_published_before_what_follows_the_swap_fails() -> None:
    config = InMemoryConfigService()
    store = GenerationalCatalogStore(config)  # type: ignore[arg-type]
    await _kit().register(config, ORG, _site(2))  # type: ignore[arg-type]
    published: list[str] = []
    with patch.object(GenerationalCatalogStore, "collect", side_effect=ConnectionError("collect down")), \
            pytest.raises(ConnectionError):
        await store.save_scope(ORG, CONNECTOR, (await store.load_scope(ORG, CONNECTOR))[:1],
                               on_published=published.append)
    assert published == [await store.generation(ORG, CONNECTOR)]


# A store call can run in a worker thread that a cancel does not stop: a stopping run drains it, never abandons it.

@pytest.mark.asyncio
async def test_a_cleanup_write_in_a_worker_thread_is_drained_through_repeated_cancels() -> None:
    entered, release, wrote = threading.Event(), threading.Event(), threading.Event()

    def write() -> str:
        entered.set()
        release.wait(5)
        wrote.set()
        return "written"

    with deferred_cancels() as deferred:
        run = asyncio.ensure_future(kit_module.finish_despite_cancel(asyncio.to_thread(write)))
        assert await asyncio.to_thread(entered.wait, 5)
        for _ in range(3):
            await cancel_and_wait(run, deferred)
            assert not run.done() and not wrote.is_set()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(run, timeout=5)
    assert wrote.is_set(), "the run ended only after its write did"


@pytest.mark.asyncio
async def test_a_healthy_coverage_store_saves_the_new_placement() -> None:
    config, kit = InMemoryConfigService(), _kit()
    fields = _site(CHUNK_SIZE)
    await kit.register(config, ORG, fields)  # type: ignore[arg-type]
    await kit.register(config, ORG, [*fields, *(_field(n) for n in range(5_000, 5_003))])  # type: ignore[arg-type]
    saved = await GenerationalCatalogStore(config).stored_chunks(ORG, CONNECTOR)  # type: ignore[arg-type]
    assert sorted(set(saved.values())) == [1, 2] and len(saved) == CHUNK_SIZE + 3


def test_one_sites_syncs_share_its_points_for_the_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    # Jira's quota is the site's for the hour: two syncs of one site must not each spend a full budget.
    monkeypatch.setattr(vps.SiteLedger, "_ledgers", {})
    clock = [7_200.0]
    monkeypatch.setattr(vps.time, "time", lambda: clock[0])
    first = vps.PassBudget(300, vps.SiteLedger.of("https://a.atlassian.net"))
    second = vps.PassBudget(300, vps.SiteLedger.of("https://a.atlassian.net"))
    other = vps.PassBudget(300, vps.SiteLedger.of("https://b.atlassian.net"))
    first.before_call(101)
    first.charge(250)
    with pytest.raises(vps.PassBudgetSpent):
        second.before_call(101)
    other.before_call(101)
    clock[0] += 3_600  # a new hour resets the site's points for the next sync; the refused one stays refused
    vps.PassBudget(300, vps.SiteLedger.of("https://a.atlassian.net")).before_call(101)
    with pytest.raises(vps.PassBudgetSpent):
        second.before_call(101)


def test_a_call_that_raised_is_counted_as_attempted_not_charged() -> None:
    budget = vps.PassBudget(100)
    budget.before_call(5)
    budget.attempt()
    assert (budget.attempts, budget.calls, budget.spent) == (1, 0, 0)


def test_the_lifecycle_lines_carry_ids_and_counts_only(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)

    async def run() -> None:
        config, kit = _Config(), _kit()
        found = await _baseline(config, kit, _site(CHUNK_SIZE + 3))
        await vps.run_values_passes(_store(_world()), config, ORG, CONNECTOR, found.definitions, _fetcher(), complete=True,
                                    log=LOG)

    asyncio.run(run())
    lines = [r for r in caplog.records if r.getMessage().startswith("values_pass.")]
    assert {r.getMessage() for r in lines} >= {"values_pass.run.start", "values_pass.chunk.end", "values_pass.pass.end",
                                              "values_pass.run.end"}
    assert_text_free(lines, "Field 1500", f"{CONNECTOR}/1500")
