"""The type generation floor: a bound on every stamp a scope's records hold, kept beside the records, so a catalog
pointer lost from the config store never brings back a number the records still hold, nor turns the guard off.

The real-store runs of the sync point under it are in ``tests/integration/graph_db/type_gen_floor_contract.py``.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from typing import Any

import pytest

from app.connectors.core.attributes.type_gen_floor import (
    FLOOR_KEY,
    SyncPointTypeGenFloor,
    TypeGenFloorConflict,
)
from app.modules.attributes import catalog_store as cs
from app.modules.attributes import values_pass as vp
from app.modules.attributes.catalog_store import GenerationalCatalogStore
from app.modules.attributes.definition import AttributeDefinition, AttributeType, Visibility
from app.modules.record_index.projector import _moved_keys
from app.modules.retrieval.record_query import attributes as rq
from app.modules.retrieval.record_query.model import RecordQuery
from app.modules.retrieval.record_query.pushdown import pushdown
from tests.support.in_memory_config import InMemoryConfigService
from tests.support.log_capture import failure_line
from tests.support.type_gen_floor import InMemorySyncPoints
from tests.unit.modules.attributes.test_type_gen_guard import (
    CONN,
    NOW_S,
    ORG,
    _def,
    _graph_state,
    _index_unknown,
    _node,
)

YEAR_S = 365 * 86_400


class _Floor:
    """The floor as the graph store keeps it; ``log`` records the order of floor raises and pointer swaps."""

    def __init__(self, log: list[tuple[str, int]] | None = None) -> None:
        self.value: int | None = None
        self.log = log if log is not None else []
        self.down = False

    async def read(self) -> int | None:
        if self.down:
            raise ConnectionError("graph store down")
        return self.value

    async def raise_to(self, count: int) -> None:
        if self.down:
            raise ConnectionError("graph store down")
        self.log.append(("floor", count))
        self.value = max(self.value or 0, count)


def _store(config: InMemoryConfigService, now_s: int = NOW_S) -> GenerationalCatalogStore:
    return GenerationalCatalogStore(config, clock=lambda: float(now_s))  # type: ignore[arg-type]


async def _save(store: GenerationalCatalogStore, floor: _Floor | None, *defs: AttributeDefinition,
                ) -> dict[str, AttributeDefinition]:
    await store.save_scope(ORG, CONN, list(defs), floor=floor)
    return {d.key: d for d in await store.load_scope(ORG, CONN)}


async def _wipe(config: InMemoryConfigService) -> None:
    """The config store loses the scope (a wiped KV store); the graph store keeps the records and the floor."""
    for key in await config.list_keys_in_directory(f"{cs.V2_ROOT}/{ORG}/"):
        await config.delete_config(key)


async def _retyped_then_lost(rebuild_s: int) -> tuple[int, int, dict[str, AttributeDefinition], _Floor]:
    """``points`` saved as text and then as a number in the same second, its records read under each count, the
    pointer lost, and the scope saved again as text at ``rebuild_s``: the text read's stamp, the number read's stamp,
    the rebuilt scope and the floor."""
    config, floor = InMemoryConfigService(), _Floor()
    store = _store(config)
    await _save(store, floor, _def("points", AttributeType.TEXT), _def("team"))
    text_gen = await store.type_gen(ORG, CONN)
    await _save(store, floor, _def("points", AttributeType.NUMBER), _def("team"))
    number_gen = await store.type_gen(ORG, CONN)
    await _wipe(config)
    rebuilt = await _save(_store(config, rebuild_s), floor, _def("points", AttributeType.TEXT), _def("team"))
    return text_gen, number_gen, rebuilt, floor


# ---- (i), (ii): the rebuilt count is above every stamp, whatever the clock says --------------------------------------


def test_i_a_scope_rebuilt_in_the_same_second_gives_every_key_a_number_above_every_stamp() -> None:
    text_gen, number_gen, rebuilt, floor = asyncio.run(_retyped_then_lost(NOW_S))
    assert number_gen == NOW_S + 1
    assert all(d.type_gen > number_gen for d in rebuilt.values()), rebuilt
    assert floor.value == max(d.type_gen for d in rebuilt.values())
    points = rebuilt[f"{CONN}/points"]
    # A record read under the number type, before the loss, holds a number the rebuilt text key must not take for text.
    node = _node({points.key: 3}, {"1": 100, "g1": number_gen})
    assert vp.connector_stale(node, points)
    assert _graph_state(node, points) == "unknown"
    # The same row under a filterable key (``team``), which the index lists as unknown too.
    team = rebuilt[f"{CONN}/team"]
    row = _node({team.key: "Low"}, {"1": 100, "g1": number_gen})
    assert _graph_state(row, team) == "unknown" and _index_unknown(row, team)


def test_ii_a_scope_rebuilt_after_the_clock_stepped_back_a_year_is_still_above_every_stamp() -> None:
    _, number_gen, rebuilt, _ = asyncio.run(_retyped_then_lost(NOW_S - YEAR_S))
    assert all(d.type_gen > number_gen for d in rebuilt.values()), rebuilt


def test_every_key_takes_the_new_number_not_only_the_retyped_one() -> None:
    _, number_gen, rebuilt, _ = asyncio.run(_retyped_then_lost(NOW_S))
    team = rebuilt[f"{CONN}/team"]
    assert team.type_gen == rebuilt[f"{CONN}/points"].type_gen > number_gen
    # ``team`` was never retyped, but its records were read under counts the lost pointer held: guard on, not off.
    assert vp.connector_stale(_node({team.key: "Low"}, {"1": 100, "g1": number_gen}), team)


# ---- (iii): the wider hole: a lost pointer no longer turns the guard off --------------------------------------------


def test_iii_a_text_value_retyped_and_lost_before_its_re_read_stays_unknown_and_survives_pushdown() -> None:
    async def run() -> tuple[int, AttributeDefinition]:
        config, floor = InMemoryConfigService(), _Floor()
        store = _store(config)
        await _save(store, floor, _def("points", AttributeType.TEXT))
        read_gen = await store.type_gen(ORG, CONN)
        await _save(store, floor, _def("points", AttributeType.NUMBER))
        await _wipe(config)
        rebuilt = await _save(_store(config, NOW_S + 60), floor, _def("points", AttributeType.NUMBER))
        return read_gen, rebuilt[f"{CONN}/points"]

    read_gen, points = asyncio.run(run())
    assert points.type_gen > 0, "a lost pointer left the key at 0: the guard is off"
    node = _node({points.key: "3"}, {"1": 100, "g1": read_gen})
    assert _graph_state(node, points) == "unknown" and _index_unknown(node, points)
    query = RecordQuery.model_validate({"where": [{"field": points.key, "from": 1}]})
    unguarded = replace(points, type_gen=0)
    assert pushdown(query, rq.AttributeBinding({points.key: unguarded}, frozenset({points.key}))).get("attributes")
    assert not pushdown(query, rq.AttributeBinding({points.key: points}, frozenset({points.key}))).get("attributes")


# ---- (iv): a writer that took its number before the loss and writes after the rebuild ------------------------------


def test_iv_a_writer_holding_the_old_number_writes_after_the_rebuild_and_reads_unknown() -> None:
    async def run() -> tuple[int, AttributeDefinition]:
        config, floor = InMemoryConfigService(), _Floor()
        store = _store(config)
        await _save(store, floor, _def("points", AttributeType.TEXT))
        await _save(store, floor, _def("points", AttributeType.NUMBER))
        taken = await store.type_gen(ORG, CONN)
        await _wipe(config)
        rebuilt = await _save(_store(config, NOW_S), floor, _def("points", AttributeType.NUMBER))
        return taken, rebuilt[f"{CONN}/points"]

    taken, points = asyncio.run(run())
    written = vp.merge_chunk(_node(None, None), 1, [points.key], {points.key: 3}, read_at=100, read_gen=taken)
    node = {**_node(None, None), **written}
    assert _graph_state(node, points) == "unknown" and _index_unknown(node, points)


# ---- (v): an outage is not "no floor" ------------------------------------------------------------------------------


@pytest.mark.parametrize("pointer", [False, True], ids=["first-save", "retype"])
def test_v_a_floor_the_store_did_not_serve_fails_the_save_and_publishes_nothing(pointer: bool) -> None:
    async def run() -> None:
        config, floor = InMemoryConfigService(), _Floor()
        store = _store(config)
        if pointer:
            await _save(store, floor, _def("points", AttributeType.TEXT))
        before = await store.generation(ORG, CONN)
        floor.down = True
        with pytest.raises(ConnectionError):
            await store.save_scope(ORG, CONN, [_def("points", AttributeType.NUMBER)], floor=floor)
        assert await store.generation(ORG, CONN) == before

    asyncio.run(run())


@pytest.mark.parametrize("older_build", [False, True], ids=["counted-pointer", "pointer-without-a-count"])
def test_a_save_that_keeps_the_count_is_published_though_the_floor_cannot_be_read(older_build: bool) -> None:
    """A field made staff-only must not stay open while the graph store is down: the restriction keeps the pointer's
    count, so it needs no floor. Over a pointer with no count the save would seed one, which needs the floor."""

    async def run() -> None:
        config, floor = InMemoryConfigService(), _Floor()
        store = _store(config)
        await _save(store, floor, _def("team"))
        if older_build:
            await _drop_count(config)
        count = await store.type_gen(ORG, CONN)
        floor.down = True
        restricted = [_def("team", visibility=Visibility.RESTRICTED)]
        if older_build:
            before = await store.generation(ORG, CONN)
            with pytest.raises(ConnectionError):
                await store.save_scope(ORG, CONN, restricted, floor=floor)
            assert await store.generation(ORG, CONN) == before
            return
        saved = await _save(store, floor, *restricted)
        assert saved[f"{CONN}/team"].visibility is Visibility.RESTRICTED
        assert await store.type_gen(ORG, CONN) == count == floor.value

    asyncio.run(run())


def test_an_unchanged_save_goes_on_while_the_floor_cannot_be_read(caplog: pytest.LogCaptureFixture) -> None:
    """A save over a counted pointer that changes nothing issues no number, so the floor decides nothing in it. Failing
    it would fail the connector's register and send it to restrict every field for a run whose fields did not change."""

    async def run() -> tuple[str, str, int, int | None]:
        config, floor = InMemoryConfigService(), _Floor()
        store = _store(config)
        await _save(store, floor, _def("team"))
        before = await store.generation(ORG, CONN)
        floor.down = True
        after = await store.save_scope(ORG, CONN, [_def("team")], floor=floor)
        floor.down = False
        return before, after, await store.type_gen(ORG, CONN), floor.value

    with caplog.at_level(logging.WARNING, logger=cs.logger.name):
        before, after, count, held = asyncio.run(run())
    assert after == before
    assert held == count == NOW_S
    failure_line(caplog.records, "attribute_catalog.type_gen_floor_unread", "unavailable", logging.WARNING,
                 "graph store down")


