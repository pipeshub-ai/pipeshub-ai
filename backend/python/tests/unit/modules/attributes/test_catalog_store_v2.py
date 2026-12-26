"""Catalog v2: generations behind a pointer, garbage collection, per-key epochs, the read cache and the v1 fallback."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from app.modules.attributes import catalog_store as cs
from app.modules.attributes.catalog_store import (
    CATALOG_GC_GRACE_S,
    CatalogReadCache,
    CatalogUnreadable,
    CatalogWriteConflict,
    GenerationalCatalogStore,
)
from app.modules.attributes.definition import (
    AttributeDefinition,
    AttributeType,
    ClaimMethod,
    InvalidAttribute,
)
from app.modules.record_index.catalog import definitions_to_rows
from app.modules.record_index.stores import CATALOG_ROOT
from tests.support.in_memory_config import InMemoryConfigService


class _Config(InMemoryConfigService):
    def __init__(self) -> None:
        super().__init__()
        self.reads: list[str] = []
        self.writes: list[str] = []
        self.before_swap: Any = None
        self.fail_reads = False

    async def get_config(self, key: str, default: Any = None, use_cache: bool = True, **kw: Any) -> Any:  # noqa: ANN401
        if self.fail_reads:
            raise ConnectionError("store down")
        self.reads.append(key)
        return await super().get_config(key, default, use_cache, **kw)

    async def set_config(self, key: str, value: Any, **kw: Any) -> bool:  # noqa: ANN401
        self.writes.append(key)
        return await super().set_config(key, value, **kw)

    async def create_config_if_absent(self, key: str, value: Any, **kw: Any) -> bool:  # noqa: ANN401
        self.writes.append(key)
        return await super().create_config_if_absent(key, value, **kw)

    async def compare_and_set_config(self, key: str, expected: Any, new: Any) -> bool:  # noqa: ANN401
        if self.before_swap is not None:
            hook, self.before_swap = self.before_swap, None
            await hook()
        return await super().compare_and_set_config(key, expected, new)


class _Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


def _defs(scope: str, n: int, **kw: Any) -> list[AttributeDefinition]:  # noqa: ANN401
    return [AttributeDefinition(key=f"{scope}/customfield_{i:05d}", label=f"Field {i}", type=AttributeType.NUMBER,
                                connector_name="JIRA", connector_id=scope, **kw) for i in range(n)]


def _store(config: _Config, clock: _Clock | None = None, **kw: Any) -> GenerationalCatalogStore:  # noqa: ANN401
    return GenerationalCatalogStore(config, clock=clock or _Clock(), **kw)  # type: ignore[arg-type]


def _generations(config: _Config, scope: str = "jira-1") -> set[str]:
    base = f"{cs.V2_ROOT}/org/{scope}/g/"
    return {k[len(base):].split("/")[0] for k in config.values if k.startswith(base)}


def test_a_scope_round_trips_through_bounded_pages() -> None:
    config = _Config()
    defs = _defs("jira-1", 1_234)
    asyncio.run(_store(config).save_scope("org", "jira-1", defs))
    pages = [k for k in config.values if k.startswith(f"{cs.V2_ROOT}/org/jira-1/g/")]
    assert len(pages) == 3
    assert all(len(json.dumps(config.values[k])) * 2 < 1_572_864 for k in pages)
    assert sorted(d.key for d in asyncio.run(_store(config).load("org"))) == [d.key for d in defs]


def test_large_definitions_split_pages_by_bytes_and_one_too_large_is_refused() -> None:
    options = tuple((str(i), "label " + "x" * 200) for i in range(2_000))
    big = [AttributeDefinition(key=f"z-1/f{i}", label=f"F{i}", type=AttributeType.ENUM, connector_name="ZENDESK",
                               connector_id="z-1", enum_values=options) for i in range(3)]
    config = _Config()
    asyncio.run(_store(config).save_scope("org", "z-1", big))
    assert json.loads(json.dumps(config.values[f"{cs.V2_ROOT}/org/z-1/pointer"]))["pages"] == 3
    huge = AttributeDefinition(key="z-1/huge", label="H", type=AttributeType.ENUM, connector_name="ZENDESK",
                               connector_id="z-1", enum_values=tuple((str(i), "y" * 250) for i in range(5_000)))
    with pytest.raises(InvalidAttribute, match="larger than a catalog page"):
        asyncio.run(_store(config).save_scope("org", "z-1", [huge]))


def test_an_unchanged_save_writes_nothing() -> None:
    config = _Config()
    asyncio.run(_store(config).save_scope("org", "jira-1", _defs("jira-1", 10)))
    config.writes.clear()
    asyncio.run(_store(config).save_scope("org", "jira-1", _defs("jira-1", 10)))
    assert config.writes == []


def test_a_reader_during_a_save_sees_the_whole_old_catalog_never_a_mix() -> None:
    config = _Config()
    store = _store(config)
    asyncio.run(store.save_scope("org", "jira-1", _defs("jira-1", 1_200)))
    seen: list[int] = []

    async def read_mid_save() -> None:
        seen.append(len(await _store(config).load("org")))

    config.before_swap = read_mid_save
    asyncio.run(store.save_scope("org", "jira-1", _defs("jira-1", 700)))
    assert seen == [1_200]
    assert len(asyncio.run(_store(config).load("org"))) == 700


def test_a_writer_that_loses_the_swap_retries_and_a_writer_that_keeps_losing_raises() -> None:
    config = _Config()
    store = _store(config)
    asyncio.run(store.save_scope("org", "jira-1", _defs("jira-1", 3)))

    async def rival() -> None:
        await _store(config).save_scope("org", "jira-1", _defs("jira-1", 5))

    config.before_swap = rival
    asyncio.run(store.save_scope("org", "jira-1", _defs("jira-1", 7)))
    assert len(asyncio.run(_store(config).load("org"))) == 7

    class _AlwaysLoses(_Config):
        async def compare_and_set_config(self, key: str, expected: Any, new: Any) -> bool:  # noqa: ANN401
            return False

    with pytest.raises(CatalogWriteConflict):
        asyncio.run(_store(_AlwaysLoses()).save_scope("org", "jira-1", _defs("jira-1", 1)))


def test_old_generations_outlive_the_pointer_by_the_grace_then_go() -> None:
    config, clock = _Config(), _Clock()
    store = _store(config, clock)
    asyncio.run(store.save_scope("org", "jira-1", _defs("jira-1", 2)))
    first = _generations(config)
    clock.now += 10
    asyncio.run(store.save_scope("org", "jira-1", _defs("jira-1", 3)))
    assert first <= _generations(config) and len(_generations(config)) == 2
    clock.now += CATALOG_GC_GRACE_S + 1
    asyncio.run(store.collect("org", "jira-1"))
    assert len(_generations(config)) == 1 and not first & _generations(config)
    assert len(asyncio.run(store.load("org"))) == 3


def test_an_abandoned_generation_goes_after_the_grace_and_one_in_flight_stays() -> None:
    config, clock = _Config(), _Clock()
    store = _store(config, clock)
    asyncio.run(store.save_scope("org", "jira-1", _defs("jira-1", 2)))
    base = f"{cs.V2_ROOT}/org/jira-1/g/"
    old_ms = int(clock.now * 1000) - (CATALOG_GC_GRACE_S + 5) * 1000
    config.values[f"{base}{old_ms:013d}-dead0000/00000"] = []
    config.values[f"{base}{int(clock.now * 1000):013d}-live0000/00000"] = []
    asyncio.run(store.collect("org", "jira-1"))
    gens = _generations(config)
    assert not any(g.endswith("dead0000") for g in gens) and any(g.endswith("live0000") for g in gens)


def test_a_shape_change_bumps_the_key_epoch_and_a_label_change_does_not() -> None:
    config = _Config()
    store = _store(config)
    asyncio.run(store.save_scope("org", "jira-1", _defs("jira-1", 2)))
    changed = _defs("jira-1", 2)
    changed[0] = AttributeDefinition(key=changed[0].key, label="Renamed", type=AttributeType.NUMBER,
                                     connector_name="JIRA", connector_id="jira-1", row_only=True)
    changed[1] = AttributeDefinition(key=changed[1].key, label="Renamed too", type=AttributeType.NUMBER,
                                     connector_name="JIRA", connector_id="jira-1")
    asyncio.run(store.save_scope("org", "jira-1", changed))
    epochs = {d.key: d.key_epoch for d in asyncio.run(_store(config).load("org"))}
    assert epochs == {changed[0].key: 1, changed[1].key: 0}
    asyncio.run(store.save_scope("org", "jira-1", changed[1:]))
    asyncio.run(store.save_scope("org", "jira-1", _defs("jira-1", 2)))
    assert {d.key: d.key_epoch for d in asyncio.run(_store(config).load("org"))}[changed[0].key] == 2



def test_a_key_that_loses_a_claim_method_gets_a_new_key_epoch() -> None:
    # Without EXTRACTED the resolver no longer takes an extracted value, so every projected document of the key changes.
    config = _Config()
    store = _store(config)
    asyncio.run(store.save_scope("org", "jira-1", _defs("jira-1", 1, claim_methods=(ClaimMethod.CONNECTOR, ClaimMethod.EXTRACTED))))
    asyncio.run(store.save_scope("org", "jira-1", _defs("jira-1", 1, claim_methods=(ClaimMethod.CONNECTOR,))))
    assert [d.key_epoch for d in asyncio.run(_store(config).load("org"))] == [1]

def test_a_scope_without_a_pointer_is_read_from_v1_and_one_with_a_pointer_never_is() -> None:
    config = _Config()
    config.values[f"{CATALOG_ROOT}/org/jira-9/00000"] = definitions_to_rows(_defs("jira-9", 2))
    config.values[f"{CATALOG_ROOT}/org/jira-1/00000"] = definitions_to_rows(_defs("jira-1", 9))
    asyncio.run(_store(config).save_scope("org", "jira-1", _defs("jira-1", 1)))
    keys = sorted(d.key for d in asyncio.run(_store(config).load("org")))
    assert keys == ["jira-1/customfield_00000", "jira-9/customfield_00000", "jira-9/customfield_00001"]


def test_load_scopes_answers_what_load_answers_for_those_scopes_and_lists_no_other_scope() -> None:
    config = _Config()
    config.values[f"{CATALOG_ROOT}/org/jira-9/00000"] = definitions_to_rows(_defs("jira-9", 2))
    config.values[f"{CATALOG_ROOT}/org/jira-1/00000"] = definitions_to_rows(_defs("jira-1", 9))
    config.values[f"{CATALOG_ROOT}/org/jira-5/00000"] = definitions_to_rows(_defs("jira-5", 3))
    asyncio.run(_store(config).save_scope("org", "jira-1", _defs("jira-1", 1)))
    store = _store(config)
    whole = asyncio.run(store.load("org"))
    some = asyncio.run(store.load_scopes("org", ["jira-1", "jira-9", "jira-1", "*"]))
    assert sorted(d.key for d in some) == sorted(d.key for d in whole if d.connector_id in ("jira-1", "jira-9"))


def test_a_save_writes_no_v1_page_and_leaves_the_seal() -> None:
    config = _Config()
    config.values[f"{CATALOG_ROOT}/org/jira-1/00000"] = definitions_to_rows(_defs("jira-1", 9))
    asyncio.run(_store(config).save_scope("org", "jira-1", _defs("jira-1", 2)))
    v1 = {k: v for k, v in config.values.items() if k.startswith(f"{CATALOG_ROOT}/")}
    seal = v1.pop(f"{CATALOG_ROOT}/org/jira-1/{cs.V1_SEAL}")
    assert v1 == {}
    assert seal["v"] == cs.V1_SEAL_VERSION and seal["seal"] == config.values[f"{cs.V2_ROOT}/org/jira-1/pointer"]["v1_sealed"]


def test_an_unreadable_definition_or_a_failed_read_raises_never_reads_empty() -> None:
    config = _Config()
    asyncio.run(_store(config).save_scope("org", "jira-1", _defs("jira-1", 2)))
    page = next(k for k in config.values if k.startswith(f"{cs.V2_ROOT}/org/jira-1/g/"))
    config.values[page] = [{**config.values[page][0], "type": "hologram"}]
    with pytest.raises(CatalogUnreadable):
        asyncio.run(_store(config).load("org"))
    del config.values[page]
    with pytest.raises(CatalogUnreadable, match="missing pages"):
        asyncio.run(_store(config).load("org"))
    config.fail_reads = True
    with pytest.raises(ConnectionError):
        asyncio.run(_store(config).load("org"))


def test_a_key_outside_the_grammar_or_the_scope_is_refused() -> None:
    with pytest.raises(InvalidAttribute, match="grammar"):
        asyncio.run(_store(_Config()).save_scope("org", "jira-1", [AttributeDefinition(
            key="jira-1/a:", label="A", type=AttributeType.NUMBER, connector_name="JIRA", connector_id="jira-1")]))
    with pytest.raises(InvalidAttribute, match="not in scope"):
        asyncio.run(_store(_Config()).save_scope("org", "jira-2", _defs("jira-1", 1)))


def test_the_cache_serves_an_unchanged_generation_and_stays_within_its_bytes() -> None:
    config = _Config()
    cache = CatalogReadCache()
    asyncio.run(_store(config, cache=cache).save_scope("org", "jira-1", _defs("jira-1", 600)))
    store = _store(config, cache=cache)
    asyncio.run(store.load("org"))
    config.reads.clear()
    asyncio.run(store.load("org"))
    assert all(k.endswith("/pointer") or k.startswith(CATALOG_ROOT) for k in config.reads)
    small = CatalogReadCache(max_bytes=cache.size_bytes // 2 + 1)
    asyncio.run(_store(config, cache=small).load("org"))
    assert small.size_bytes <= cache.size_bytes // 2 + 1
