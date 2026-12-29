"""The two read-only ports the resolver depends on, and the values that cross them.

`permissions` imports no graph, vector or connector code: adapters (`adapters/`) implement these over Neo4j
and ArangoDB, `fakes.py` over plain dicts. Dependency direction: retrieval -> permissions <- adapters.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence


@dataclass(frozen=True)
class ScopeNode:
    """A record or record group with an access list of its own."""

    id: str
    connector_id: str
    #: Passing it takes more than its parent's access: its rule is RESTRICTED (or unknown, which fails closed),
    #: or it does not inherit from a hierarchy parent. Deleted nodes with children are restricted too.
    restricted: bool
    #: The graph check can admit it only if the viewer holds a direct grant on it: it is deleted, or its rule is
    #: not OPEN/STRICT, or it inherits from none of its hierarchy parents, and no other way in applies (the app
    #: opens everything, or a record group of the app declares its own readers). The resolver does not ask the
    #: graph about such a node unless the viewer holds a grant on it; when unsure, leave it False.
    needs_grant: bool = False
    #: Restricted by its rule (RESTRICTED or unknown) or by deletion, not merely because it does not inherit a parent.
    #: Such a node hides what is below it under every combining rule; one that only fails to inherit (a Drive file in
    #: My Drive) hides nothing under Union. Defaults to True: when unsure, list it.
    rule_restricted: bool = True


@dataclass(frozen=True)
class AppFacts:
    #: APP_LEVEL permission model or a KB: membership of the app admits by itself.
    opens: bool
    #: The connector type, e.g. "CONFLUENCE"; picks the combining rule (`rules.py`).
    connector_type: str
    #: A record group of the app declares its own readers (record-group-level permission model). Under the
    #: Intersection rule the path filter is not exact for such an app, so the resolver leaves the app out.
    record_group_level: bool = False


@dataclass(frozen=True)
class Principal:
    tokens: frozenset[str]
    #: Apps of the organisation the viewer passes the connector gate for.
    gated_app_ids: frozenset[str]
    #: Records and record groups of those apps the viewer (or a group, role, team or organisation they hold, or a
    #: source account they linked) holds a direct grant on. Empty when unknown, which only costs more questions.
    granted_ids: frozenset[str] = frozenset()
    #: Whatever the view needs back in `readable` (the access it resolved once for this viewer). Opaque to the resolver.
    context: object | None = None


class HierarchyView(Protocol):
    """The organisation's structure. Independent of the viewer, so it needs no cache of its own."""

    async def record_group_ids(self, org_id: str, app_id: str) -> frozenset[str]:
        """Every record group of this app (readable or not)."""
        ...

    async def scope_nodes(self, org_id: str, app_id: str) -> tuple[ScopeNode, ...]:
        """Every scope of this app (readable or not)."""
        ...

    async def app_facts(self, org_id: str, app_id: str) -> AppFacts:
        """Whether the app opens everything, and its connector type. An unknown app opens nothing."""
        ...

    async def pending_scopes(self, org_id: str) -> Mapping[str, frozenset[str]]:
        """Scopes whose subtree awaits a rewrite, by connector: the roots registered on the organisation's connectors (`pending.py`); a connector with none is absent. Raises `ViewerScopesUnavailable` for a stored list that cannot be read."""
        ...


class PrincipalView(Protocol):
    """What the graph says about one viewer."""

    async def principal(self, org_id: str, user_key: str) -> Principal: ...

    async def door(self, org_id: str, user_key: str) -> str:
        """The person node's `door_value`, read live: "" while closed to custom sources."""
        ...

    async def readable(self, org_id: str, who: Principal, node_ids: frozenset[str]) -> frozenset[str]:
        """The subset of `node_ids` the graph check admits to this viewer (`who` is what `principal` returned)."""
        ...


