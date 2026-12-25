"""Catalog writes: collection fenced by the pointer, a bounded pointer, an over-long key dropped not fatal, parsed pack
versions, pack namespaces, and a generation with missing pages."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import pytest

from app.modules.attributes import keys
from app.modules.attributes.catalog_store import (
    CATALOG_PAGE_MAX_STORED_BYTES,
    V2_ROOT,
    GenerationalCatalogStore,
    stored_page_bytes,
)
from app.modules.attributes.definition import AttributeDefinition, AttributeType
from app.modules.record_index import packs
from app.modules.record_index.pack_api import AttributeType as PackType
from app.modules.record_index.pack_api import KindRule, check_pack, pack_attribute
from app.modules.record_index.stores import CATALOG_ROOT
from tests.support.in_memory_config import InMemoryConfigService
from tests.support.log_capture import logged_line


class _Config(InMemoryConfigService):
    pass


def _d(field_id: str = "cf1", **kw: Any) -> AttributeDefinition:  # noqa: ANN401
    base: dict[str, Any] = {"key": f"j-1/{field_id}", "label": "Field", "type": AttributeType.KEYWORD,
                            "connector_name": "JIRA", "connector_id": "j-1"}
    base.update(kw)
    return AttributeDefinition(**base)


def _v2(config: _Config) -> dict[str, bool]:
    return {d.key: d.row_only for d in asyncio.run(GenerationalCatalogStore(config).load("org"))}  # type: ignore[arg-type]


class _Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


class _Shared(InMemoryConfigService):
    """A second process's view of ``config``'s store. ``pause`` runs once, right before this view's first pointer swap
    or first delete: the moment a collect has picked what it deletes."""

    def __init__(self, config: InMemoryConfigService, pause: Any = None) -> None:  # noqa: ANN401
        super().__init__()
        self.values = config.values
        self.pause = pause

    async def _maybe_pause(self) -> None:
        pause, self.pause = self.pause, None
        if pause is not None:
            await pause()

    async def compare_and_set_config(self, key: str, expected: Any, new: Any) -> bool:  # noqa: ANN401
        await self._maybe_pause()
        return await super().compare_and_set_config(key, expected, new)

    async def delete_config(self, key: str) -> bool:
        await self._maybe_pause()
        return await super().delete_config(key)


class _HeldSwap(_Config):
    """Holds the next swap that publishes a generation until ``release`` is set; ``held`` is set once it waits and
    ``swapped`` once that swap has been tried."""

    def __init__(self) -> None:
        super().__init__()
        self.hold = False
        self.held = asyncio.Event()
        self.release = asyncio.Event()
        self.swapped = asyncio.Event()

    async def compare_and_set_config(self, key: str, expected: Any, value: Any) -> bool:  # noqa: ANN401
        if self.hold and expected is not None and value.get("gen") != expected.get("gen"):
            self.hold = False
            self.held.set()
            await self.release.wait()
            swapped = await super().compare_and_set_config(key, expected, value)
            self.swapped.set()
            return swapped
        return await super().compare_and_set_config(key, expected, value)


def _gens(config: InMemoryConfigService) -> set[str]:
    return {k.split("/g/", 1)[1].split("/", 1)[0] for k in config.values if f"{V2_ROOT}/org/j-1/g/" in k}


async def _stalled_save_and_collect(config: _HeldSwap, save_clock: _Clock, collect_clock: _Clock,
                                    pause: Any = None) -> tuple[str, int]:  # noqa: ANN401
    """A save that holds its new generation at the swap, while a collect runs on its own clock; returns the generation
    the save was holding and what the collect deleted."""
    store = GenerationalCatalogStore(config, clock=save_clock)  # type: ignore[arg-type]
    before = _gens(config)
    config.hold = True
    saving = asyncio.create_task(store.save_scope("org", "j-1", [_d("x"), _d("y")]))
    await config.held.wait()
    (held_gen,) = _gens(config) - before
    collector = GenerationalCatalogStore(_Shared(config, pause), clock=collect_clock)  # type: ignore[arg-type]
    deleted = await collector.collect("org", "j-1")
    config.release.set()
    await saving
    return held_gen, deleted


def test_a_save_that_swaps_while_collect_is_paused_after_picking_makes_collect_delete_nothing() -> None:
    from app.modules.attributes.catalog_store import CATALOG_GC_GRACE_S

    config, clock = _HeldSwap(), _Clock()
    asyncio.run(GenerationalCatalogStore(config, clock=clock).save_scope("org", "j-1", [_d("x")]))  # type: ignore[arg-type]

    ahead = _Clock()
    ahead.now = clock.now + CATALOG_GC_GRACE_S + 1

    async def let_the_save_publish() -> None:
        config.release.set()
        await config.swapped.wait()

    async def run() -> tuple[str, int]:
        return await _stalled_save_and_collect(config, clock, ahead, let_the_save_publish)

    held_gen, deleted = asyncio.run(run())
    assert deleted == 0
    assert config.values[f"{V2_ROOT}/org/j-1/pointer"]["gen"] == held_gen
    fresh = GenerationalCatalogStore(config)  # type: ignore[arg-type]
    assert {d.key for d in asyncio.run(fresh.load_scope("org", "j-1"))} == {"j-1/x", "j-1/y"}


def test_collect_fences_first_so_a_stalled_save_starts_over_and_the_scope_loads() -> None:
    from app.modules.attributes.catalog_store import CATALOG_GC_GRACE_S

    config, clock = _HeldSwap(), _Clock()
    asyncio.run(GenerationalCatalogStore(config, clock=clock).save_scope("org", "j-1", [_d("x")]))  # type: ignore[arg-type]

    async def run() -> tuple[str, int]:
        clock_later = _Clock()
        clock_later.now = clock.now + CATALOG_GC_GRACE_S + 1

        async def stall() -> None:
            clock.now = clock_later.now

        return await _stalled_save_and_collect(config, clock, clock_later, stall)

    held_gen, deleted = asyncio.run(run())
    assert deleted > 0
    pointer = config.values[f"{V2_ROOT}/org/j-1/pointer"]
    assert pointer["gen"] != held_gen and pointer["fence"] == 1
    fresh = GenerationalCatalogStore(config)  # type: ignore[arg-type]
    assert {d.key for d in asyncio.run(fresh.load_scope("org", "j-1"))} == {"j-1/x", "j-1/y"}


def test_a_collector_whose_clock_is_an_hour_ahead_of_a_save_in_flight_leaves_the_scope_readable() -> None:
    from app.modules.attributes.catalog_store import CATALOG_GC_GRACE_S

    config, clock = _HeldSwap(), _Clock()
    asyncio.run(GenerationalCatalogStore(config, clock=clock).save_scope("org", "j-1", [_d("x")]))  # type: ignore[arg-type]
    ahead = _Clock()
    ahead.now = clock.now + CATALOG_GC_GRACE_S + 1
    asyncio.run(_stalled_save_and_collect(config, clock, ahead))
    fresh = GenerationalCatalogStore(config)  # type: ignore[arg-type]
    assert {d.key for d in asyncio.run(fresh.load_scope("org", "j-1"))} == {"j-1/x", "j-1/y"}


def test_the_fence_survives_a_save_and_the_seal_mark() -> None:
    config = _Config()
    store = GenerationalCatalogStore(config)  # type: ignore[arg-type]
    asyncio.run(store.save_scope("org", "j-1", [_d("x"), _d("y")]))
    pointer_key = f"{V2_ROOT}/org/j-1/pointer"
    config.values[pointer_key] = {k: v for k, v in config.values[pointer_key].items() if k != "v1_sealed"} | {"fence": 7}
    config.values.pop(f"{CATALOG_ROOT}/org/j-1/v2")
    asyncio.run(store.save_scope("org", "j-1", [_d("x", row_only=True), _d("y")]))
    assert config.values[pointer_key]["fence"] == 7
    assert config.values[pointer_key]["v1_sealed"] == config.values[f"{CATALOG_ROOT}/org/j-1/v2"]["seal"]


def test_collect_deletes_nothing_when_the_scope_has_no_pointer() -> None:
    from app.modules.attributes.catalog_store import CATALOG_GC_GRACE_S

    config, clock = _Config(), _Clock()
    page = f"{V2_ROOT}/org/j-1/g/{int(clock.now * 1000) - (CATALOG_GC_GRACE_S + 1) * 1000:013d}-deadbeef/00000"
    config.values[page] = [{"key": "j-1/x"}]
    assert asyncio.run(GenerationalCatalogStore(config, clock=clock).collect("org", "j-1")) == 0  # type: ignore[arg-type]
    assert page in config.values


def test_collect_with_nothing_to_delete_leaves_the_pointer_unchanged() -> None:
    config, clock = _Config(), _Clock()
    store = GenerationalCatalogStore(config, clock=clock)  # type: ignore[arg-type]
    asyncio.run(store.save_scope("org", "j-1", [_d("x")]))
    pointer = dict(config.values[f"{V2_ROOT}/org/j-1/pointer"])
    assert asyncio.run(store.collect("org", "j-1")) == 0
    assert config.values[f"{V2_ROOT}/org/j-1/pointer"] == pointer


def test_a_pointer_with_a_malformed_fence_is_unreadable() -> None:
    from app.modules.attributes.catalog_store import CatalogUnreadable

    config = _Config()
    store = GenerationalCatalogStore(config)  # type: ignore[arg-type]
    asyncio.run(store.save_scope("org", "j-1", [_d("x")]))
    pointer_key = f"{V2_ROOT}/org/j-1/pointer"
    config.values[pointer_key] = {**config.values[pointer_key], "fence": "1"}
    with pytest.raises(CatalogUnreadable):
        asyncio.run(GenerationalCatalogStore(config).load_scope("org", "j-1"))  # type: ignore[arg-type]


# ---- the pointer stays bounded whatever the key count and churn ------------------------------------------------

def _pointer(config: _Config) -> dict[str, Any]:
    return config.values[f"{V2_ROOT}/org/j-1/pointer"]


@pytest.mark.timeout(180)
def test_the_pointer_and_pages_stay_under_the_page_bound_at_20k_keys_of_512_chars() -> None:
    width = keys.MAX_KEY_CHARS - len("j-1/") - 5
    many = [_d(f"{n:05d}" + "k" * width) for n in range(20_000)]
    assert len(many[0].key) == keys.MAX_KEY_CHARS
    config = _Config()
    store = GenerationalCatalogStore(config)  # type: ignore[arg-type]
    asyncio.run(store.save_scope("org", "j-1", many))
    asyncio.run(store.save_scope("org", "j-1", [_d(d.key[4:], row_only=True)
                                                for d in many]))
    asyncio.run(store.save_scope("org", "j-1", many[:1]))  # every other key leaves a tombstone
    pointer = _pointer(config)
    assert 2 * len(json.dumps(pointer)) + 58 < 4_096, len(json.dumps(pointer))
    pages = [v for k, v in config.values.items() if k.startswith(f"{V2_ROOT}/org/j-1/g/")]
    assert pages and all(stored_page_bytes(p) <= CATALOG_PAGE_MAX_STORED_BYTES for p in pages)
    # The removed keys keep their history: one coming back is bumped past every epoch it can have left in documents.
    asyncio.run(store.save_scope("org", "j-1", many[:2]))
    epochs = {d.key: d.key_epoch for d in asyncio.run(store.load_scope("org", "j-1"))}
    assert epochs[many[1].key] >= 2 and epochs[many[0].key] == 2  # flipped, then flipped back


# ---- one over-long key is refused, the rest of the scope is saved ----------------------------------------------

def test_an_over_long_key_is_dropped_and_counted_and_the_scope_still_saves(caplog: pytest.LogCaptureFixture) -> None:
    config = _Config()
    long_one = _d("z" * keys.MAX_KEY_CHARS)
    with caplog.at_level(logging.WARNING, logger="app.modules.attributes.catalog_store"):
        asyncio.run(GenerationalCatalogStore(config).save_scope("org", "j-1", [_d("a"), long_one, _d("b")]))  # type: ignore[arg-type]
    assert set(_v2(config)) == {"j-1/a", "j-1/b"}
    refused = logged_line(caplog.records, logging.WARNING, "attribute_catalog.keys_refused")
    assert getattr(refused, "refused", None) == 1
    assert getattr(refused, "target_org_id", None) == "org"


def test_a_malformed_key_still_fails_the_save() -> None:
    from app.modules.attributes.definition import InvalidAttribute

    with pytest.raises(InvalidAttribute):
        asyncio.run(GenerationalCatalogStore(_Config()).save_scope("org", "j-1", [_d("a%zz")]))  # type: ignore[arg-type]


# ---- the 1.0 exemption parses versions; a 1.0 key cannot sit in a 1.1 pack's namespace -----------------

class _Pack:
    def __init__(self, name: str, version: str, attrs: list[AttributeDefinition]) -> None:
        self.name, self.contract_version, self._attrs = name, version, attrs

    def attributes(self, org_id: str) -> list[AttributeDefinition]:
        return self._attrs

    def kinds(self, org_id: str, connector_name: str, connector_id: str) -> list[KindRule]:
        return []

    def resolvers(self) -> dict[str, object]:
        return {}


@pytest.mark.parametrize("version", ["1.0", "1.00"])
def test_every_spelling_of_1_0_keeps_the_1_0_key_rules(version: str) -> None:
    pack = _Pack("support_desk", version, [pack_attribute("support_desk", "sla.hours", "SLA", PackType.NUMBER)])
    assert check_pack(pack) == []


def test_a_dotted_bare_key_still_loads_when_the_pack_names_the_current_contract() -> None:
    from app.modules.record_index.packs import DOMAIN_PACK_CONTRACT_VERSION

    pack = _Pack("support_desk", DOMAIN_PACK_CONTRACT_VERSION,
                 [pack_attribute("support_desk", "custom.phase", "Phase", PackType.KEYWORD)])
    assert check_pack(pack) == []
    registry = packs.PackRegistry()
    registry.register(pack)  # type: ignore[arg-type]
    assert [a.key for a in registry.attributes("org")] == ["*/custom.phase"]


def test_a_key_in_the_reserved_core_namespace_is_dropped_unless_its_origin_is_core(
        caplog: pytest.LogCaptureFixture) -> None:
    current = _Pack("support_desk", "1.1", [pack_attribute("support_desk", "core.x", "X", PackType.KEYWORD)])
    legacy = _Pack("legacy", "1.0", [pack_attribute("legacy", "core.x", "X", PackType.KEYWORD)])
    named_core = _Pack("core", "1.0", [pack_attribute("core", "core.y", "Y", PackType.KEYWORD)])
    for p in (current, legacy, named_core):
        assert check_pack(p) == []
    # No pack named core is registered: the reserved name still owns its namespace.
    registry = packs.PackRegistry()
    for p in (current, legacy):
        registry.register(p)  # type: ignore[arg-type]
    with caplog.at_level(logging.WARNING):
        assert registry.attributes("org") == []
    for origin in ("pack:support_desk", "pack:legacy"):
        logged_line(caplog.records, logging.WARNING, "*/core.x", origin, "namespace")
    with_core = packs.PackRegistry()
    for p in (current, legacy, named_core):
        with_core.register(p)  # type: ignore[arg-type]
    assert [(a.key, a.origin) for a in with_core.attributes("org")] == [("*/core.y", "pack:core")]


def test_a_1_0_key_in_a_registered_packs_namespace_is_refused_whatever_the_order(
        caplog: pytest.LogCaptureFixture) -> None:
    legacy = _Pack("legacy", "1.0", [pack_attribute("legacy", "billing.tier", "Tier", PackType.KEYWORD),
                                     pack_attribute("legacy", "other.x", "X", PackType.KEYWORD)])
    billing = _Pack("billing", "1.1", [pack_attribute("billing", "tier", "Tier", PackType.NUMBER, namespaced=True)])
    for order in ((legacy, billing), (billing, legacy)):
        registry = packs.PackRegistry()
        for p in order:
            registry.register(p)  # type: ignore[arg-type]
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            got = [(a.key, a.origin) for a in registry.attributes("org")]
        assert sorted(got) == [("*/billing.tier", "pack:billing"), ("*/other.x", "pack:legacy")]
        logged_line(caplog.records, logging.WARNING, "billing.tier", "namespace")


# ---- a pointed generation with missing pages is not read as an empty scope -------------------------------------

def test_a_save_over_a_generation_with_missing_pages_raises_and_keeps_the_pointer() -> None:
    from app.modules.attributes.catalog_store import CatalogUnreadable

    config = _Config()
    store = GenerationalCatalogStore(config)  # type: ignore[arg-type]
    asyncio.run(store.save_scope("org", "j-1", [_d("x")]))
    pointer_keys = [k for k in config.values if k.startswith(V2_ROOT) and "/g/" not in k]
    pointers_before = {k: json.dumps(config.values[k], sort_keys=True) for k in pointer_keys}
    for key in [k for k in config.values if k.startswith(V2_ROOT) and "/g/" in k]:
        del config.values[key]
    # Another process's store: this one has the generation cached from its own save.
    with pytest.raises(CatalogUnreadable):
        asyncio.run(GenerationalCatalogStore(config).save_scope("org", "j-1", [_d("x", label="Renamed")]))  # type: ignore[arg-type]
    assert {k: json.dumps(config.values[k], sort_keys=True) for k in pointer_keys} == pointers_before
