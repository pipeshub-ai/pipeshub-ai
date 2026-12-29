"""The door of custom sources on PostgreSQL: every reader, every door state, every link kind, limited or not, against the same
world typed as an ordinary connector; walked, and with the connectors served from kg. (Neo4j and ArangoDB:
``tests/permissions/test_custom_source_door.py``.)"""

from __future__ import annotations

import pytest

from tests.permissions import custom_source_door as door
from tests.permissions.graph import Namespace

from .test_conformance import PgLayer, _hex
from .test_kg_read import KgLayer

pytestmark = [pytest.mark.integration, pytest.mark.timeout(1800)]


class _Ns(Namespace):
    """The world's names with the org as PostgreSQL stores it."""

    def __init__(self, prefix: str) -> None:
        super().__init__(prefix)
        self.org = self.org_node = _hex(self.org)      # an organization node's id is its org id


async def _compare(layer: PgLayer, world, states: tuple[str, ...] = door.STATES) -> list[str]:
    apps = door.source_apps(world)
    worlds = [door.as_custom(world, apps), world, door.without(world, apps)]
    try:
        await layer.preload(worlds)
        spaces = [_Ns(layer._prefix[w]) for w in worlds]
        provider = door.InOrg(layer._provider, spaces)
        for w, ns in zip(worlds, spaces, strict=True):
            await door.link_org(provider, w, ns)
        return await door.door_findings(provider, world, *spaces, states=states)
    finally:
        await layer.release(worlds)


@pytest.mark.parametrize("served", ["walk", "kg"])
@pytest.mark.parametrize(("limit", "model"), door.LIMITS, ids=["unlimited", "creator", "org"])
async def test_every_reader_opens_a_custom_source_only_through_an_open_door(pg_provider, pg_db, limit, model, served) -> None:
    layer = (PgLayer if served == "walk" else KgLayer)(pg_provider, pg_db)
    found = await _compare(layer, door.link_world(limit, model))
    assert not found, "\n".join(found[:40])


async def test_generated_worlds_of_custom_sources(pg_provider, pg_db) -> None:
    for i, world in enumerate(door.generated_worlds()):
        found = await _compare(PgLayer(pg_provider, pg_db), world, door.SHAPE_STATES)
        assert not found, f"world {i}\n" + "\n".join(found[:40])


@pytest.mark.parametrize("served", ["walk", "kg"])
async def test_no_read_of_any_method_names_a_closed_source(pg_provider, pg_db, served) -> None:
    layer = (PgLayer if served == "walk" else KgLayer)(pg_provider, pg_db)
    world = door.sweep_world()
    try:
        await layer.preload([world])
        ns = _Ns(layer._prefix[world])
        provider = door.InOrg(layer._provider, [ns])
        await door.link_org(provider, world, ns)
        await door.add_links(provider, world, ns)
        found = await door.sweep_findings(provider, world, ns)
    finally:
        await layer.release([world])
    assert not found, "\n".join(found[:60])
