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
from tests.support.log_capture import logged_line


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
        # Only a swap that publishes a generation; a save's record of the keys it is closing comes before its narrowing.
        publishes = expected is None or expected.get("gen") != value.get("gen")
        if self.crash_on_swap and publishes:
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


class _DiesAfterSwap(_Config):
    """Runs ``on_page_write`` once, right after the first v2 generation page lands, and dies right after the next pointer
    swap that publishes a generation once ``die_after_swap`` is set."""

    def __init__(self) -> None:
        super().__init__()
        self.on_page_write: Any = None
        self.die_after_swap = False

    async def _page_written(self, key: str) -> None:
        if f"{V2_ROOT}/" in key and "/g/" in key and self.on_page_write is not None:
            hook, self.on_page_write = self.on_page_write, None
            await hook()

    async def set_config(self, key: str, value: Any, **kw: Any) -> bool:  # noqa: ANN401
        saved = await super().set_config(key, value, **kw)
        await self._page_written(key)
        return saved

    async def create_config_if_absent(self, key: str, value: Any, **kw: Any) -> bool:  # noqa: ANN401
        created = await super().create_config_if_absent(key, value, **kw)
        await self._page_written(key)
        return created

    async def compare_and_set_config(self, key: str, expected: Any, value: Any) -> bool:  # noqa: ANN401
        swapped = await super().compare_and_set_config(key, expected, value)
        if swapped and self.die_after_swap and expected is not None and value.get("gen") != expected.get("gen"):
            raise RuntimeError("process died after the swap")
        return swapped


def test_an_unchanged_save_between_a_narrowing_and_its_swap_cannot_leave_v1_open_when_the_closer_dies() -> None:
    config = _DiesAfterSwap()
    asyncio.run(GenerationalCatalogStore(config).save_scope("org", "j-1", [_d("x"), _d("y")]))  # type: ignore[arg-type]

    async def unchanged_save() -> None:
        # Its digest matches the pointer, so it only rewrites v1 from the generation the pointer names.
        await GenerationalCatalogStore(config).save_scope("org", "j-1", [_d("x"), _d("y")])  # type: ignore[arg-type]
        config.die_after_swap = True

    config.on_page_write = unchanged_save
    with pytest.raises(RuntimeError, match="died after the swap"):
        asyncio.run(GenerationalCatalogStore(config).save_scope("org", "j-1", [_d("x", row_only=True), _d("y")]))  # type: ignore[arg-type]
    assert _v2(config) == {"j-1/x": True, "j-1/y": False}
    assert _v1_keys(config) == {"j-1/y": False}
    # The next save that publishes drops the in-flight record, and v1 follows v2 again.
    config.die_after_swap = False
    asyncio.run(GenerationalCatalogStore(config).save_scope("org", "j-1", [_d("x"), _d("y")]))  # type: ignore[arg-type]
    assert _v1_keys(config) == {"j-1/x": False, "j-1/y": False}
    assert "closing" not in config.values[f"{V2_ROOT}/org/j-1/pointer"]


def _many(n: int, **kw: Any) -> list[AttributeDefinition]:  # noqa: ANN401
    return [_d(f"customfield_{i:05d}_" + "w" * 40, **kw) for i in range(n)]


def test_a_closing_list_past_its_budget_is_written_as_every_key() -> None:
    from app.modules.attributes.catalog_store import CATALOG_CLOSING_MAX_STORED_BYTES

    config = _DiesAfterSwap()
    store = GenerationalCatalogStore(config)  # type: ignore[arg-type]
    asyncio.run(store.save_scope("org", "j-1", [*_many(800), _d("plain")]))
    marks: list[list[str]] = []
    real = config.compare_and_set_config

    async def record(key: str, expected: Any, value: Any) -> bool:  # noqa: ANN401
        if expected is not None and value.get("gen") == expected.get("gen"):
            marks.append(value["closing"])
            assert stored_page_bytes(value["closing"]) <= CATALOG_CLOSING_MAX_STORED_BYTES
        return await real(key, expected, value)

    config.compare_and_set_config = record  # type: ignore[method-assign]
    asyncio.run(store.save_scope("org", "j-1", [*_many(800, row_only=True), _d("plain")]))
    assert marks == [["*"]]
    assert _v1_keys(config) == {"j-1/plain": False}
    assert "closing" not in config.values[f"{V2_ROOT}/org/j-1/pointer"]


def test_a_closing_list_within_its_budget_names_the_keys() -> None:
    config = _DiesAfterSwap()
    store = GenerationalCatalogStore(config)  # type: ignore[arg-type]
    asyncio.run(store.save_scope("org", "j-1", [_d("x"), _d("y")]))

    async def look() -> None:
        assert config.values[f"{V2_ROOT}/org/j-1/pointer"]["closing"] == ["j-1/x"]

    config.on_page_write = look
    asyncio.run(store.save_scope("org", "j-1", [_d("x", row_only=True), _d("y")]))
    assert config.on_page_write is None


