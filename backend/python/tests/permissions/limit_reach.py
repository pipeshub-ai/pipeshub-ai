"""Which connectors a viewer reaches, outside ``check_access``, against the oracle's gate: knowledge-graph entity search
(``get_entity_access_context``) and the team connector list. Store-neutral: a caller loads the world and hands over the
store's answers.

* entity search: every app it returns is one the oracle's gate admits (R4), an app limited to the org (``accessLimit`` ORG),
  or to its creator with an edge to it that this search reads (``_exact``), is returned exactly when the gate admits it, and every record group it returns belongs to one of the apps it returns;
* team list: a limited team connector is listed only when the oracle's gate admits the viewer to it, and one limited to the
  org, or to its creator with an edge this list reads, exactly then; one of another org is never listed;
* connectors page lists (``list_findings``): with the limit applied, a member is listed every unlimited app of the org and a limited
  one exactly when its limit names them (``oracle._limit_admits``: a creator with no link to it still manages it); with it not applied (an admin), every app of the org.

The entity path and the team list read fewer edges than the gate (no group or role edge to an app), so an app the gate admits
through one may be missing from them: that is not a finding. An app limited to the org is gated by its limit alone, and both
read a user-app edge of the creator's own or of a team they are in, so there they must be exact.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames

from . import oracle
from .graph import TS, Namespace, compile_world

if TYPE_CHECKING:
    from .graph import Graph
    from .model import World

EntityFn = Callable[[str], Awaitable[dict | None]]  # the viewer's store id -> get_entity_access_context's answer
TeamFn = Callable[[str], Awaitable[list[str]]]  # the viewer's store id -> the limited and unlimited team apps listed
# the viewer's store id and whether the limit applies -> the apps each connector list query returns, by query
ListFn = Callable[[str, bool], Awaitable[dict[str, set[str]]]]


def _limited(store: oracle.Store, org: str) -> set[str]:
    return {n["id"] for n in store.nodes if n["kind"] == "App" and n["props"].get("orgId") == org
            and n["props"].get("accessLimit") is not None}


def _limited_anywhere(store: oracle.Store) -> set[str]:
    return {n["id"] for n in store.nodes if n["kind"] == "App" and n["props"].get("accessLimit") is not None}


def _exact(store: oracle.Store, user: str, *, accounts: bool) -> set[str]:
    """The limited apps a reader must list for ``user`` when the gate admits them: limited to the org, or to its creator with a
    user-app edge to it, their own or of a team they are in. ``accounts``: the reader also reads the connector of a source
    account they authenticated as (entity search does, the team list does not)."""
    teams = {p for p in oracle.principals(store, user) if store.kind(p) == "Teams"}
    direct = {e["to"] for p in (user, *teams) for e in store.out[("USER_APP_RELATION", p)]}
    if accounts:
        direct |= {str(e["props"].get("connectorId")) for e in oracle._links(store, user)}
    return {n["id"] for n in store.nodes if n["kind"] == "App" and (
        n["props"].get("accessLimit") == "ORG" or (n["props"].get("accessLimit") == "CREATOR" and n["id"] in direct))}


async def reach_findings(world: World, graph: Graph, ns: Namespace, entity: EntityFn, team: TeamFn | None = None) -> list[str]:
    """Every disagreement for every user of the world, as one line each (``leak`` or ``gap`` first)."""
    store = oracle.Store(graph)
    found: list[str] = []
    for viewer in world.users():
        user = ns.id(viewer)
        gated = oracle.gate(store, user, ns.org, oracle.principals(store, user))
        ctx = await entity(user)
        apps = {a["id"] for a in (ctx or {}).get("apps", [])}
        found += [f"leak entity {viewer}: app {ns.local(a)}" for a in sorted(apps - gated)]
        found += [f"gap entity {viewer}: limited app {ns.local(a)}" for a in sorted((_exact(store, user, accounts=True) & gated) - apps)]
        groups = {n["id"]: n["props"].get("connectorId") for n in store.nodes if n["kind"] == "RecordGroup"}
        found += [f"leak entity {viewer}: group {ns.local(g)} of app {ns.local(str(groups.get(g)))}"
                  for g in sorted((ctx or {}).get("record_group_ids", [])) if groups.get(g) not in apps]
        if team is not None:
            listed = set(await team(user)) & _limited_anywhere(store)
            found += [f"leak team {viewer}: limited app {ns.local(a)}" for a in sorted(listed - gated)]
            found += [f"gap team {viewer}: limited app {ns.local(a)}" for a in sorted((_exact(store, user, accounts=False) & gated) - listed)]
    return found


def org_apps(graph: Graph, ns: Namespace) -> list[str]:
    """The world's apps of its own org: what the connector lists reach once each has the org's edge to it (``ORG_APP_RELATION``,
    which the conformance worlds do not write; a test adds it)."""
    return [n["id"] for n in graph["nodes"] if n["kind"] == "App" and n["props"].get("orgId") == ns.org]


class OrgOwnsItsApps:
    """The layer, with the org's edge to each of its apps (``ORG_APP_RELATION``), as an install writes it: an app list may keep only
    the apps the org owns, and the conformance worlds do not write that edge. It never gates (oracle), so what check_access admits is the same."""

    def __init__(self, layer: Any) -> None:  # noqa: ANN401
        self._layer = layer

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        return getattr(self._layer, name)

    async def preload(self, ws: list[World]) -> None:
        await self._layer.preload(ws)
        await self.link(ws)

    async def link(self, ws: list[World]) -> None:
        for w in ws:
            prefix = self._layer._prefix[w]
            ns = Namespace(prefix)
            if apps := org_apps(compile_world(w, prefix), ns):
                await self._layer._provider.batch_create_edges(
                    [{"from_id": ns.org_node, "from_collection": CollectionNames.ORGS.value, "to_id": a,
                      "to_collection": CollectionNames.APPS.value, "createdAtTimestamp": TS} for a in apps],
                    collection=CollectionNames.ORG_APP_RELATION.value)


async def list_findings(world: World, graph: Graph, ns: Namespace, listed: ListFn) -> list[str]:
    """Every disagreement of the connector lists with the limit, for every user of the world (``leak`` or ``gap`` first)."""
    store = oracle.Store(graph)
    apps = set(org_apps(graph, ns))
    limited = _limited(store, ns.org)
    found: list[str] = []
    for viewer in world.users():
        user = ns.id(viewer)
        # a limit is judged on the viewer's own node in this org only (oracle.user_in_org), as the reach findings above
        own = oracle.user_in_org(store, user, ns.org)
        admits = {a for a in apps if a not in limited or (own and oracle._limit_admits(store, user, a))}
        for query, got in (await listed(user, True)).items():
            found += [f"leak {query} {viewer}: app {ns.local(a)}" for a in sorted(got - admits)]
            found += [f"gap {query} {viewer}: app {ns.local(a)}" for a in sorted(admits - got)]
        for query, got in (await listed(user, False)).items():
            found += [f"gap {query} unlimited {viewer}: app {ns.local(a)}" for a in sorted(apps - got)]
    return found
