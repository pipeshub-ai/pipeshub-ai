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
    V2_ROOT,
    CatalogRolledBack,
    CatalogUnreadable,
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
    """A configuration service whose calls pass through, recording every call and counting writes, with a hook before
    a chosen call."""

    def __init__(self, inner: Any) -> None:  # noqa: ANN401
        self._inner = inner
        self.calls: list[tuple[str, str]] = []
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
            self.calls.append((name, key))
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

    async def list_keys_in_directory(self, directory: str) -> list[str]:
        """Each key as that build asked for it: it compares them with the keys it wrote."""
        return [key[key.find(directory):] for key in await self._inner.list_keys_in_directory(directory)]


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
    return await listed(config, org, v1_dir(org))


async def listed(config: Any, org: str, directory: str) -> set[str]:  # noqa: ANN401
    """The keys under ``directory``; a service may list one with the organization's id ahead of it."""
    return {key.removeprefix(org) for key in await config.list_keys_in_directory(directory)}


def seal_key(org: str) -> str:
    return v1_dir(org) + V1_SEAL


async def seal_token(config: Any, org: str) -> object:  # noqa: ANN401
    value = await config.get_config(seal_key(org), use_cache=False)
    return value.get("seal") if isinstance(value, dict) else None


async def assert_sealed(config: Any, org: str) -> str:  # noqa: ANN401
    """The directory is exactly the seal, and the pointer is marked with the seal's token; returns the token."""
    assert await v1_keys(config, org) == {seal_key(org)}, "the v1 directory is not exactly the seal"
    value = await config.get_config(seal_key(org), use_cache=False)
    assert isinstance(value, dict) and value.get("v") == 2 and set(value) == {"v", "seal"}, value
    token = value["seal"]
    assert isinstance(token, str) and len(token) == 16, value
    assert (await config.get_config(pointer_key(org), use_cache=False)).get("v1_sealed") == token
    return token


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
    """The token seal is a mapping, never a list of rows: the frozen build reads it as no definitions, and its save of
    the scope deletes it."""
    await GenerationalCatalogStore(config).save_scope(org, SCOPE, defs("a", "b"))
    await assert_sealed(config, org)
    assert await v1_build(config).load(org) == []
    await v1_build(config).save_scope(org, SCOPE, [])
    assert await v1_keys(config, org) == set()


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
    assert any(k.startswith(f"{generations}{first}/") for k in await listed(config, org, generations))

    clock[0] += cs.CATALOG_GC_GRACE_S + 1
    await GenerationalCatalogStore(config, clock=lambda: clock[0]).save_scope(org, SCOPE, defs("a", "b"))
    assert not any(k.startswith(f"{generations}{first}/") for k in await listed(config, org, generations))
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

async def a_save_whose_successor_is_already_marked_returns(config: Any, org: str) -> None:  # noqa: ANN401
    """Save A published; save B published another generation and marked it before A's mark. A returns without marking
    and without a conflict: the scope is sealed with B's mark and reads B's definitions."""
    await v1_build(config).save_scope(org, SCOPE, frozen_defs("a"))
    a = Hooked(config)
    ran: list[str] = []

    async def b_publishes_and_marks(key: str) -> None:
        if key != seal_key(org):
            return
        a.before.pop("create_config_if_absent")
        await GenerationalCatalogStore(config).save_scope(org, SCOPE, defs("a", "b", "c"))
        ran.append(await assert_sealed(config, org))

    a.before["create_config_if_absent"] = b_publishes_and_marks
    await GenerationalCatalogStore(a).save_scope(org, SCOPE, defs("a", "b"))
    assert ran and await assert_sealed(config, org) == ran[0]
    assert {d.key for d in await GenerationalCatalogStore(config).load(org)} == {f"{SCOPE}/{f}" for f in "abc"}