def test_every_v1_write_leaves_out_every_key_while_closing_stands_for_all_of_them() -> None:
    config = _DiesAfterSwap()
    asyncio.run(GenerationalCatalogStore(config).save_scope("org", "j-1", [*_many(800), _d("plain")]))  # type: ignore[arg-type]
    during: dict[str, bool] = {}

    async def unchanged_save() -> None:
        await GenerationalCatalogStore(config).save_scope("org", "j-1", [*_many(800), _d("plain")])  # type: ignore[arg-type]
        during.update(_v1_keys(config))

    config.on_page_write = unchanged_save
    asyncio.run(GenerationalCatalogStore(config).save_scope("org", "j-1", [*_many(800, row_only=True), _d("plain")]))  # type: ignore[arg-type]
    assert config.on_page_write is None and during == {}
    assert _v1_keys(config) == {"j-1/plain": False}


class _Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


def test_a_save_stalled_past_the_publish_deadline_starts_over_rather_than_publish_a_collected_generation() -> None:
    from app.modules.attributes.catalog_store import CATALOG_GC_GRACE_S

    config, clock = _DiesAfterSwap(), _Clock()
    store = GenerationalCatalogStore(config, clock=clock, write_v1=False)  # type: ignore[arg-type]
    asyncio.run(store.save_scope("org", "j-1", [_d("x")]))

    async def stall_while_another_process_collects() -> None:
        clock.now += CATALOG_GC_GRACE_S + 1
        await GenerationalCatalogStore(config, clock=clock, write_v1=False).collect("org", "j-1")  # type: ignore[arg-type]

    config.on_page_write = stall_while_another_process_collects
    asyncio.run(store.save_scope("org", "j-1", [_d("x"), _d("y")]))
    assert {d.key for d in asyncio.run(store.load_scope("org", "j-1"))} == {"j-1/x", "j-1/y"}


def test_a_swap_that_outlasts_the_grace_puts_back_the_pages_collect_deleted_under_it() -> None:
    from app.modules.attributes.catalog_store import CATALOG_GC_GRACE_S

    class _SlowSwap(_DiesAfterSwap):
        before_swap: Any = None

        async def compare_and_set_config(self, key: str, expected: Any, value: Any) -> bool:  # noqa: ANN401
            if self.before_swap is not None and expected is not None and value.get("gen") != expected.get("gen"):
                hook, self.before_swap = self.before_swap, None
                await hook()
            return await super().compare_and_set_config(key, expected, value)

    config, clock = _SlowSwap(), _Clock()
    store = GenerationalCatalogStore(config, clock=clock, write_v1=False)  # type: ignore[arg-type]
    asyncio.run(store.save_scope("org", "j-1", [_d("x")]))

    async def stall_in_the_swap_while_another_process_collects() -> None:
        clock.now += CATALOG_GC_GRACE_S + 1
        assert await GenerationalCatalogStore(config, clock=clock, write_v1=False).collect("org", "j-1") > 0  # type: ignore[arg-type]

    config.before_swap = stall_in_the_swap_while_another_process_collects
    asyncio.run(store.save_scope("org", "j-1", [_d("x"), _d("y")]))
    fresh = GenerationalCatalogStore(config, clock=clock, write_v1=False)  # type: ignore[arg-type]
    assert {d.key for d in asyncio.run(fresh.load_scope("org", "j-1"))} == {"j-1/x", "j-1/y"}


def test_collect_spares_a_generation_a_stalled_save_published_after_collect_read_the_pointer() -> None:
    from app.modules.attributes.catalog_store import CATALOG_GC_GRACE_S

    config, clock = _Config(), _Clock()
    store = GenerationalCatalogStore(config, clock=clock, write_v1=False)  # type: ignore[arg-type]
    asyncio.run(store.save_scope("org", "j-1", [_d("x")]))
    pointer_key = f"{V2_ROOT}/org/j-1/pointer"
    stale_pointer = dict(config.values[pointer_key])
    asyncio.run(store.save_scope("org", "j-1", [_d("x"), _d("y")]))
    published = config.values[pointer_key]
    clock.now += 3 * CATALOG_GC_GRACE_S
    reads = {"n": 0}
    real_get = config.get_config

    async def first_pointer_read_is_stale(key: str, *a: Any, **kw: Any) -> Any:  # noqa: ANN401
        if key == pointer_key and reads["n"] == 0:
            reads["n"] += 1
            return {**stale_pointer, "retired": []}
        return await real_get(key, *a, **kw)

    config.get_config = first_pointer_read_is_stale  # type: ignore[method-assign]
    asyncio.run(store.collect("org", "j-1"))
    config.get_config = real_get  # type: ignore[method-assign]
    assert config.values[pointer_key] == published
    assert {d.key for d in asyncio.run(store.load_scope("org", "j-1"))} == {"j-1/x", "j-1/y"}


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
