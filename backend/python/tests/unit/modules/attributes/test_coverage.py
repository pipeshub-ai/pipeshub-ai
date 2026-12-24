"""Per-key coverage records."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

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


def test_a_volatile_field_is_volatile_and_a_stale_mark_stays() -> None:
    defs = [_defn(1, volatile=True), _defn(2)]
    got = cov.plan(defs, done_chunks={1}, held={defs[1].key: cov.STALE})
    assert got == {defs[0].key: cov.VOLATILE, defs[1].key: cov.STALE}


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