async def a_heal_whose_successor_carries_the_same_mark_returns(config: Any, org: str) -> None:  # noqa: ANN401
    """A heal keeps the pointer's mark, deletes a v1 page left beside the seal and adopts that seal. Before its mark, a
    save that found the scope clean publishes another generation with the same mark. That successor is sealed: the heal
    returns rather than reporting a conflict, and leaves the successor's pointer as it is."""
    await GenerationalCatalogStore(config).save_scope(org, SCOPE, defs("a", "b"))
    token = await assert_sealed(config, org)
    # A v1 save that wrote its page and died before deleting the seal.
    assert await config.create_config_if_absent(v1_dir(org) + "00000", frozen.definitions_to_rows(frozen_defs("a")))
    hooked = Hooked(config)
    read: list[str] = []
    successor: list[dict[str, Any]] = []

    async def note_the_seal_read(key: str) -> None:
        if key == seal_key(org):
            read.append(key)

    async def a_clean_save_publishes_first(key: str) -> None:
        if key != pointer_key(org) or not read:
            return
        hooked.before.pop("compare_and_set_config")
        await GenerationalCatalogStore(config).save_scope(org, SCOPE, defs("a", "b", "c"))
        successor.append(await config.get_config(pointer_key(org), use_cache=False))

    hooked.before["read_config_for_update"] = note_the_seal_read
    hooked.before["compare_and_set_config"] = a_clean_save_publishes_first
    await GenerationalCatalogStore(hooked).save_scope(org, SCOPE, defs("a", "b"))
    assert successor and successor[0]["v1_sealed"] == token, "the clean save did not publish over the healed scope"
    assert await config.get_config(pointer_key(org), use_cache=False) == successor[0]
    assert await assert_sealed(config, org) == token
    assert {d.key for d in await GenerationalCatalogStore(config).load(org)} == {f"{SCOPE}/{f}" for f in "abc"}


async def a_heal_that_stops_before_its_seal_keeps_the_scope_refused(config: Any, org: str) -> None:  # noqa: ANN401
    """A save healing a rolled-back scope publishes, then dies before its seal is marked. The scope stays refused (the
    pointer keeps the mark the v1 write broke) rather than reading as a scope never sealed, so a v1 write in that gap
    is still seen: the next save logs it, raises the epochs again and seals."""
    await GenerationalCatalogStore(config).save_scope(org, SCOPE, defs("a", "b"))
    await v1_build(config).save_scope(org, SCOPE, frozen_defs("a"))
    hooked = Hooked(config)

    async def dies(key: str) -> None:
        raise ConnectionError("process died")

    hooked.before["delete_config_if_unchanged"] = dies
    with pytest.raises(ConnectionError):
        await GenerationalCatalogStore(hooked).save_scope(org, SCOPE, defs("a", "b"))
    for read in (lambda s: s.load_scope(org, SCOPE), lambda s: s.load(org)):
        with pytest.raises(CatalogRolledBack):
            await read(GenerationalCatalogStore(config))

    pointer = await config.get_config(pointer_key(org), use_cache=False)
    gen = f"{V2_ROOT}/{org}/{SCOPE}/g/{pointer['gen']}/00000"
    before = {str(row["key"]): int(row.get("_epoch", 0)) for row in await config.get_config(gen, use_cache=False)}
    await v1_build(config).save_scope(org, SCOPE, frozen_defs("a", "b", label="Gap"))
    await _rolled_back_then_healed(config, org, before)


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


async def a_rolled_back_scope_leaves_the_other_scopes_readable_by_scope(config: Any, org: str) -> None:  # noqa: ANN401
    """``load_by_scope`` names the rolled-back scope and still answers every other one, a v1-only scope with no pointer
    included; ``load`` still refuses the whole org."""
    store = GenerationalCatalogStore(config)
    other, legacy = "j-2", "j-3"
    await store.save_scope(org, SCOPE, defs("a"))
    await store.save_scope(org, other, [AttributeDefinition(key=f"{other}/b", label="B", type=AttributeType.NUMBER,
                                                            connector_name="JIRA", connector_id=other)])
    await v1_build(config).save_scope(org, legacy, [frozen.AttributeDefinition(
        key=f"{legacy}/c", label="C", type=frozen.AttributeType.KEYWORD, connector_name="JIRA", connector_id=legacy)])
    await v1_build(config).save_scope(org, SCOPE, frozen_defs("x"))

    scoped = await GenerationalCatalogStore(config).load_by_scope(org)
    assert set(scoped.unreadable) == {SCOPE} and isinstance(scoped.unreadable[SCOPE], CatalogRolledBack)
    assert {scope: [d.key for d in found] for scope, found in scoped.scopes.items()} == {
        other: [f"{other}/b"], legacy: [f"{legacy}/c"]}
    with pytest.raises(CatalogRolledBack):
        await GenerationalCatalogStore(config).load(org)



