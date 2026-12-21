"""Catalog writes: fail-closed write order, a bounded pointer, an over-long key dropped not fatal, parsed pack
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
from app.modules.record_index.catalog import definitions_from_rows
from app.modules.record_index.pack_api import AttributeType as PackType
from app.modules.record_index.pack_api import KindRule, check_pack, pack_attribute
from app.modules.record_index.stores import CATALOG_ROOT, StoreWriteFailed
from tests.support.in_memory_config import InMemoryConfigService


class _Config(InMemoryConfigService):
    def __init__(self) -> None:
        super().__init__()
        self.fail_v1 = False
        self.crash_on_swap = False

    async def set_config(self, key: str, value: Any, **kw: Any) -> bool:  # noqa: ANN401
        if self.fail_v1 and key.startswith(CATALOG_ROOT):
            return False
        return await super().set_config(key, value, **kw)

    async def compare_and_set_config(self, key: str, expected: Any, value: Any) -> bool:  # noqa: ANN401
        if self.crash_on_swap:
            raise RuntimeError("process died before the swap")
        return await super().compare_and_set_config(key, expected, value)


def _d(field_id: str = "cf1", **kw: Any) -> AttributeDefinition:  # noqa: ANN401
    base: dict[str, Any] = {"key": f"j-1/{field_id}", "label": "Field", "type": AttributeType.KEYWORD,
                            "connector_name": "JIRA", "connector_id": "j-1"}
    base.update(kw)
    return AttributeDefinition(**base)


def _v1_keys(config: _Config) -> dict[str, bool]:
    out: dict[str, bool] = {}
    for key, value in config.values.items():
        if key.startswith(f"{CATALOG_ROOT}/org/j-1/"):
            out.update({d.key: d.row_only for d in definitions_from_rows(value)})
    return out


def _v2(config: _Config) -> dict[str, bool]:
    return {d.key: d.row_only for d in asyncio.run(GenerationalCatalogStore(config).load("org"))}  # type: ignore[arg-type]


# ---- the v1 write that narrows access lands before the v2 swap -------------------------------------------------

def test_a_failed_v1_write_leaves_the_v2_pointer_where_it_was() -> None:
    config = _Config()
    store = GenerationalCatalogStore(config)  # type: ignore[arg-type]
    asyncio.run(store.save_scope("org", "j-1", [_d("x"), _d("y")]))
    config.fail_v1 = True
    with pytest.raises(StoreWriteFailed):
        asyncio.run(store.save_scope("org", "j-1", [_d("x", row_only=True), _d("y")]))
    assert _v2(config) == {"j-1/x": False, "j-1/y": False}


def test_a_crash_before_the_swap_never_leaves_v1_listing_a_field_v2_is_making_row_only() -> None:
    config = _Config()
    store = GenerationalCatalogStore(config)  # type: ignore[arg-type]
    asyncio.run(store.save_scope("org", "j-1", [_d("x"), _d("y")]))
    config.crash_on_swap = True
    with pytest.raises(RuntimeError):
        asyncio.run(store.save_scope("org", "j-1", [_d("x", row_only=True), _d("y")]))
    assert _v1_keys(config) == {"j-1/y": False}


def test_a_field_made_plain_reaches_v1_only_after_the_swap() -> None:
    config = _Config()
    store = GenerationalCatalogStore(config)  # type: ignore[arg-type]
    asyncio.run(store.save_scope("org", "j-1", [_d("x", row_only=True), _d("y")]))
    config.crash_on_swap = True
    with pytest.raises(RuntimeError):
        asyncio.run(store.save_scope("org", "j-1", [_d("x"), _d("y")]))
    assert _v1_keys(config) == {"j-1/y": False}
    config.crash_on_swap = False
    asyncio.run(store.save_scope("org", "j-1", [_d("x"), _d("y")]))
    assert _v1_keys(config) == {"j-1/x": False, "j-1/y": False}


class _Interleaved(_Config):
    """Runs ``between`` once, in the save under test: right after its first pointer swap, with ``on_pointer_read`` right
    after its first pointer read, or with ``on_v1_write`` right before its first v1 write."""

    def __init__(self) -> None:
        super().__init__()
        self.between: Any = None
        self.on_pointer_read = False
        self.on_v1_write = False

    async def _fire(self) -> None:
        between, self.between = self.between, None
        if between is not None:
            await between()

    async def compare_and_set_config(self, key: str, expected: Any, value: Any) -> bool:  # noqa: ANN401
        swapped = await super().compare_and_set_config(key, expected, value)
        if swapped and not self.on_pointer_read and not self.on_v1_write:
            await self._fire()
        return swapped

    async def set_config(self, key: str, value: Any, **kw: Any) -> bool:  # noqa: ANN401
        if self.on_v1_write and key.startswith(CATALOG_ROOT):
            self.on_v1_write = False
            await self._fire()
        return await super().set_config(key, value, **kw)

    async def get_config(self, key: str, default: Any = None, use_cache: bool = True, **kw: Any) -> Any:  # noqa: ANN401
        value = await super().get_config(key, default, use_cache, **kw)
        if self.on_pointer_read and key.endswith("/pointer"):
            self.on_pointer_read = False
            await self._fire()
        return value


def test_a_save_that_opened_a_field_does_not_reopen_it_in_v1_after_a_later_save_closed_it() -> None:
    config = _Interleaved()
    asyncio.run(GenerationalCatalogStore(config).save_scope("org", "j-1", [_d("x", row_only=True), _d("y")]))  # type: ignore[arg-type]

    async def close_x() -> None:
        await GenerationalCatalogStore(config).save_scope("org", "j-1", [_d("x", row_only=True), _d("y")])  # type: ignore[arg-type]

    config.between = close_x
    asyncio.run(GenerationalCatalogStore(config).save_scope("org", "j-1", [_d("x"), _d("y")]))  # type: ignore[arg-type]
    assert _v2(config) == {"j-1/x": True, "j-1/y": False}
    assert _v1_keys(config) == {"j-1/y": False}


def test_an_unchanged_save_does_not_reopen_in_v1_a_field_a_concurrent_save_closed() -> None:
    config = _Interleaved()
    asyncio.run(GenerationalCatalogStore(config).save_scope("org", "j-1", [_d("x"), _d("y")]))  # type: ignore[arg-type]

    async def close_x() -> None:
        await GenerationalCatalogStore(config).save_scope("org", "j-1", [_d("x", row_only=True), _d("y")])  # type: ignore[arg-type]

    config.between, config.on_pointer_read = close_x, True
    asyncio.run(GenerationalCatalogStore(config).save_scope("org", "j-1", [_d("x"), _d("y")]))  # type: ignore[arg-type]
    assert _v2(config) == {"j-1/x": True, "j-1/y": False}
    assert _v1_keys(config) == {"j-1/y": False}


@pytest.mark.parametrize("moment", ["on_pointer_read", "on_v1_write"])
def test_a_save_that_dies_before_its_swap_does_not_reopen_in_v1_a_field_a_concurrent_save_closed(moment: str) -> None:
    config = _Interleaved()
    asyncio.run(GenerationalCatalogStore(config).save_scope("org", "j-1", [_d("x"), _d("y")]))  # type: ignore[arg-type]

    async def close_x_then_kill_the_first_save() -> None:
        await GenerationalCatalogStore(config).save_scope("org", "j-1", [_d("x", row_only=True), _d("y")])  # type: ignore[arg-type]
        config.crash_on_swap = True

    config.between = close_x_then_kill_the_first_save
    setattr(config, moment, True)
    with pytest.raises(RuntimeError, match="process died"):
        asyncio.run(GenerationalCatalogStore(config).save_scope("org", "j-1", [_d("x", label="Renamed"), _d("y")]))  # type: ignore[arg-type]
    assert _v2(config) == {"j-1/x": True, "j-1/y": False}
    assert _v1_keys(config) == {"j-1/y": False}


# ---- the pointer stays bounded whatever the key count and churn ------------------------------------------------

def _pointer(config: _Config) -> dict[str, Any]:
    return config.values[f"{V2_ROOT}/org/j-1/pointer"]


@pytest.mark.timeout(180)
def test_the_pointer_and_pages_stay_under_the_page_bound_at_20k_keys_of_512_chars() -> None:
    width = keys.MAX_KEY_CHARS - len("j-1/") - 5
    many = [_d(f"{n:05d}" + "k" * width) for n in range(20_000)]
    assert len(many[0].key) == keys.MAX_KEY_CHARS
    config = _Config()
    store = GenerationalCatalogStore(config, write_v1=False)  # type: ignore[arg-type]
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
    refused = [r for r in caplog.records if r.getMessage() == "attribute_catalog.keys_refused"]
    assert len(refused) == 1 and getattr(refused[0], "refused", None) == 1
    assert getattr(refused[0], "target_org_id", None) == "org"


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


def test_1_1_keeps_the_namespace_rule() -> None:
    pack = _Pack("support_desk", "1.1", [pack_attribute("support_desk", "sla.hours", "SLA", PackType.NUMBER)])
    assert check_pack(pack) != []


def test_a_1_0_key_in_a_registered_packs_namespace_is_refused_whatever_the_order(
        caplog: pytest.LogCaptureFixture) -> None:
    legacy = _Pack("legacy", "1.0", [pack_attribute("legacy", "billing.tier", "Tier", PackType.KEYWORD),
                                     pack_attribute("legacy", "other.x", "X", PackType.KEYWORD)])
    billing = _Pack("billing", "1.1", [pack_attribute("billing", "tier", "Tier", PackType.NUMBER, namespaced=True)])
    for order in ((legacy, billing), (billing, legacy)):
        registry = packs.PackRegistry()
        for p in order:
            registry.register(p)  # type: ignore[arg-type]
        got = [(a.key, a.origin) for a in registry.attributes("org")]
        assert sorted(got) == [("*/billing.tier", "pack:billing"), ("*/other.x", "pack:legacy")]
    assert any("namespace" in r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)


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
