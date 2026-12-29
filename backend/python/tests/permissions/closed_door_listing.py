"""What the paged listing of the Knowledge Hub says beside a closed door of a custom source, held to the reference model: the
name search, a flatten from a node of the source, and a page token of a person whose door is open, used by one with the same
grants whose door is closed and by the same person after theirs closes. The rows, totals, counts, browse and arrows of the
same worlds (`kh_worlds.DOOR_WORLDS`) are the conformance runs'."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from app.config.constants.arangodb import CollectionNames
from app.connectors.sources.localKB.handlers.kh_search import search_page
from app.connectors.sources.localKB.handlers.knowledge_hub_service import (
    CursorError,
    KnowledgeHubService,
)
from app.core.db.uow import reads_only

from .kh_layer import _Config, _opened, browse_pages, children_of, listing, visible
from .layers import world_org
from .runner import OracleLayer

if TYPE_CHECKING:
    from .layers import GraphCheckLayer
    from .model import World


@dataclass
class DoorFindings:
    wrong: list[str] = field(default_factory=list)
    searched: int = 0       # source rows a name search listed to a person whose door is open
    flattened: int = 0      # flattens of a source node that listed something to one
    tokens: int = 0         # pages with a source row that such a person's own token reaches


async def _flat(layer: GraphCheckLayer, world: World, viewer: str, token: str | None) -> tuple[set[str], str | None]:
    """One page of two rows; a refused token is an empty page."""
    ns = await layer._ns(world)
    with world_org(ns), reads_only():
        try:
            page = await search_page(layer._provider, user_key=ns.id(viewer), user_id=ns.id(viewer), org_id=ns.org, limit=2,
                                     cursor_token=token, secret=None)
        except CursorError:
            return set(), None
    return {ns.local(r["id"]) for r in page.rows}, page.next_cursor


async def _browsed(layer: GraphCheckLayer, world: World, viewer: str, node: str, kind: str, token: str) -> set[str]:
    ns = await layer._ns(world)
    with world_org(ns), reads_only():
        page = await KnowledgeHubService(logging.getLogger("kh-layer"), layer._provider, _Config()).get_nodes(
            user_id=ns.id(viewer), org_id=ns.org, parent_id=ns.id(node), parent_type=kind, limit=2, sort_by="name", sort_order="asc",
            cursor=token)
    return {ns.local(i.id) for i in page.items} if _opened(page) else set()


async def closed_door_findings(layer: GraphCheckLayer, world: World) -> DoorFindings:
    """Every viewer of a loaded world of `DOOR_WORLDS`. It closes the doors of the world as it goes: load it again to use it again."""
    reference, out, ns = OracleLayer(layer.shape), DoorFindings(), await layer._ns(world)
    source = {n.id for n in world.nodes if n.kind != "app" and n.connector != "elsewhere"}
    starts = [(n.id, "app" if n.kind == "app" else "recordGroup") for n in world.nodes if n.kind != "record" and n.id in {*source, "app"}]
    may = {v: set(visible(reference, world, v)) for v in world.users()}

    def say(viewer: str, what: str, rows: set[str], allowed: set[str]) -> None:
        if leaked := rows - allowed:
            out.wrong.append(f"{viewer} {what}: lists {sorted(leaked)}")

    for viewer in world.users():
        for name in sorted({*source, "elsewhere-file"}):
            rows = {r["id"] for r in (await listing(layer, world, viewer, {"search_query": name})).rows}
            say(viewer, f"search {name}", rows, may[viewer])
            if name in may[viewer] and name not in rows:
                out.wrong.append(f"{viewer} search {name}: does not list it")
            out.searched += len(rows & source)
        for node, kind in starts:
            rows = set(await children_of(layer, world, viewer, node, kind, flattened=True) or ())
            say(viewer, f"flatten {node}", rows, may[viewer])
            out.flattened += bool(rows)

    for viewer in [p.id for p in world.principals if p.kind == "user" and p.door]:
        flat, browse, token = [], [], None
        while True:
            _, token = await _flat(layer, world, viewer, token)
            if token is None:
                break
            flat.append(token)
        for node, kind in starts:
            cursors: list[str] = []
            await browse_pages(layer, world, viewer, node, kind, 2, cursors=cursors)
            browse += [(node, kind, c) for c in cursors]
        for t in flat:
            out.tokens += bool((await _flat(layer, world, viewer, t))[0] & source)
        for node, kind, t in browse:
            out.tokens += bool(await _browsed(layer, world, viewer, node, kind, t) & source)

        async def replay(who: str, state: str, allowed: set[str], flat: list = flat, browse: list = browse) -> None:
            for t in flat:
                say(who, f"{state}, page token of the listing", (await _flat(layer, world, who, t))[0], allowed)
            for node, kind, t in browse:
                say(who, f"{state}, page token of {node}", await _browsed(layer, world, who, node, kind, t), allowed)

        await replay(f"{viewer}-closed", "door closed", may[f"{viewer}-closed"])
        with world_org(ns):
            await layer._provider.update_node(ns.id(viewer), CollectionNames.USERS.value, {"pushOpenFor": None})
        shut = replace(world, principals=tuple(replace(p, door=False) if p.id == viewer else p for p in world.principals))
        after = set(visible(OracleLayer(layer.shape), shut, viewer))
        await replay(viewer, "door closed between two pages", after)
        say(viewer, "door closed between two pages, a new listing", {r["id"] for r in (await listing(layer, world, viewer)).rows}, after)
    return out
