"""The v1 seal of the attribute catalog, as cases any configuration service runs: the in-memory store in
``tests/unit/modules/attributes/test_catalog_v1_seal.py``, Redis and etcd in ``tests/integration/kv/test_catalog_seal_it.py``
and PostgreSQL in ``tests/integration/pg_runtime/test_catalog_seal_pg.py``.

The v1-only build is the frozen code of ``V1_FIRST_COMMIT`` (``tests/unit/modules/attributes/fixtures/v1_store_c2c731c5.py``),
so a case proves what that build does to a sealed scope, not what today's code would. Each case takes a fresh org id,
so cases on a shared server never see each other's keys.
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

import pytest

from app.modules.attributes import catalog_store as cs
from app.modules.attributes.catalog_store import (
    V1_ROOT,
    V1_SEAL,
    V1_SEAL_VALUE,
    V2_ROOT,
    CatalogRolledBack,
    GenerationalCatalogStore,
)
from app.modules.attributes.definition import (
    AttributeDefinition,
    AttributeType,
    Visibility,
)
from tests.support.log_capture import logged_line
from tests.unit.modules.attributes.fixtures import v1_store_c2c731c5 as frozen

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

SCOPE = "j-1"
_WRITES = frozenset({"set_config", "create_config_if_absent", "compare_and_set_config", "delete_config",
                     "delete_config_if_unchanged", "update_config", "write_config_if_unchanged"})


class Hooked:
    """A configuration service whose calls pass through, counting writes, with a hook before a chosen call."""

    def __init__(self, inner: Any) -> None:  # noqa: ANN401
        self._inner = inner
        self.writes: list[tuple[str, str]] = []
        self.before: dict[str, Callable[[str], Awaitable[None]]] = {}

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        method = getattr(self._inner, name)
        if not callable(method):
            return method

        async def call(key: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            hook = self.before.get(name)
            if hook is not None:
                await hook(key)
            if name in _WRITES:
                self.writes.append((name, key))
            return await method(key, *args, **kwargs)

        return call


class _ThatBuildsConfig:
    """The configuration service as the frozen build called it: its ``set_config`` overwrote a stored value (refusing a
    blind overwrite came later). Everything else passes through."""

    def __init__(self, inner: Any) -> None:  # noqa: ANN401
        self._inner = inner

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        return getattr(self._inner, name)

    async def set_config(self, key: str, value: Any) -> bool:  # noqa: ANN401
        return await self._inner.update_config(key, lambda _current: value)


def v1_build(config: Any) -> frozen.ConfigCatalogStore:  # noqa: ANN401
    """The frozen v1-only build's catalog store, saving and loading through ``config``."""
    return frozen.ConfigCatalogStore(_ThatBuildsConfig(config))


def defs(*fields: str, label: str = "Field", restricted: frozenset[str] = frozenset()) -> list[AttributeDefinition]:
    return [AttributeDefinition(key=f"{SCOPE}/{f}", label=f"{label} {f}", type=AttributeType.NUMBER,
                                connector_name="JIRA", connector_id=SCOPE,
                                visibility=Visibility.RESTRICTED if f in restricted else Visibility.RECORD)
            for f in fields]


def frozen_defs(*fields: str, label: str = "Old") -> list[frozen.AttributeDefinition]:
    return [frozen.AttributeDefinition(key=f"{SCOPE}/{f}", label=f"{label} {f}", type=frozen.AttributeType.KEYWORD,
                                       connector_name="JIRA", connector_id=SCOPE) for f in fields]


def v1_dir(org: str) -> str:
    return f"{V1_ROOT}/{org}/{SCOPE}/"


def pointer_key(org: str) -> str:
    return f"{V2_ROOT}/{org}/{SCOPE}/pointer"


async def v1_keys(config: Any, org: str) -> set[str]:  # noqa: ANN401
    return set(await config.list_keys_in_directory(v1_dir(org)))


async def assert_sealed(config: Any, org: str) -> None:  # noqa: ANN401
    assert await v1_keys(config, org) == {v1_dir(org) + V1_SEAL}, "the v1 directory is not exactly the seal"
    assert await config.get_config(v1_dir(org) + V1_SEAL, use_cache=False) == V1_SEAL_VALUE
    assert (await config.get_config(pointer_key(org), use_cache=False)).get("v1_sealed") is True