class _ReadOnlyFloor(_Floor):
    """A store that serves the floor's read and refuses its raise."""

    async def read(self) -> int | None:
        return self.value

    async def raise_to(self, count: int) -> None:
        if self.down:
            raise ConnectionError("graph store refused the write")
        await super().raise_to(count)


async def _same_count_save_over_a_read_only_floor(
    visibility: Visibility,
) -> tuple[InMemoryConfigService, GenerationalCatalogStore, _ReadOnlyFloor, str, int]:
    """A scope saved once, its floor then lost while the store serves the floor's read and refuses its raise, and a save
    of the same field at ``visibility``: the config, the store, the floor, the generation before and the count."""
    config, floor = InMemoryConfigService(), _ReadOnlyFloor()
    store = _store(config)
    await _save(store, floor, _def("team"))
    before, count = await store.generation(ORG, CONN), await store.type_gen(ORG, CONN)
    floor.value, floor.down = None, True
    await store.save_scope(ORG, CONN, [_def("team", visibility=visibility)], floor=floor)
    return config, store, floor, before, count


@pytest.mark.parametrize("visibility", [Visibility.RECORD, Visibility.RESTRICTED], ids=["unchanged", "restricted"])
def test_a_same_count_save_that_cannot_put_back_a_lost_floor_is_published_and_logged(
    visibility: Visibility, caplog: pytest.LogCaptureFixture,
) -> None:
    """It issues no number, so failing it would not close the gap, only keep a field made staff-only open (a
    restriction's only write is this save) or fail an unchanged run's register."""

    async def run() -> tuple[str, str, Visibility, int, int | None]:
        _, store, floor, before, count = await _same_count_save_over_a_read_only_floor(visibility)
        saved = {d.key: d for d in await store.load_scope(ORG, CONN)}
        return before, await store.generation(ORG, CONN), saved[f"{CONN}/team"].visibility, count, floor.value

    with caplog.at_level(logging.WARNING, logger=cs.logger.name):
        before, after, stored, count, held = asyncio.run(run())
    assert stored is visibility
    assert (after == before) is (visibility is Visibility.RECORD)
    assert held is None, "the store refused the raise"
    fields = failure_line(caplog.records, "attribute_catalog.type_gen_floor_unraised", "unavailable", logging.WARNING,
                          "graph store refused the write")
    assert (fields["target_org_id"], fields["scope"], fields["count"]) == (ORG, CONN, count)
    assert fields.get("held_floor") is None