async def _rolled_back_then_healed(config: Any, org: str, before: dict[str, int]) -> None:  # noqa: ANN401
    """The scope reads as rolled back; the next save logs the v1 write, publishes with every key's epoch above
    ``before``'s highest and seals again; then it reads."""
    for read in (lambda s: s.load_scope(org, SCOPE), lambda s: s.load(org), lambda s: s.load_scopes(org, [SCOPE])):
        with pytest.raises(CatalogRolledBack):
            await read(GenerationalCatalogStore(config))
    old_gen = (await config.get_config(pointer_key(org), use_cache=False))["gen"]
    with captured() as records:
        await GenerationalCatalogStore(config).save_scope(org, SCOPE, defs("a", "b"))
    line = logged_line(records, logging.WARNING, "attribute_catalog.v1_write_after_v2")
    assert line.__dict__.get("target_org_id") == org and line.__dict__.get("scope") == SCOPE
    assert (await config.get_config(pointer_key(org), use_cache=False))["gen"] != old_gen
    after = await epochs(config, org)
    assert set(after) == set(before) and min(after.values()) > max(before.values()), (before, after)
    await assert_sealed(config, org)


async def a_stale_sealer_cannot_put_back_a_seal_a_v1_save_deleted(config: Any, org: str) -> None:  # noqa: ANN401
    """Sealer A publishes and pauses before its seal's create. B, saving the same definitions, loses the swap, finds
    the scope unsealed, seals and marks it. The frozen v1 build then saves the scope empty, which deletes the seal.
    A resumes and creates a seal: the directory is again exactly one seal, but not the one the pointer's mark read,
    so the v1 write is still seen."""
    a = Hooked(config)
    before: dict[str, int] = {}

    async def b_seals_then_v1_empties_the_scope(key: str) -> None:
        if key != seal_key(org):
            return
        a.before.pop("create_config_if_absent")
        await GenerationalCatalogStore(config).save_scope(org, SCOPE, defs("a", "b"))
        await assert_sealed(config, org)
        before.update(await epochs(config, org))
        await v1_build(config).save_scope(org, SCOPE, [])
        assert await v1_keys(config, org) == set()

    a.before["create_config_if_absent"] = b_seals_then_v1_empties_the_scope
    await GenerationalCatalogStore(a).save_scope(org, SCOPE, defs("a", "b"))
    assert before, "B never ran"
    assert await v1_keys(config, org) == {seal_key(org)}, "A's late create did not put a seal back"
    await _rolled_back_then_healed(config, org, before)


async def a_v1_save_between_a_sealers_read_and_its_mark_is_detected(config: Any, org: str) -> None:  # noqa: ANN401
    """The sealer read its seal back; before its mark lands, the frozen v1 build saves the scope empty. The mark still
    lands, and the next read sees the v1 write."""
    hooked = Hooked(config)
    read: list[str] = []
    before: dict[str, int] = {}

    async def note_the_seal_read(key: str) -> None:
        if key == seal_key(org):
            read.append(key)

    async def v1_saves_before_the_mark(key: str) -> None:
        if key != pointer_key(org) or not read:
            return
        hooked.before.pop("compare_and_set_config")
        before.update({d.key: d.key_epoch for d in await GenerationalCatalogStore(config).load_scope(org, SCOPE)})
        await v1_build(config).save_scope(org, SCOPE, [])

    hooked.before["get_config"] = note_the_seal_read
    hooked.before["read_config_for_update"] = note_the_seal_read
    hooked.before["compare_and_set_config"] = v1_saves_before_the_mark
    await GenerationalCatalogStore(hooked).save_scope(org, SCOPE, defs("a", "b"))
    assert before, "the sealer never read its seal back before its mark"
    assert isinstance((await config.get_config(pointer_key(org), use_cache=False)).get("v1_sealed"), str)
    await _rolled_back_then_healed(config, org, before)