async def epochs(config: Any, org: str) -> dict[str, int]:  # noqa: ANN401
    loaded = await GenerationalCatalogStore(config).load_scope(org, SCOPE)
    return {d.key: d.key_epoch for d in loaded}


@contextmanager
def captured() -> Iterator[list[logging.LogRecord]]:
    records: list[logging.LogRecord] = []
    handler = logging.Handler(logging.DEBUG)
    handler.emit = records.append  # type: ignore[method-assign]
    log = logging.getLogger(cs.__name__)
    level = log.level
    log.addHandler(handler)
    log.setLevel(logging.DEBUG)
    try:
        yield records
    finally:
        log.removeHandler(handler)
        log.setLevel(level)


# ---------------------------------------------------------------- cases


async def no_save_writes_a_v1_page(config: Any, org: str) -> None:  # noqa: ANN401
    """Every save leaves the v1 directory holding the seal alone: a new scope, a changed scope, a scope v1 held, and
    a save whose pointer read after its swap fails."""
    store = GenerationalCatalogStore(config)
    await store.save_scope(org, SCOPE, defs("a", "b"))
    await assert_sealed(config, org)
    await store.save_scope(org, SCOPE, defs("a", "c"))
    await assert_sealed(config, org)

    other = f"{org}-v1"
    await v1_build(config).save_scope(other, SCOPE, frozen_defs("a", "b"))
    await store.save_scope(other, SCOPE, defs("a", "b"))
    await assert_sealed(config, other)

    hooked = Hooked(config)
    swapped: list[str] = []

    async def fail_after_swap(key: str) -> None:
        if key == pointer_key(org) and swapped:
            raise ConnectionError("store down")

    async def count(key: str) -> None:
        swapped.append(key)

    hooked.before["compare_and_set_config"] = count
    hooked.before["get_config"] = fail_after_swap
    with pytest.raises(ConnectionError):
        await GenerationalCatalogStore(hooked).save_scope(org, SCOPE, defs("a", "d"))
    await assert_sealed(config, org)


async def a_sealed_scope_reads_as_no_definitions_in_v1(config: Any, org: str) -> None:  # noqa: ANN401
    await GenerationalCatalogStore(config).save_scope(org, SCOPE, defs("a", "b"))
    assert await v1_build(config).load(org) == []


async def a_v1_save_after_v2_makes_the_scope_unreadable(config: Any, org: str, how: str) -> None:  # noqa: ANN401
    """``how``: the v1 build saves the scope with definitions, with none, or unchanged (what it already read)."""
    store = GenerationalCatalogStore(config)
    await store.save_scope(org, SCOPE, defs("a", "b"))
    v1 = v1_build(config)
    if how == "with":
        await v1.save_scope(org, SCOPE, frozen_defs("a", "x"))
    elif how == "none":
        await v1.save_scope(org, SCOPE, [])
    else:
        await v1.save_scope(org, SCOPE, await v1.load(org))
    assert v1_dir(org) + V1_SEAL not in await v1_keys(config, org), "the v1 save left the seal"
    with pytest.raises(CatalogRolledBack):
        await GenerationalCatalogStore(config).load(org)
    with pytest.raises(CatalogRolledBack):
        await GenerationalCatalogStore(config).load_scopes(org, [SCOPE])


async def the_next_save_heals_a_rolled_back_scope(config: Any, org: str) -> None:  # noqa: ANN401
    """It logs the v1 write, publishes although its definitions did not change, raises every key's epoch above the old
    generation's highest, and seals again."""
    store = GenerationalCatalogStore(config)
    await store.save_scope(org, SCOPE, defs("a", "b"))
    await store.save_scope(org, SCOPE, defs("a", "b", restricted=frozenset({"b"})))
    before = await epochs(config, org)
    old_gen = (await config.get_config(pointer_key(org), use_cache=False))["gen"]
    await v1_build(config).save_scope(org, SCOPE, frozen_defs("a", "b"))

    with captured() as records:
        await GenerationalCatalogStore(config).save_scope(org, SCOPE, defs("a", "b", restricted=frozenset({"b"})))
    line = logged_line(records, logging.WARNING, "attribute_catalog.v1_write_after_v2")
    assert line.__dict__.get("target_org_id") == org and line.__dict__.get("scope") == SCOPE
    assert line.__dict__.get("pages") == 1
    pointer = await config.get_config(pointer_key(org), use_cache=False)
    assert pointer["gen"] != old_gen, "a digest match on a rolled-back scope published nothing"
    after = await epochs(config, org)
    assert set(after) == set(before)
    assert min(after.values()) > max(before.values()), (before, after)
    await assert_sealed(config, org)
    assert {d.key for d in await GenerationalCatalogStore(config).load(org)} == {f"{SCOPE}/a", f"{SCOPE}/b"}