@pytest.mark.parametrize("visibility", [Visibility.RECORD, Visibility.RESTRICTED], ids=["unchanged", "restricted"])
def test_the_next_save_the_store_serves_puts_back_a_floor_a_same_count_save_could_not(visibility: Visibility) -> None:
    async def run() -> tuple[int | None, int]:
        _, store, floor, _, count = await _same_count_save_over_a_read_only_floor(visibility)
        floor.down = False
        await store.save_scope(ORG, CONN, [_def("team", visibility=visibility)], floor=floor)
        return floor.value, count

    held, count = asyncio.run(run())
    assert held == count


def test_a_retype_that_cannot_raise_the_floor_fails_and_publishes_nothing() -> None:
    """A save that publishes a higher count needs the floor to hold it before writers stamp it."""

    async def run() -> None:
        config, floor = InMemoryConfigService(), _ReadOnlyFloor()
        store = _store(config)
        await _save(store, floor, _def("points", AttributeType.TEXT))
        before, count = await store.generation(ORG, CONN), await store.type_gen(ORG, CONN)
        floor.down = True
        with pytest.raises(ConnectionError):
            await store.save_scope(ORG, CONN, [_def("points", AttributeType.NUMBER)], floor=floor)
        assert (await store.generation(ORG, CONN), await store.type_gen(ORG, CONN)) == (before, count)
        assert floor.value == count

    asyncio.run(run())