async def two_sealers_of_one_generation_mark_the_seal_the_directory_holds(config: Any, org: str) -> None:  # noqa: ANN401
    """Two saves of the same definitions both seal one generation, the second running whole inside the first's create
    or inside its read back. With no v1 write, the pointer ends marked with the seal the directory holds: no
    detection, and the next unchanged save writes nothing."""
    for name, at in (("before_create", "create_config_if_absent"), ("before_read_back", "read_config_for_update")):
        scope_org = f"{org}-{name}"
        a = Hooked(config)
        ran: list[str] = []

        async def b_seals(key: str, scope_org: str = scope_org, a: Hooked = a, at: str = at,
                          ran: list[str] = ran) -> None:
            if key != seal_key(scope_org):
                return
            a.before.pop(at)
            await GenerationalCatalogStore(config).save_scope(scope_org, SCOPE, defs("a", "b"))
            ran.append(await assert_sealed(config, scope_org))

        a.before[at] = b_seals
        with captured() as records:
            await GenerationalCatalogStore(a).save_scope(scope_org, SCOPE, defs("a", "b"))
        assert ran, f"B never ran ({name})"
        assert await assert_sealed(config, scope_org) == ran[0], name
        assert not [r for r in records if r.getMessage() == "attribute_catalog.v1_write_after_v2"], name
        assert {d.key for d in await GenerationalCatalogStore(config).load_scope(scope_org, SCOPE)} == {
            f"{SCOPE}/a", f"{SCOPE}/b"}
        quiet = Hooked(config)
        await GenerationalCatalogStore(quiet).save_scope(scope_org, SCOPE, defs("a", "b"))
        assert quiet.writes == [], name


async def a_seal_the_store_did_not_serve_raises_the_outage(config: Any, org: str) -> None:  # noqa: ANN401
    """A store failure on the seal is neither a clean scope, nor a rollback, nor a scope that cannot be read: every read,
    ``load_by_scope`` among them, raises the store's error, and an unchanged save raises before it writes. Read as
    ``CatalogUnreadable``, ``load_by_scope`` would leave the scope out as if its catalog were bad."""
    await GenerationalCatalogStore(config).save_scope(org, SCOPE, defs("a", "b"))
    hooked = Hooked(config)

    async def down(key: str) -> None:
        if key == seal_key(org):
            raise ConnectionError("store down")

    hooked.before["get_config"] = down
    hooked.before["read_config_for_update"] = down
    for read in (lambda s: s.load_scope(org, SCOPE), lambda s: s.load(org), lambda s: s.load_by_scope(org),
                 lambda s: s.load_scopes(org, [SCOPE]), lambda s: s.save_scope(org, SCOPE, defs("a", "b"))):
        with pytest.raises(ConnectionError) as raised:
            await read(GenerationalCatalogStore(hooked))
        assert not isinstance(raised.value, CatalogUnreadable)
    assert hooked.writes == []
    await assert_sealed(config, org)


async def a_boolean_v1_sealed_reads_as_rolled_back_and_the_next_save_heals_it(config: Any, org: str) -> None:  # noqa: ANN401
    """The shape an earlier build of the seal wrote: ``v1_sealed: true`` over a seal with no token. Never malformed
    (that would also stop the save that heals it): read as rolled back, and the next save marks a token."""
    await GenerationalCatalogStore(config).save_scope(org, SCOPE, defs("a", "b"))
    before = await epochs(config, org)
    pointer = await config.get_config(pointer_key(org), use_cache=False)
    assert await config.compare_and_set_config(pointer_key(org), pointer, {**pointer, "v1_sealed": True})
    await config.delete_config(seal_key(org))
    assert await config.create_config_if_absent(seal_key(org), {"v": 2})
    await _rolled_back_then_healed(config, org, before)

    token = await assert_sealed(config, org)
    assert await config.update_config(seal_key(org), lambda _current: {"v": 2})
    with pytest.raises(CatalogRolledBack):
        await GenerationalCatalogStore(config).load_scope(org, SCOPE)
    await GenerationalCatalogStore(config).save_scope(org, SCOPE, defs("a", "b"))
    assert await assert_sealed(config, org) != token


