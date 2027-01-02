"""The type generation floor at the connectors: the kit hands it to the catalog, a lost history demotes every key,
and every connector whose values the claim writer stores registers and restricts its scope with it.

Without the floor, a catalog pointer lost from the config store leaves every key at ``type_gen`` 0 and the guard off,
while the records still hold values read under older types (``catalog_store``, module docstring).
"""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from typing import Any

import pytest

from app.config.constants.arangodb import Connectors
from app.connectors.core.attributes.kit import AttributeKit
from app.models.entities import CLAIM_WRITING_CONNECTORS
from app.modules.attributes import catalog_store as cs
from app.modules.attributes.catalog_store import GenerationalCatalogStore
from app.modules.attributes.coverage import BUILDING, INDEXED, CoverageStore
from app.modules.attributes.definition import Visibility
from tests.support.in_memory_config import InMemoryConfigService
from tests.unit.connectors.attributes.fakes import FakeTicketsSource

APP = Path(__file__).resolve().parents[4] / "app"
ORG, CONNECTOR = "org-1", "conn-fake-1"

#: Where each claim-writing connector saves its catalog scope.
SCOPE_SAVERS: dict[Connectors, str] = {
    Connectors.JIRA: "connectors/sources/atlassian/jira_cloud/connector.py",
    Connectors.LINEAR: "connectors/sources/linear/connector.py",
    Connectors.NOTION: "connectors/sources/notion/connector.py",
    # Built on the team connector: it saves its scope through the same code.
    Connectors.NOTION_PERSONAL: "connectors/sources/notion/connector.py",
    Connectors.ZENDESK: "connectors/sources/zendesk/connector.py",
    Connectors.GITHUB: "connectors/sources/github/label_attributes.py",
    # Both GitHub connectors save their label scope through the same writer.
    Connectors.GITHUB_TEAMS: "connectors/sources/github/label_attributes.py",
}
_KIT_SAVES = frozenset({"register", "restrict_stored"})


class _Floor:
    def __init__(self) -> None:
        self.value: int | None = None
        self.down = False

    async def read(self) -> int | None:
        if self.down:
            raise ConnectionError("graph store down")
        return self.value

    async def raise_to(self, count: int) -> None:
        if self.down:
            raise ConnectionError("graph store down")
        self.value = max(self.value or 0, count)


def _fields(*ids: int) -> list[dict[str, Any]]:
    return [{"id": n, "title": f"Field {n}", "type": "integer", "visible_in_portal": True} for n in ids]


def test_register_raises_the_floor_and_a_lost_history_demotes_every_key_and_numbers_it_above_the_floor() -> None:
    async def run() -> None:
        config, floor = InMemoryConfigService(), _Floor()
        kit = AttributeKit(FakeTicketsSource(), CONNECTOR, "FAKE")
        found = await kit.register(config, ORG, _fields(1, 2), floor=floor)  # type: ignore[arg-type]
        assert floor.value == found.read_gen > 0
        keys = {d.key for d in found.definitions}
        await CoverageStore(config).update(ORG, CONNECTOR, lambda _: dict.fromkeys(keys, INDEXED))  # type: ignore[arg-type]
        held = floor.value
        await config.delete_config(f"{cs.V2_ROOT}/{ORG}/{CONNECTOR}/pointer")
        again = await kit.register(config, ORG, _fields(1, 2), floor=floor)  # type: ignore[arg-type]
        assert again.retyped == frozenset(keys)
        stored = await GenerationalCatalogStore(config).load_scope(ORG, CONNECTOR)  # type: ignore[arg-type]
        assert all(d.type_gen > held for d in stored)
        assert set((await CoverageStore(config).load(ORG, CONNECTOR)).values()) == {BUILDING}  # type: ignore[arg-type]

    asyncio.run(run())


def test_a_pointer_an_older_build_saved_over_the_floor_demotes_every_key_and_owes_first() -> None:
    """A build from before the floor drops every number from the pointer and the rows: the next register reads that as
    a lost history, and a caller's ``before_retype`` runs before the save, so a run cut off after it still owes them."""

    async def run() -> None:
        config, floor = InMemoryConfigService(), _Floor()
        kit = AttributeKit(FakeTicketsSource(), CONNECTOR, "FAKE")
        found = await kit.register(config, ORG, _fields(1, 2), floor=floor)  # type: ignore[arg-type]
        keys = {d.key for d in found.definitions}
        await CoverageStore(config).update(ORG, CONNECTOR, lambda _: dict.fromkeys(keys, INDEXED))  # type: ignore[arg-type]
        key = f"{cs.V2_ROOT}/{ORG}/{CONNECTOR}/pointer"
        pointer = await config.get_config(key)
        await config.set_config(key, {k: v for k, v in pointer.items() if k != cs.TYPE_GEN})
        owed: list[tuple[frozenset[str], int]] = []

        async def owe(retyped: frozenset[str]) -> None:
            owed.append((retyped, await GenerationalCatalogStore(config).type_gen(ORG, CONNECTOR)))  # type: ignore[arg-type]

        again = await kit.register(config, ORG, _fields(1, 2), floor=floor, before_retype=owe)  # type: ignore[arg-type]
        assert again.retyped == frozenset(keys) and again.read_gen > found.read_gen
        assert owed == [(frozenset(keys), 0)], "owed before the save published a count"
        assert set((await CoverageStore(config).load(ORG, CONNECTOR)).values()) == {BUILDING}  # type: ignore[arg-type]

    asyncio.run(run())