async def _drop_count(config: InMemoryConfigService) -> None:
    """The pointer as a build from before the floor leaves it: with no count."""
    key = f"{cs.V2_ROOT}/{ORG}/{CONN}/{cs._POINTER}"
    pointer = await config.get_config(key)
    await config.set_config(key, {k: v for k, v in pointer.items() if k != cs.TYPE_GEN})


def test_a_scope_an_older_build_saved_over_the_floor_gives_every_key_a_number_above_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> tuple[int, dict[str, AttributeDefinition], dict[str, AttributeDefinition]]:
        config, floor = InMemoryConfigService(), _Floor()
        store = _store(config)
        await _save(store, floor, _def("points", AttributeType.TEXT), _def("team"))
        await _save(store, floor, _def("points", AttributeType.NUMBER), _def("team"))
        number_gen = await store.type_gen(ORG, CONN)
        # The older build keeps no number on a row or the pointer, and knows nothing of the floor.
        page_row = cs._page_row
        with monkeypatch.context() as m:
            m.setattr(cs, "_page_row", lambda row, epoch, _type_gen: page_row(row, epoch, 0))
            older = await _save(store, None, _def("points", AttributeType.NUMBER, description="Points"), _def("team"))
        await _drop_count(config)
        rebuilt = await _save(store, floor, _def("points", AttributeType.NUMBER, description="Points"), _def("team"))
        return number_gen, older, rebuilt

    number_gen, older, rebuilt = asyncio.run(run())
    assert {d.type_gen for d in older.values()} == {0}, "the guard is off for every key as the older build left it"
    assert all(d.type_gen > number_gen for d in rebuilt.values()), rebuilt
    points = rebuilt[f"{CONN}/points"]
    # A record read under the text type, before the older build saved, is not taken for a number.
    assert _graph_state(_node({points.key: "3"}, {"1": 100, "g1": number_gen - 1}), points) == "unknown"