async def detection_reads_one_listing_and_one_seal_per_sealed_scope(config: Any, org: str) -> None:  # noqa: ANN401
    """Each read of a sealed scope lists its v1 directory once and reads its seal once; an unchanged save does the same
    and writes nothing. An unsealed scope's reads do neither."""
    await GenerationalCatalogStore(config).save_scope(org, SCOPE, defs("a", "b"))
    for read in (lambda s: s.load_scope(org, SCOPE), lambda s: s.load(org), lambda s: s.load_scopes(org, [SCOPE]),
                 lambda s: s.save_scope(org, SCOPE, defs("a", "b"))):
        hooked = Hooked(config)
        await read(GenerationalCatalogStore(hooked))
        assert hooked.calls.count(("list_keys_in_directory", v1_dir(org))) == 1, hooked.calls
        assert sum(1 for _name, key in hooked.calls if key == seal_key(org)) == 1, hooked.calls
        assert hooked.writes == []

    pointer = await config.get_config(pointer_key(org), use_cache=False)
    unsealed = {k: v for k, v in pointer.items() if k != "v1_sealed"}
    assert await config.compare_and_set_config(pointer_key(org), pointer, unsealed)
    for read in (lambda s: s.load_scope(org, SCOPE), lambda s: s.load(org), lambda s: s.load_scopes(org, [SCOPE])):
        hooked = Hooked(config)
        await read(GenerationalCatalogStore(hooked))
        assert ("list_keys_in_directory", v1_dir(org)) not in hooked.calls, hooked.calls
        assert not [key for _name, key in hooked.calls if key == seal_key(org)], hooked.calls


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
    "a_save_whose_successor_is_already_marked_returns": a_save_whose_successor_is_already_marked_returns,
    "a_heal_whose_successor_carries_the_same_mark_returns": a_heal_whose_successor_carries_the_same_mark_returns,
    "a_heal_that_stops_before_its_seal_keeps_the_scope_refused": a_heal_that_stops_before_its_seal_keeps_the_scope_refused,
    "a_crash_between_the_swap_and_the_seal_leaves_the_scope_readable":
        a_crash_between_the_swap_and_the_seal_leaves_the_scope_readable,
    "a_v1_scope_with_no_pointer_loads_and_its_first_save_seals_it":
        a_v1_scope_with_no_pointer_loads_and_its_first_save_seals_it,
    "an_unsealed_pointer_an_older_build_left_is_sealed": an_unsealed_pointer_an_older_build_left_is_sealed_by_an_unchanged_save,
    "a_rolled_back_scope_leaves_the_other_scopes_readable_by_scope":
        a_rolled_back_scope_leaves_the_other_scopes_readable_by_scope,
    "a_stale_sealer_cannot_put_back_a_seal_a_v1_save_deleted": a_stale_sealer_cannot_put_back_a_seal_a_v1_save_deleted,
    "a_v1_save_between_a_sealers_read_and_its_mark_is_detected":
        a_v1_save_between_a_sealers_read_and_its_mark_is_detected,
    "two_sealers_of_one_generation_mark_the_seal_the_directory_holds":
        two_sealers_of_one_generation_mark_the_seal_the_directory_holds,
    "a_seal_the_store_did_not_serve_raises_the_outage": a_seal_the_store_did_not_serve_raises_the_outage,
    "a_boolean_v1_sealed_reads_as_rolled_back_and_the_next_save_heals_it":
        a_boolean_v1_sealed_reads_as_rolled_back_and_the_next_save_heals_it,
    "detection_reads_one_listing_and_one_seal_per_sealed_scope": detection_reads_one_listing_and_one_seal_per_sealed_scope,
}