def test_a_before_retype_that_fails_saves_nothing() -> None:
    async def run() -> None:
        config, floor = InMemoryConfigService(), _Floor()
        kit = AttributeKit(FakeTicketsSource(), CONNECTOR, "FAKE")
        await kit.register(config, ORG, _fields(1), floor=floor)  # type: ignore[arg-type]
        await config.delete_config(f"{cs.V2_ROOT}/{ORG}/{CONNECTOR}/pointer")

        async def down(_: frozenset[str]) -> None:
            raise ConnectionError("sync points down")

        with pytest.raises(ConnectionError):
            await kit.register(config, ORG, _fields(1), floor=floor, before_retype=down)  # type: ignore[arg-type]
        assert await GenerationalCatalogStore(config).generation(ORG, CONNECTOR) == cs.NO_GENERATION  # type: ignore[arg-type]

    asyncio.run(run())


def test_an_unchanged_register_goes_on_while_the_floor_cannot_be_read_and_nothing_is_restricted() -> None:
    """A run whose fields did not change publishes the count it found, so the floor decides nothing in its save. Were
    the register to fail, the connector would restrict every field for every non-staff reader until a good run."""

    async def run() -> tuple[bool, int, set[Visibility]]:
        config, floor = InMemoryConfigService(), _Floor()
        kit = AttributeKit(FakeTicketsSource(), CONNECTOR, "FAKE")
        await kit.register(config, ORG, _fields(1, 2), floor=floor)  # type: ignore[arg-type]
        started = await kit.scope_generation(config, ORG)  # type: ignore[arg-type]
        floor.down = True
        registered, restricted = True, 0
        try:
            await kit.register(config, ORG, _fields(1, 2), floor=floor)  # type: ignore[arg-type]
        except Exception:
            # What Jira, Linear and Zendesk do after a register that fails.
            registered = False
            restricted = await kit.restrict_stored(config, ORG, only_over=started, floor=floor)  # type: ignore[arg-type]
        stored = await GenerationalCatalogStore(config).load_scope(ORG, CONNECTOR)  # type: ignore[arg-type]
        return registered, restricted, {d.visibility for d in stored}

    registered, restricted, visibilities = asyncio.run(run())
    assert registered and restricted == 0
    assert Visibility.RESTRICTED not in visibilities


class _ReadOnlyFloor(_Floor):
    """A store that serves the floor's read and refuses its raise."""

    async def read(self) -> int | None:
        return self.value

    async def raise_to(self, count: int) -> None:
        if self.down:
            raise ConnectionError("graph store refused the write")
        await super().raise_to(count)


def test_a_restriction_lands_though_the_store_refuses_to_put_back_a_lost_floor() -> None:
    """The save is ``restrict_stored``'s only write: were it to fail, a field the source made staff-only would stay open
    until the next run that finishes."""

    async def run() -> tuple[int, set[Visibility], int | None]:
        config, floor = InMemoryConfigService(), _ReadOnlyFloor()
        kit = AttributeKit(FakeTicketsSource(), CONNECTOR, "FAKE")
        await kit.register(config, ORG, _fields(1, 2), floor=floor)  # type: ignore[arg-type]
        started = await kit.scope_generation(config, ORG)  # type: ignore[arg-type]
        floor.value, floor.down = None, True
        restricted = await kit.restrict_stored(config, ORG, only_over=started, floor=floor)  # type: ignore[arg-type]
        stored = await GenerationalCatalogStore(config).load_scope(ORG, CONNECTOR)  # type: ignore[arg-type]
        return restricted, {d.visibility for d in stored}, floor.value

    restricted, visibilities, held = asyncio.run(run())
    assert restricted == 2
    assert visibilities == {Visibility.RESTRICTED}
    assert held is None