async def a_v1_page_written_during_the_heal_survives_and_the_next_save_finds_it(config: Any, org: str) -> None:  # noqa: ANN401
    store = GenerationalCatalogStore(config)
    await store.save_scope(org, SCOPE, defs("a"))
    v1 = v1_build(config)
    await v1.save_scope(org, SCOPE, frozen_defs("a"))

    hooked = Hooked(config)

    async def v1_write_before_the_swap(key: str) -> None:
        if key == pointer_key(org):
            hooked.before.pop("compare_and_set_config")
            await v1.save_scope(org, SCOPE, frozen_defs("a", label="Newer"))

    hooked.before["compare_and_set_config"] = v1_write_before_the_swap
    await GenerationalCatalogStore(hooked).save_scope(org, SCOPE, defs("a"))
    page = v1_dir(org) + "00000"
    assert await v1_keys(config, org) == {page, v1_dir(org) + V1_SEAL}, "the page written since was deleted"
    assert frozen.definitions_from_rows(await config.get_config(page, use_cache=False))[0].label == "Newer a"
    with pytest.raises(CatalogRolledBack):
        await GenerationalCatalogStore(config).load(org)

    with captured() as records:
        await GenerationalCatalogStore(config).save_scope(org, SCOPE, defs("a"))
    logged_line(records, logging.WARNING, "attribute_catalog.v1_write_after_v2")
    await assert_sealed(config, org)
    assert [d.key for d in await GenerationalCatalogStore(config).load(org)] == [f"{SCOPE}/a"]


async def an_unchanged_save_on_a_sealed_scope_writes_nothing(config: Any, org: str) -> None:  # noqa: ANN401
    await GenerationalCatalogStore(config).save_scope(org, SCOPE, defs("a", "b"))
    hooked = Hooked(config)
    await GenerationalCatalogStore(hooked).save_scope(org, SCOPE, list(reversed(defs("a", "b"))))
    assert hooked.writes == []


async def an_unchanged_save_on_a_sealed_scope_collects_a_generation_past_its_grace(config: Any, org: str) -> None:  # noqa: ANN401
    """Unchanged syncs are the usual save of a settled scope: they still delete the generations no reader can be on."""
    clock = [1_000_000.0]
    await GenerationalCatalogStore(config, clock=lambda: clock[0]).save_scope(org, SCOPE, defs("a"))
    first = (await config.get_config(pointer_key(org), use_cache=False))["gen"]
    await GenerationalCatalogStore(config, clock=lambda: clock[0]).save_scope(org, SCOPE, defs("a", "b"))
    generations = f"{V2_ROOT}/{org}/{SCOPE}/g/"
    assert any(k.startswith(f"{generations}{first}/") for k in await config.list_keys_in_directory(generations))

    clock[0] += cs.CATALOG_GC_GRACE_S + 1
    await GenerationalCatalogStore(config, clock=lambda: clock[0]).save_scope(org, SCOPE, defs("a", "b"))
    assert not any(k.startswith(f"{generations}{first}/") for k in await config.list_keys_in_directory(generations))
    await assert_sealed(config, org)


async def a_save_whose_mark_loses_to_a_collect_fence_still_ends_sealed(config: Any, org: str) -> None:  # noqa: ANN401
    """A collect that fences the pointer between the swap and the mark changes only ``fence``: the generation is still
    current, so the save marks it on the fenced pointer rather than returning with the scope unsealed."""
    await v1_build(config).save_scope(org, SCOPE, frozen_defs("a"))
    hooked = Hooked(config)
    seal_key = v1_dir(org) + V1_SEAL

    async def fence(key: str) -> None:
        if key == seal_key:
            pointer = await config.get_config(pointer_key(org), use_cache=False)
            fenced = {**pointer, "fence": int(pointer.get("fence", 0)) + 1}
            assert await config.compare_and_set_config(pointer_key(org), pointer, fenced)

    hooked.before["create_config_if_absent"] = fence
    await GenerationalCatalogStore(hooked).save_scope(org, SCOPE, defs("a", "b"))
    await assert_sealed(config, org)
    assert (await config.get_config(pointer_key(org), use_cache=False))["fence"] == 1

