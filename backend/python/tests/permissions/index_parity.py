"""Permission parity of the record index: the exact-or-checked answer equals the graph's, for every viewer, at the moment it is asked.

The answer is what the read path builds from one predicate builder (`scope_expr`): the documents a trusted stamp admits, plus the
undecided documents the graph admits. Both sets come from the store through `RecordIndex.record_ids`, so a real store's translation of
the trees is what is judged; the graph here is the oracle of the world as it is now (`oracle.explain`, the reference `check_access` is
held to). Exact from the index alone is the same query when nothing matched is undecided; `t1` counts the viewers for whom that held.

* **leak**: a document the stamps admit that the graph denies (never allowed, whatever the state);
* **missing**: a record the graph admits that the answer does not hold (a short count);
* **overlap**: a document in two of the three sets (the partition broke).

``served`` picks the connectors whose stamps are read: `currency.app_is_served` (the product rule: current, no pending root, no sync
running), or `app_is_current` with the pending roots and blocked connectors in the filter (the stricter case, where the hide decides).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.services.permissions.currency import (
    StampCurrency,
    app_is_current,
    app_is_served,
)
from app.services.permissions.pending import parse
from app.services.permissions.scope_fields import (
    SCOPE_FIELDS_VERSION,
    current_scope_generation,
)
from app.services.permissions.structure_generation import PENDING_KEY
from app.services.vector_db.filters import ScopeFilter
from app.services.vector_db.record_index import RecordIndexQuery, ScopeArm

from .rewrite_kit import _prefixed
from .runner import OracleLayer
from .scope_layer import OracleScopeLayer
from .stamp_world import ORG

if TYPE_CHECKING:
    from app.services.permissions.mode import AclFilterMode

    from .rewrite_kit import Env

LIMIT = 100_000


@dataclass
class ParityLog:
    leaks: list[tuple] = field(default_factory=list)
    missing: list[tuple] = field(default_factory=list)
    overlap: list[tuple] = field(default_factory=list)
    audits: int = 0
    answers: int = 0
    t1: int = 0
    undecided_seen: int = 0

    def clean(self) -> bool:
        return not (self.leaks or self.missing or self.overlap)

    def summary(self) -> str:
        return (f"audits={self.audits} answers={self.answers} t1={self.t1} undecided={self.undecided_seen} "
                f"leaks={self.leaks[:3]} missing={self.missing[:3]} overlap={self.overlap[:3]}")


async def index_audit(env: Env, into: ParityLog, *, served: bool = True, state: str = "", plan: AclFilterMode | None = None) -> frozenset[str]:
    """Audit every viewer; the connectors whose stamps were read. With ``plan`` (the deployment's default mode) those are the ones the serving plan
    reads (`StampCurrency.read`: served, and switched to `scopes` by their own mode or the default)."""
    index = env.vdb.record_index()
    assert index is not None
    world, layer, oracle = env.world, OracleScopeLayer(), OracleLayer()
    apps = {a: env.graph.app_docs.get(a) for a in env.apps}
    if plan is not None:
        current = set((await StampCurrency(env.graph).read(env.apps, default=plan))[0])
        roots, blocked = {}, frozenset()
    elif served:
        current = {a for a, doc in apps.items() if app_is_served(doc)}
        roots: dict[str, int] = {}
        blocked: frozenset[str] = frozenset()
    else:
        current = {a for a, doc in apps.items() if app_is_current(doc)}
        roots = env.pending()
        blocked = frozenset(a for a, doc in apps.items() if parse((doc or {}).get(PENDING_KEY)))
    ids = [n.id for n in world.nodes]
    local = {env.loaded.graph.stamps.node_map[r].id: r for recs in env.loaded.records.values() for r in recs}
    has_doc = set(await index.read_scope(ORG, sorted(local)))
    into.audits += 1
    for viewer in world.users():
        flt = ScopeFilter.of(_prefixed(await layer.viewer_scopes(world, viewer), roots, blocked), current, version=SCOPE_FIELDS_VERSION,
                             generation=current_scope_generation())
        truth = oracle.explain(world, viewer, ids)
        sets = {arm: set(await index.record_ids(RecordIndexQuery(ORG, flt, arm=arm), limit=LIMIT)) for arm in ScopeArm}
        admitted, undecided = sets[ScopeArm.ADMITTED], sets[ScopeArm.UNDECIDED]
        if admitted & undecided or sets[ScopeArm.CANDIDATES] != admitted | undecided:
            into.overlap.append((state, viewer, sorted(admitted & undecided)[:3]))
        graph = {p for p in has_doc if _admits(truth, p, env)}
        answer = admitted | {p for p in undecided if p in graph}
        into.answers += 1
        into.undecided_seen += len(undecided)
        into.t1 += not undecided
        into.leaks += [(state, viewer, p) for p in sorted(admitted - graph)]
        into.missing += [(state, viewer, p) for p in sorted(graph - answer)]
    return frozenset(current)


def _admits(truth: dict[str, Any], prefixed: str, env: Env) -> bool:
    local = prefixed.split(":", 1)[1]
    node = env.world.node(local)
    return not node.deleted and not node.placeholder and truth[local].admitted