def test_an_unchanged_register_goes_on_though_the_store_refuses_to_put_back_a_lost_floor() -> None:
    async def run() -> tuple[bool, set[Visibility]]:
        config, floor = InMemoryConfigService(), _ReadOnlyFloor()
        kit = AttributeKit(FakeTicketsSource(), CONNECTOR, "FAKE")
        await kit.register(config, ORG, _fields(1, 2), floor=floor)  # type: ignore[arg-type]
        started = await kit.scope_generation(config, ORG)  # type: ignore[arg-type]
        floor.value, floor.down = None, True
        try:
            await kit.register(config, ORG, _fields(1, 2), floor=floor)  # type: ignore[arg-type]
        except ConnectionError:
            await kit.restrict_stored(config, ORG, only_over=started, floor=floor)  # type: ignore[arg-type]
            return False, set()
        stored = await GenerationalCatalogStore(config).load_scope(ORG, CONNECTOR)  # type: ignore[arg-type]
        return await kit.scope_generation(config, ORG) == started, {d.visibility for d in stored}  # type: ignore[arg-type]

    unchanged, visibilities = asyncio.run(run())
    assert unchanged
    assert Visibility.RESTRICTED not in visibilities


def test_a_new_scope_with_a_floor_demotes_nothing() -> None:
    async def run() -> None:
        kit = AttributeKit(FakeTicketsSource(), CONNECTOR, "FAKE")
        found = await kit.register(InMemoryConfigService(), ORG, _fields(1), floor=_Floor())  # type: ignore[arg-type]
        assert found.retyped == frozenset()

    asyncio.run(run())


def _kit_saves(path: Path) -> list[ast.Call]:
    """Calls of ``register`` or ``restrict_stored`` on something named like a kit (``kit``, ``self._x_kit()``)."""
    return [node for node in ast.walk(ast.parse(path.read_text()))
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _KIT_SAVES
            and "kit" in ast.unparse(node.func.value).lower()]


def test_every_claim_writing_connector_saves_its_scope_with_the_floor() -> None:
    assert set(SCOPE_SAVERS) == set(CLAIM_WRITING_CONNECTORS), "a claim-writing connector is not pinned here"
    for connector, file in SCOPE_SAVERS.items():
        calls = _kit_saves(APP / file)
        assert any(c.func.attr == "register" for c in calls), (connector, file)  # type: ignore[attr-defined]
        missing = [c.lineno for c in calls if not any(k.arg == "floor" for k in c.keywords)]
        assert not missing, f"{file}: kit saves without floor= at lines {missing}"


def test_the_scan_finds_a_kit_save_without_the_floor(tmp_path: Path) -> None:
    source = tmp_path / "c.py"
    source.write_text("async def f(self, kit):\n    await self._x_kit().register(c, o, f)\n"
                      "    await kit.restrict_stored(c, o, only_over=g, floor=x)\n")
    calls = _kit_saves(source)
    assert [any(k.arg == "floor" for k in c.keywords) for c in calls] == [False, True]


def test_before_join_gets_only_the_keys_new_to_a_stored_scope_before_the_save() -> None:
    """A field added to the source leaves every record the sync does not read again unknown for its key, so a caller
    whose sync reads only changed records owes them a read before the save; a first registration owes nothing."""

    async def run() -> None:
        config, floor = InMemoryConfigService(), _Floor()
        kit = AttributeKit(FakeTicketsSource(), CONNECTOR, "FAKE")
        joined: list[tuple[frozenset[str], int]] = []

        async def owe(keys: frozenset[str]) -> None:
            joined.append((keys, await GenerationalCatalogStore(config).type_gen(ORG, CONNECTOR)))  # type: ignore[arg-type]

        first = await kit.register(config, ORG, _fields(1), floor=floor, before_join=owe)  # type: ignore[arg-type]
        assert joined == [], "a first registration reads every record anyway"
        again = await kit.register(config, ORG, _fields(1, 2), floor=floor, before_join=owe)  # type: ignore[arg-type]
        new = {d.key for d in again.definitions} - {d.key for d in first.definitions}
        assert joined == [(frozenset(new), first.read_gen)], "owed before the save published a count"
        await kit.register(config, ORG, _fields(1, 2), floor=floor, before_join=owe)  # type: ignore[arg-type]
        assert len(joined) == 1, "an unchanged scope owes nothing"

    asyncio.run(run())


def test_a_before_join_that_fails_saves_nothing() -> None:
    async def run() -> None:
        config, floor = InMemoryConfigService(), _Floor()
        kit = AttributeKit(FakeTicketsSource(), CONNECTOR, "FAKE")
        await kit.register(config, ORG, _fields(1), floor=floor)  # type: ignore[arg-type]
        before = await GenerationalCatalogStore(config).generation(ORG, CONNECTOR)  # type: ignore[arg-type]

        async def down(_: frozenset[str]) -> None:
            raise ConnectionError("sync points down")

        with pytest.raises(ConnectionError):
            await kit.register(config, ORG, _fields(1, 2), floor=floor, before_join=down)  # type: ignore[arg-type]
        assert await GenerationalCatalogStore(config).generation(ORG, CONNECTOR) == before  # type: ignore[arg-type]

    asyncio.run(run())