def test_a_scope_an_older_build_saved_moves_every_key_s_epoch_so_its_documents_are_projected_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The older build's projector has no guard: a document it projected while that build ran holds a value read under
    an old type as current. ``type_gen`` is not in the projection shape, so only an epoch the roll forward's save moves
    makes the projector project that document again, under the guard."""

    async def run() -> tuple[int, dict[str, AttributeDefinition], dict[str, AttributeDefinition]]:
        config, floor = InMemoryConfigService(), _Floor()
        store = _store(config)
        await _save(store, floor, _def("points", AttributeType.TEXT), _def("team"))
        text_gen = await store.type_gen(ORG, CONN)
        await _save(store, floor, _def("points", AttributeType.NUMBER), _def("team"))
        page_row = cs._page_row
        with monkeypatch.context() as m:
            m.setattr(cs, "_page_row", lambda row, epoch, _type_gen: page_row(row, epoch, 0))
            older = await _save(store, None, _def("points", AttributeType.NUMBER, description="Points"), _def("team"))
        await _drop_count(config)
        rebuilt = await _save(store, floor, _def("points", AttributeType.NUMBER, description="Points"), _def("team"))
        return text_gen, older, rebuilt

    text_gen, older, rebuilt = asyncio.run(run())
    key = f"{CONN}/points"
    read_as_text = _node({key: "3"}, {"1": 100, "g1": text_gen})
    assert not _index_unknown(read_as_text, older[key]), "what the older build's projector left in the index"
    held = {k: d.key_epoch for k, d in older.items()}
    assert _moved_keys(held, {k: d.key_epoch for k, d in rebuilt.items()}) == sorted(held)
    assert _index_unknown(read_as_text, rebuilt[key])
    assert _graph_state(read_as_text, rebuilt[key]) == "unknown"


def test_a_lost_pointer_moves_every_key_s_epoch_so_the_projector_re_projects_its_documents() -> None:
    async def run() -> tuple[dict[str, AttributeDefinition], dict[str, AttributeDefinition]]:
        config, floor = InMemoryConfigService(), _Floor()
        store = _store(config)
        before = await _save(store, floor, _def("points", AttributeType.NUMBER), _def("team"))
        await _wipe(config)
        return before, await _save(store, floor, _def("points", AttributeType.NUMBER), _def("team"))

    before, after = asyncio.run(run())
    held = {k: d.key_epoch for k, d in before.items()}
    assert _moved_keys(held, {k: d.key_epoch for k, d in after.items()}) == sorted(held)


# ---- (vi): a truly new scope -----------------------------------------------------------------------------------------


def test_vi_a_new_scope_keeps_its_keys_at_zero_and_pushdown_on_and_writes_the_floor_first() -> None:
    async def run() -> tuple[dict[str, AttributeDefinition], _Floor, list[tuple[str, int]]]:
        config, log = InMemoryConfigService(), []
        floor = _Floor(log)
        swap = config.compare_and_set_config

        async def logged(key: str, expected: Any, new: Any) -> bool:  # noqa: ANN401
            ok = await swap(key, expected, new)
            if ok and key.endswith("/pointer"):
                log.append(("pointer", new[cs.TYPE_GEN]))
            return ok

        config.compare_and_set_config = logged  # type: ignore[method-assign]
        return await _save(_store(config), floor, _def("team")), floor, log

    saved, floor, log = asyncio.run(run())
    team = saved[f"{CONN}/team"]
    assert team.type_gen == 0
    assert log[:2] == [("floor", NOW_S), ("pointer", NOW_S)], "the floor is raised before the pointer names the count"
    query = RecordQuery.model_validate({"where": [{"field": team.key, "in": ["High"]}]})
    assert pushdown(query, rq.AttributeBinding({team.key: team}, frozenset({team.key}))).get("attributes")


def test_a_retype_raises_the_floor_before_its_swap() -> None:
    async def run() -> list[tuple[str, int]]:
        config, log = InMemoryConfigService(), []
        floor = _Floor(log)
        store = _store(config)
        await _save(store, floor, _def("points", AttributeType.TEXT))
        swap = config.compare_and_set_config

        async def logged(key: str, expected: Any, new: Any) -> bool:  # noqa: ANN401
            ok = await swap(key, expected, new)
            if ok and key.endswith("/pointer"):
                log.append(("pointer", new[cs.TYPE_GEN]))
            return ok

        config.compare_and_set_config = logged  # type: ignore[method-assign]
        log.clear()
        await _save(store, floor, _def("points", AttributeType.NUMBER))
        return log

    assert asyncio.run(run())[:2] == [("floor", NOW_S + 1), ("pointer", NOW_S + 1)]


def test_a_floor_lost_on_its_own_is_put_back_by_a_save_that_changes_nothing() -> None:
    async def run() -> tuple[int | None, int]:
        config, floor = InMemoryConfigService(), _Floor()
        store = _store(config)
        await _save(store, floor, _def("points", AttributeType.TEXT))
        await _save(store, floor, _def("points", AttributeType.NUMBER))
        floor.value = None
        await _save(store, floor, _def("points", AttributeType.NUMBER))
        return floor.value, await store.type_gen(ORG, CONN)

    held, count = asyncio.run(run())
    assert held == count == NOW_S + 1


def test_a_save_without_a_floor_keeps_the_clock_seed() -> None:
    async def run() -> dict[str, AttributeDefinition]:
        config = InMemoryConfigService()
        await _save(_store(config), None, _def("points", AttributeType.TEXT))
        await _wipe(config)
        return await _save(_store(config), None, _def("points", AttributeType.TEXT))

    assert asyncio.run(run())[f"{CONN}/points"].type_gen == 0


# ---- the sync point under the floor -----------------------------------------------------------------------------------


def test_the_floor_point_is_created_kept_on_a_full_sync_and_never_lowered() -> None:
    async def run() -> None:
        points = InMemorySyncPoints()
        floor = SyncPointTypeGenFloor(points, CONN)
        assert await floor.read() is None
        await floor.raise_to(10)
        assert points.store[FLOOR_KEY] == {"floor": 10, "keepOnFullSync": True}
        await floor.raise_to(7)
        assert await floor.read() == 10
        # Another writer raises it between this one's read and its swap: the swap loses, the next round sees 20.
        points.before_swap.append(lambda: points.store[FLOOR_KEY].update(floor=20))
        await floor.raise_to(12)
        assert await floor.read() == 20
        await floor.raise_to(25)
        assert await floor.read() == 25

    asyncio.run(run())


def test_a_floor_that_keeps_moving_raises_rather_than_lowering_or_returning() -> None:
    async def run() -> None:
        points = InMemorySyncPoints()
        floor = SyncPointTypeGenFloor(points, CONN)
        await floor.raise_to(1)
        bump = iter(range(2, 100))
        points.before_swap.extend(lambda: points.store[FLOOR_KEY].update(floor=next(bump)) for _ in range(20))
        with pytest.raises(TypeGenFloorConflict):
            await floor.raise_to(1_000)

    asyncio.run(run())


def test_a_floor_read_the_store_did_not_serve_raises() -> None:
    class _Down(InMemorySyncPoints):
        async def read_sync_point(self, key: str) -> dict[str, Any]:
            raise ConnectionError("down")

    with pytest.raises(ConnectionError):
        asyncio.run(SyncPointTypeGenFloor(_Down(), CONN).read())
