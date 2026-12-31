"""A custom source's grants count only while the person node's door is open for the account it names, on Neo4j and ArangoDB:
every reader, every door state, every link kind, limited or not, and with warm caches while one node passes from one account
to the next. (PostgreSQL: ``graph_db/postgres/test_custom_source_door_pg.py``.) Needs the throwaway stores of
``tests/integration/graph_permissions/docker-compose.yml``."""

from __future__ import annotations

from dataclasses import replace
from functools import partial
from unittest.mock import MagicMock

import fakeredis
import pytest

from app.config.constants.arangodb import CollectionNames
from app.services.cache.accessible_records_cache import AccessibleRecordsCache
from app.services.permissions import ViewerScopeResolver, ViewerScopeService
from app.services.permissions.adapters import GraphPrincipalView
from app.services.permissions.cache import ViewerScopeCache
from tests.unit.services.cache.test_accessible_records_cache import FakeRedis

from . import custom_source_door as door
from .layers import world_org
from .model import Gate, Grant, Node, Parent, Principal, World

pytestmark = [pytest.mark.integration, pytest.mark.timeout(3600)]


async def _load(layer, world: World):  # noqa: ANN202
    await layer.preload([world])
    ns = await layer._ns(world)
    await door.link_org(door.InOrg(layer._provider, [ns]), world, ns)
    return ns


async def _compare(layer, world: World, states: tuple[str, ...] = door.STATES) -> list[str]:
    apps = door.source_apps(world)
    worlds = [door.as_custom(world, apps), world, door.without(world, apps)]
    spaces = [await _load(layer, w) for w in worlds]
    try:
        # Both stores list what retrieval then checks record by record, not exactly what the viewer may read. ArangoDB lists such
        # records of other connectors with or without this source, and the comparison holds the closed source to the world that
        # never had it: a record listed only because of the closed source is a finding here too.
        return await door.door_findings(door.InOrg(layer._provider, spaces), world, *spaces, states, exact=False)
    finally:
        await layer.release(worlds)


@pytest.mark.parametrize(("limit", "model"), door.LIMITS, ids=["unlimited", "creator", "org"])
async def test_every_reader_opens_a_custom_source_only_through_an_open_door(graph_layers, limit, model) -> None:
    world = door.link_world(limit, model)
    for layer in graph_layers:
        found = await _compare(layer, world)
        assert not found, f"{layer.name}\n" + "\n".join(found[:40])


async def test_generated_worlds_of_custom_sources(graph_layers) -> None:
    for layer in graph_layers:
        for i, world in enumerate(door.generated_worlds()):
            found = await _compare(layer, world, door.SHAPE_STATES)
            assert not found, f"{layer.name} world {i}\n" + "\n".join(found[:40])


async def test_no_read_of_any_method_names_a_closed_source(graph_layers) -> None:
    world = door.sweep_world()
    for layer in graph_layers:
        ns = await _load(layer, world)
        await door.add_links(door.InOrg(layer._provider, [ns]), world, ns)
        try:
            found = await door.sweep_findings(door.InOrg(layer._provider, [ns]), world, ns)
        finally:
            await layer.release([world])
        assert not found, f"{layer.name}\n" + "\n".join(found[:60])


WARM = World(
    principals=(Principal("u"),),
    nodes=(Node("S", "app", app_type=door.SOURCE_TYPE),
           Node("d", "group", connector="S", rule="OPEN", parents=(Parent("S"),), belongs=("S",), inherits=("S",)),
           Node("f", "record", connector="S", rule="OPEN", parents=(Parent("d"),), inherits=("d",)),
           Node("own", "record", connector="S", rule="OPEN", parents=(Parent("d"),))),
    grants=(Grant("u", "d"), Grant("u", "own")),
    gates=(Gate("u", "S"),),
)


async def _sees(provider, scopes: ViewerScopeService, ns, account: str) -> tuple[bool, set[str]]:
    """Whether the node's cached scopes hold the source, and the records the search lists for ``account``."""
    held = await scopes.resolve_now(ns.org, ns.id("u"))
    records = await provider.get_accessible_virtual_record_ids(account, ns.org, raise_on_error=True)
    return ns.id("S") in held.gated_apps, {ns.local(r) for r in records.values()}


async def test_one_node_passed_between_accounts_is_never_answered_from_a_warm_cache(graph_layers) -> None:
    users = CollectionNames.USERS.value
    for layer in graph_layers:
        provider = layer._provider
        ns = await _load(layer, WARM)
        user = ns.id("u")
        second = f"{ns.prefix}-second"
        cache = ViewerScopeCache(lambda client=fakeredis.FakeAsyncRedis(decode_responses=True): client)
        scopes = ViewerScopeService(
            ViewerScopeResolver(provider.permission_hierarchy_view(), GraphPrincipalView(provider)), cache,
            timeout_seconds=None)
        kept = getattr(provider, "accessible_records_cache", None)
        if layer.name == "neo4j":      # the one store that reads this cache
            provider.accessible_records_cache = AccessibleRecordsCache(MagicMock(), FakeRedis(), 300, True)
        try:
            with world_org(ns):
                sees = partial(_sees, provider, scopes, ns)

                await provider.update_node(user, users, {"pushOpenFor": user, "pushOwnerLife": "1"})
                assert await sees(user) == (True, {"f", "own"})
                assert await sees(user) == (True, {"f", "own"})      # warm

                # the node passes to another account: the door still names the first
                await provider.update_node(user, users, {"userId": second})
                assert await sees(second) == (False, set())

                # opened for the second, with none of the first one's grants left on the source
                await provider.delete_edge(user, users, ns.id("own"), CollectionNames.RECORDS.value,
                                           CollectionNames.PERMISSION.value)
                await provider.update_node(user, users, {"pushOpenFor": second, "pushOwnerLife": "2"})
                # an entry made while closed names no custom source and is not looked at again: it under-admits until the
                # version moves, which whoever opens the door does
                assert await sees(second) == (False, {"f"})
                await cache.bump(ns.org)
                assert await sees(second) == (True, {"f"})

                # the first account back on its node, closed, then opened on a later life: no answer from before
                await provider.update_node(user, users, {"userId": user, "pushOpenFor": None})
                assert await sees(user) == (False, set())
                await provider.update_node(user, users, {"pushOpenFor": user, "pushOwnerLife": "3"})
                await cache.bump(ns.org)
                assert await sees(user) == (True, {"f"})
        finally:
            if layer.name == "neo4j":
                provider.accessible_records_cache = kept
            await layer.release([WARM])


async def test_a_door_opened_in_another_organisation_opens_nothing_here(graph_layers) -> None:
    """A person has a node in each of their orgs under one userId: the lists that look the node up by that id take this org's."""
    for layer in graph_layers:
        provider = layer._provider
        other = replace(WARM, principals=(Principal("u"), Principal("x")))
        ns, other_ns = await _load(layer, WARM), await _load(layer, other)
        try:
            await door.set_door(door.InOrg(provider, [ns]), WARM, ns, "unset")      # the door here was never opened
            await door.InOrg(provider, [other_ns]).update_node(
                other_ns.id("x"), CollectionNames.USERS.value, {"userId": ns.id("u"), "pushOpenFor": ns.id("u")})
            got = await door.answers(door.InOrg(provider, [ns]), WARM, ns, "u", {"S"})
            assert not {r: s for r, s in got.items() if s}, layer.name
        finally:
            await layer.release([WARM, other])
