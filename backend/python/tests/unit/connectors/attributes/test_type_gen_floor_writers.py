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

from app.config.constants.arangodb import Connectors
from app.connectors.core.attributes.kit import AttributeKit
from app.models.entities import CLAIM_WRITING_CONNECTORS
from app.modules.attributes import catalog_store as cs
from app.modules.attributes.catalog_store import GenerationalCatalogStore
from app.modules.attributes.coverage import BUILDING, INDEXED, CoverageStore
from tests.support.in_memory_config import InMemoryConfigService
from tests.unit.connectors.attributes.fakes import FakeTicketsSource

APP = Path(__file__).resolve().parents[4] / "app"
ORG, CONNECTOR = "org-1", "conn-fake-1"

#: Where each claim-writing connector saves its catalog scope.
SCOPE_SAVERS: dict[Connectors, str] = {
    Connectors.JIRA: "connectors/sources/atlassian/jira_cloud/connector.py",
    Connectors.LINEAR: "connectors/sources/linear/connector.py",
    Connectors.NOTION: "connectors/sources/notion/connector.py",
    Connectors.ZENDESK: "connectors/sources/zendesk/connector.py",
    Connectors.GITHUB: "connectors/sources/github/label_attributes.py",
}
_KIT_SAVES = frozenset({"register", "restrict_stored"})


class _Floor:
    def __init__(self) -> None:
        self.value: int | None = None

    async def read(self) -> int | None:
        return self.value

    async def raise_to(self, count: int) -> None:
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