async def a_save_whose_mark_keeps_losing_raises_never_returns_unsealed(config: Any, org: str) -> None:  # noqa: ANN401
    """Registration takes a save that returned as a sealed scope: one that could not mark the seal says so."""
    await v1_build(config).save_scope(org, SCOPE, frozen_defs("a"))
    hooked = Hooked(config)
    swaps = [0]

    async def fence_after_the_publish(key: str) -> None:
        if key != pointer_key(org):
            return
        swaps[0] += 1
        if swaps[0] > 1:
            pointer = await config.get_config(pointer_key(org), use_cache=False)
            assert await config.compare_and_set_config(
                pointer_key(org), pointer, {**pointer, "fence": int(pointer.get("fence", 0)) + 1})

    hooked.before["compare_and_set_config"] = fence_after_the_publish
    with pytest.raises(cs.CatalogWriteConflict):
        await GenerationalCatalogStore(hooked).save_scope(org, SCOPE, defs("a", "b"))
    assert "v1_sealed" not in await config.get_config(pointer_key(org), use_cache=False)
    assert {d.key for d in await GenerationalCatalogStore(config).load(org)} == {f"{SCOPE}/a", f"{SCOPE}/b"}

async def a_save_whose_successor_is_still_unsealed_raises_never_returns(config: Any, org: str) -> None:  # noqa: ANN401
    """Save A published, then save B published another generation and died before its seal's mark. A's mark loses to
    B's pointer: A says so rather than returning as if the scope were sealed, and never marks B's generation."""
    await v1_build(config).save_scope(org, SCOPE, frozen_defs("a"))
    a = Hooked(config)
    seal_key = v1_dir(org) + V1_SEAL

    async def b_publishes_and_dies(key: str) -> None:
        if key != seal_key:
            return
        b = Hooked(config)

        async def dies_at_the_seal(k: str) -> None:
            if k == seal_key:
                raise ConnectionError("process died")

        b.before["create_config_if_absent"] = dies_at_the_seal
        with pytest.raises(ConnectionError):
            await GenerationalCatalogStore(b).save_scope(org, SCOPE, defs("a", "b", "c"))

    a.before["create_config_if_absent"] = b_publishes_and_dies
    with pytest.raises(cs.CatalogWriteConflict):
        await GenerationalCatalogStore(a).save_scope(org, SCOPE, defs("a", "b"))
    assert "v1_sealed" not in await config.get_config(pointer_key(org), use_cache=False)
    assert {d.key for d in await GenerationalCatalogStore(config).load(org)} == {f"{SCOPE}/{f}" for f in "abc"}
    await GenerationalCatalogStore(config).save_scope(org, SCOPE, defs("a", "b", "c"))
    await assert_sealed(config, org)

async def a_crash_between_the_swap_and_the_seal_leaves_the_scope_readable(config: Any, org: str) -> None:  # noqa: ANN401
    await v1_build(config).save_scope(org, SCOPE, frozen_defs("a"))
    hooked = Hooked(config)

    async def crash(key: str) -> None:
        raise ConnectionError("process died")

    hooked.before["delete_config_if_unchanged"] = crash
    with pytest.raises(ConnectionError):
        await GenerationalCatalogStore(hooked).save_scope(org, SCOPE, defs("a", "b"))
    assert "v1_sealed" not in await config.get_config(pointer_key(org), use_cache=False)
    assert {d.key for d in await GenerationalCatalogStore(config).load(org)} == {f"{SCOPE}/a", f"{SCOPE}/b"}

    with captured() as records:
        await GenerationalCatalogStore(config).save_scope(org, SCOPE, defs("a", "b"))
    assert not [r for r in records if r.getMessage() == "attribute_catalog.v1_write_after_v2"]
    await assert_sealed(config, org)


