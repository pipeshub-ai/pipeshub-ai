"""Per-key coverage records."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.connectors.core.attributes.values_passes import later_chunks
from app.modules.attributes import coverage as cov
from app.modules.attributes.definition import AttributeDefinition, AttributeType
from app.modules.attributes.values_pass import CHUNK_SIZE, MAX_VALUE_PASSES


def _defn(i: int, **kw: Any) -> AttributeDefinition:  # noqa: ANN401
    return AttributeDefinition(key=f"conn-1/customfield_{i:05d}", label=f"Field {i}", type=AttributeType.NUMBER,
                               connector_name="JIRA", connector_id="conn-1", **kw)


class _Config:
    def __init__(self) -> None:
        self.data: dict[str, Any] = {}
        self.lose = 0

    async def get_config(self, key: str, *_: object, **__: object) -> Any:  # noqa: ANN401
        return self.data.get(key)

    async def compare_and_set_config(self, key: str, expected: object, new: object) -> bool:
        if self.lose:
            self.lose -= 1
            held = (self.data.get(key) or {}).get("keys", {})
            self.data[key] = {"connectorId": "conn-1", "keys": {**held, "conn-1/gone": cov.BUILDING}}
            return False
        if self.data.get(key) != expected:
            return False
        self.data[key] = new
        return True


def test_a_key_is_building_until_its_chunk_finishes_and_past_the_last_pass_not_fetched() -> None:
    defs = [_defn(i) for i in range(CHUNK_SIZE * MAX_VALUE_PASSES + 3)]
    got = cov.plan(defs, done_chunks={1})
    assert got[defs[0].key] == cov.INDEXED
    assert got[defs[CHUNK_SIZE].key] == cov.BUILDING
    assert got[defs[-1].key] == cov.NOT_FETCHED


def test_a_volatile_field_is_volatile() -> None:
    defs = [_defn(1, volatile=True), _defn(2)]
    assert cov.plan(defs, done_chunks={1}) == {defs[0].key: cov.VOLATILE, defs[1].key: cov.INDEXED}


def test_a_pass_keeps_what_an_earlier_pass_indexed_and_retries_a_lost_round() -> None:
    config = _Config()
    store = cov.CoverageStore(config)  # type: ignore[arg-type]
    defs = [_defn(i) for i in range(CHUNK_SIZE + 2)]
    asyncio.run(store.record_pass("org", "conn-1", defs, {1}))
    config.lose = 1
    got = asyncio.run(store.record_pass("org", "conn-1", defs, {2}))
    assert set(got.values()) == {cov.INDEXED}
    assert asyncio.run(store.load("org", "conn-1")) == got


def test_a_writer_that_always_loses_raises_and_a_malformed_document_is_an_outage() -> None:
    config = _Config()
    config.lose = cov.MAX_CAS_RETRIES
    with pytest.raises(cov.CoverageWriteConflict):
        asyncio.run(cov.CoverageStore(config).record_pass("org", "conn-1", [_defn(1)], {1}))  # type: ignore[arg-type]
    config.data = {k: {"keys": {"a": "half"}} for k in config.data}
    with pytest.raises(cov.CoverageUnreadable):
        asyncio.run(cov.CoverageStore(config).load("org", "conn-1"))  # type: ignore[arg-type]


@pytest.mark.parametrize("first_seen", [True, False], ids=["key-past-the-first-chunk-was-recorded", "key-new-to-the-catalog"])
def test_a_key_that_moves_into_a_finished_chunk_reads_building_until_a_full_pass_reads_it(first_seen: bool) -> None:
    # Chunk places are by position: removing a field from chunk 1 moves the first key past it into chunk 1. No
    # unchanged record was read with that key, so `indexed` would answer "no value" for every one of them.
    config = _Config()
    store = cov.CoverageStore(config)  # type: ignore[arg-type]
    before = [_defn(i) for i in range(CHUNK_SIZE + (1 if first_seen else 0))]
    asyncio.run(store.record_pass("org", "conn-1", before, {1}))
    moved = _defn(CHUNK_SIZE)
    after = [*before[1:CHUNK_SIZE], moved]
    got = asyncio.run(store.record_pass("org", "conn-1", after, set()))
    assert got[moved.key] == cov.BUILDING
    assert got[after[0].key] == cov.INDEXED
    assert asyncio.run(store.record_pass("org", "conn-1", after, {1}))[moved.key] == cov.INDEXED


def test_a_key_removed_for_one_pass_and_added_back_reads_building() -> None:
    # Records changed while the key was out of the catalog were read without it.
    config = _Config()
    store = cov.CoverageStore(config)  # type: ignore[arg-type]
    defs = [_defn(i) for i in range(3)]
    asyncio.run(store.record_pass("org", "conn-1", defs, {1}))
    assert defs[2].key not in asyncio.run(store.record_pass("org", "conn-1", defs[:2], set()))
    got = asyncio.run(store.record_pass("org", "conn-1", defs, set()))
    assert got == {defs[0].key: cov.INDEXED, defs[1].key: cov.INDEXED, defs[2].key: cov.BUILDING}


def test_an_indexed_key_stays_indexed_through_a_pass_that_finished_no_chunk() -> None:
    config = _Config()
    store = cov.CoverageStore(config)  # type: ignore[arg-type]
    defs = [_defn(i) for i in range(3)]
    asyncio.run(store.record_pass("org", "conn-1", defs, {1}))
    assert set(asyncio.run(store.record_pass("org", "conn-1", defs, set())).values()) == {cov.INDEXED}


def test_carrying_indexed_lifts_no_stale_volatile_or_not_fetched_key() -> None:
    config = _Config()
    store = cov.CoverageStore(config)  # type: ignore[arg-type]
    stale, turns_volatile, pushed_out = _defn(1), _defn(2), _defn(3)
    asyncio.run(store.record_pass("org", "conn-1", [stale, turns_volatile, pushed_out], {1}))
    asyncio.run(store.hold("org", "conn-1", {stale.key: 1}, first_pass=False))
    ahead = [_defn(10_000 + i) for i in range(CHUNK_SIZE * MAX_VALUE_PASSES)]
    got = asyncio.run(store.record_pass("org", "conn-1", [stale, _defn(2, volatile=True), *ahead, pushed_out], set()))
    assert got[stale.key] == cov.STALE
    assert got[turns_volatile.key] == cov.VOLATILE
    assert got[pushed_out.key] == cov.NOT_FETCHED


def test_a_stored_chunk_holds_when_a_key_before_it_goes() -> None:
    # Places are stored, not positional: removing a chunk-1 key frees a place there but moves no chunk-2 key into it,
    # so a finished chunk 1 never makes a key read indexed whose values its records never had.
    defs = [_defn(i, values_chunk=1 if i < CHUNK_SIZE else 2) for i in range(CHUNK_SIZE + 1)]
    planned = cov.plan(defs[1:], {1})
    assert planned[defs[-1].key] == cov.BUILDING
    assert cov.chunk_of(defs[1:])[defs[-1].key] == 2


def test_the_values_passes_read_the_stored_chunks_of_the_catalog() -> None:
    # The background passes take each chunk's keys from the definitions, the same placement coverage plans with.
    defs = [_defn(1, values_chunk=1), _defn(2, values_chunk=3), _defn(3, values_chunk=2), _defn(4, values_chunk=0)]
    assert {c: [d.key for d in v] for c, v in later_chunks(defs).items()} == {2: [defs[2].key], 3: [defs[1].key]}
    assert list(later_chunks(defs)) == [2, 3]


# ---- the projector's overlay ------------------------------------------------------------------------------------------


def test_the_values_pass_keeps_the_projectors_overlay() -> None:
    config = _Config()
    store = cov.CoverageStore(config)  # type: ignore[arg-type]
    defs = [_defn(1), _defn(2)]
    asyncio.run(store.record_pass("org", "conn-1", defs, {1}))
    asyncio.run(store.hold("org", "conn-1", {defs[0].key: 3}, first_pass=True))
    asyncio.run(store.record_pass("org", "conn-1", defs, {1}))
    assert asyncio.run(store.load("org", "conn-1")) == {defs[0].key: cov.STALE, defs[1].key: cov.BUILDING}
    stored = next(iter(config.data.values()))
    assert stored["keys"] == {defs[0].key: cov.INDEXED, defs[1].key: cov.INDEXED}
    assert stored["stale"] == {defs[0].key: 3} and stored["first_pass"] is True


def test_releasing_an_older_epoch_leaves_a_key_marked_for_a_newer_one_stale() -> None:
    # Two projectors: one started its pass at epoch 1, another marked the key for epoch 2 meanwhile. The first one's
    # release must not clear the newer mark: its pass never wrote epoch 2's projection.
    config = _Config()
    store = cov.CoverageStore(config)  # type: ignore[arg-type]
    key = _defn(1).key
    asyncio.run(store.record_pass("org", "conn-1", [_defn(1)], {1}))
    asyncio.run(store.hold("org", "conn-1", {key: 1}, first_pass=False))
    asyncio.run(store.hold("org", "conn-1", {key: 2}, first_pass=False))
    asyncio.run(store.hold("org", "conn-1", {key: 1}, first_pass=False))
    asyncio.run(store.release("org", "conn-1", {key: 1}, first_pass=False))
    assert asyncio.run(store.load("org", "conn-1")) == {key: cov.STALE}
    asyncio.run(store.release("org", "conn-1", {"conn-1/other": 9}, first_pass=False))
    assert asyncio.run(store.load("org", "conn-1")) == {key: cov.STALE}, "a pass that did not know the key keeps its mark"
    asyncio.run(store.release("org", "conn-1", {key: 2}, first_pass=False))
    assert asyncio.run(store.load("org", "conn-1")) == {key: cov.INDEXED}


def test_a_stale_state_in_keys_is_unreadable() -> None:
    # `stale` is only ever the projector's overlay: in the values pass's states it is a document nobody wrote.
    config = _Config()
    store = cov.CoverageStore(config)  # type: ignore[arg-type]
    asyncio.run(store.record_pass("org", "conn-1", [_defn(1)], {1}))
    key = next(iter(config.data))
    config.data[key] = {"connectorId": "conn-1", "keys": {_defn(1).key: cov.STALE}}
    with pytest.raises(cov.CoverageUnreadable):
        asyncio.run(store.load("org", "conn-1"))


@pytest.mark.parametrize("overlay", [{"stale": {"k": "1"}}, {"stale": ["k"]}, {"first_pass": "yes"}])
def test_a_malformed_overlay_is_unreadable(overlay: dict[str, Any]) -> None:
    config = _Config()
    store = cov.CoverageStore(config)  # type: ignore[arg-type]
    asyncio.run(store.record_pass("org", "conn-1", [_defn(1)], {1}))
    key = next(iter(config.data))
    config.data[key] = {**config.data[key], **overlay}
    with pytest.raises(cov.CoverageUnreadable):
        asyncio.run(store.load("org", "conn-1"))