@dataclass(frozen=True)
class StampNode:
    """A record, record group or app, with what a stamper needs to know about it. Viewer-independent. An app is a node
    only because a hierarchy may reach it (it then belongs on a path); it is never a scope."""

    id: str
    kind: str  # "record" | "group" | "app"
    connector_id: str
    #: Hierarchy parents (PARENT_CHILD and ATTACHMENT edges into it), by id. Parents that do not exist are left out.
    parents: tuple[str, ...] = ()
    #: The parents it inherits access from (INHERIT_PERMISSIONS edges).
    inherits: frozenset[str] = frozenset()
    #: accessRule as stored; None reads OPEN.
    rule: str | None = None
    deleted: bool = False
    placeholder: bool = False
    #: At least one PERMISSION edge into it.
    granted: bool = False
    #: A record group that declares its own readers (permissionModel RECORD_GROUP_LEVEL).
    group_level: bool = False
    #: The record groups it belongs to (BELONGS_TO), or for a group its parent groups. Apps are not listed.
    groups: tuple[str, ...] = ()
    vrid: str | None = None
    #: A BELONGS_TO edge to the app itself (what makes a record a member of an app that opens everything).
    belongs_app: bool = False
    #: The record's origin as stored (a record of no connector is told apart by it).
    origin: str | None = None


@dataclass(frozen=True)
class StampApp:
    connector_type: str
    #: APP_LEVEL permission model or a KB: membership of the app admits everything in it.
    opens: bool
    #: Some record group of the app is RECORD_GROUP_LEVEL.
    has_group_level: bool


#: How far up one `closure_step` reads (hierarchy levels, and record-group chain links): a deeper ancestry costs another round trip.
CLOSURE_DEPTH = 50

#: How deep `subtree_vrids` walks; a subtree with anything below this depth is refused (`ViewerScopesUnavailable`), not cut.
SUBTREE_DEPTH = 200


class StampGraph(Protocol):
    """What a stamper reads. Read-only, independent of any viewer, and not cached by the implementation."""

    async def app(self, org_id: str, app_id: str) -> StampApp: ...

    async def nodes(self, org_id: str, ids: frozenset[str]) -> dict[str, StampNode]:
        """The records, record groups and apps (`kind` "app") of this organisation among `ids`; ids that do not exist are absent. The projector
        needs the app node: a record whose route to the app is not in `nodes` is refused, not stamped."""
        ...

    async def closure_step(self, org_id: str, ids: frozenset[str]) -> tuple[dict[str, StampNode], dict[str, StampApp]]:
        """`nodes` of `ids` and of their ancestors, in one read: every hierarchy ancestor (up to `CLOSURE_DEPTH` levels), the record groups of
        those (BELONGS_TO), their group chains and the hierarchy ancestors of those groups, all of this organisation. With them, the app facts
        (`app`) of every returned record's connector, by connector id. It may return more nodes than the closure, never a node of another
        organisation; what it leaves out (a deeper or more tangled ancestry) the caller reads with another call. So a closure costs one round
        trip whatever its depth, and whatever the number of ids."""
        ...

    async def record_page(self, org_id: str, app_id: str, after: str | None, limit: int) -> list[str]:
        """Up to `limit` record ids of the app, ordered, strictly after `after` (deleted ones included). A failed read raises."""
        ...

    async def subtree_vrids(self, org_id: str, ids: Sequence[str]) -> list[str]:
        """The virtual record ids of these records and of the records of these groups, and of everything below them over hierarchy edges only (PARENT_CHILD and
        ATTACHMENT; every edge of the path must be one, so a record reached only through a link edge such as SIBLING is not in the subtree), in no
        particular order. A restriction, a move or a delete reaches the descendants. Ids that do not exist in this organisation add nothing. A failed
        read raises, and so does a subtree deeper than `SUBTREE_DEPTH` (200); the caller must then treat the whole connector as reached: a record that deep would never be hidden by an answer cut short."""
        ...

    async def subtree_records(self, org_id: str, ids: Sequence[str]) -> list[str]:
        """The record ids of the same subtree as `subtree_vrids` (one walk, the same edges, depth and errors), every record whether or not it
        has a virtual record: the record index holds a document for a record that was never indexed into search."""
        ...