async def a_v1_scope_with_no_pointer_loads_and_its_first_save_seals_it(config: Any, org: str) -> None:  # noqa: ANN401
    await v1_build(config).save_scope(org, SCOPE, frozen_defs("a", "b"))
    store = GenerationalCatalogStore(config)
    assert {d.key for d in await store.load(org)} == {f"{SCOPE}/a", f"{SCOPE}/b"}
    await store.save_scope(org, SCOPE, defs("a", "b"))
    await assert_sealed(config, org)
    assert {d.key for d in await GenerationalCatalogStore(config).load(org)} == {f"{SCOPE}/a", f"{SCOPE}/b"}


async def an_unsealed_pointer_an_older_build_left_is_sealed_by_an_unchanged_save(config: Any, org: str) -> None:  # noqa: ANN401
    """What a build that still wrote v1 beside v2 leaves: v1 pages and a pointer with no seal, and maybe a ``closing``
    list. Not a v1 write after v2: the next save seals it without a new generation, and drops ``closing``."""
    await GenerationalCatalogStore(config).save_scope(org, SCOPE, defs("a"))
    pointer = await config.get_config(pointer_key(org), use_cache=False)
    older = {k: v for k, v in pointer.items() if k != "v1_sealed"} | {"closing": [f"{SCOPE}/a"]}
    assert await config.compare_and_set_config(pointer_key(org), pointer, older)
    await config.delete_config(v1_dir(org) + V1_SEAL)
    await v1_build(config).save_scope(org, SCOPE, frozen_defs("a"))

    assert [d.key for d in await GenerationalCatalogStore(config).load(org)] == [f"{SCOPE}/a"]
    with captured() as records:
        await GenerationalCatalogStore(config).save_scope(org, SCOPE, defs("a"))
    assert not [r for r in records if r.getMessage() == "attribute_catalog.v1_write_after_v2"]
    await assert_sealed(config, org)
    now = await config.get_config(pointer_key(org), use_cache=False)
    assert now["gen"] == pointer["gen"] and "closing" not in now


CASES: dict[str, Callable[..., Awaitable[None]]] = {
    "no_save_writes_a_v1_page": no_save_writes_a_v1_page,
    "a_sealed_scope_reads_as_no_definitions_in_v1": a_sealed_scope_reads_as_no_definitions_in_v1,
    "v1_save_with_definitions": lambda c, o: a_v1_save_after_v2_makes_the_scope_unreadable(c, o, "with"),
    "v1_save_with_none": lambda c, o: a_v1_save_after_v2_makes_the_scope_unreadable(c, o, "none"),
    "v1_save_unchanged": lambda c, o: a_v1_save_after_v2_makes_the_scope_unreadable(c, o, "unchanged"),
    "the_next_save_heals_a_rolled_back_scope": the_next_save_heals_a_rolled_back_scope,
    "a_v1_page_written_during_the_heal_survives": a_v1_page_written_during_the_heal_survives_and_the_next_save_finds_it,
    "an_unchanged_save_on_a_sealed_scope_writes_nothing": an_unchanged_save_on_a_sealed_scope_writes_nothing,
    "an_unchanged_save_on_a_sealed_scope_collects_a_generation_past_its_grace":
        an_unchanged_save_on_a_sealed_scope_collects_a_generation_past_its_grace,
    "a_save_whose_mark_loses_to_a_collect_fence_still_ends_sealed":
        a_save_whose_mark_loses_to_a_collect_fence_still_ends_sealed,
    "a_save_whose_mark_keeps_losing_raises_never_returns_unsealed":
        a_save_whose_mark_keeps_losing_raises_never_returns_unsealed,
    "a_save_whose_successor_is_still_unsealed_raises_never_returns":
        a_save_whose_successor_is_still_unsealed_raises_never_returns,
    "a_crash_between_the_swap_and_the_seal_leaves_the_scope_readable":
        a_crash_between_the_swap_and_the_seal_leaves_the_scope_readable,
    "a_v1_scope_with_no_pointer_loads_and_its_first_save_seals_it":
        a_v1_scope_with_no_pointer_loads_and_its_first_save_seals_it,
    "an_unsealed_pointer_an_older_build_left_is_sealed": an_unsealed_pointer_an_older_build_left_is_sealed_by_an_unchanged_save,
}
