"""The points the rarity of a query's words is counted over: points the search may read, never the organisation's.

A lexical score weighs a word by how few points have it. Counted over the organisation, points outside the filter would move the order of
the points inside it, so ``retrieval.search_sparse_counted`` is given the points to count over. They are chosen here, where every condition
of the request is known, the ones the function cannot see included (the conditions on point columns, the stamps of the scope filter).

The choice is the first ``MAX_POINTS`` points by group key, at most ``PER_GROUP`` of one group, among the points the request admits and whose
read access is established (a deferring scope filter also lets undecided points through to the access check; those are searched, not counted).
It never depends on a point outside that set, which rules out sizing it, or falling back, by the organisation's counts. A group key is a
random id, so the first ones are a fair sample; up to that many points it is every point (but for ``PER_GROUP``).
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from app.services.vector_db.pgvector.dense import _ALIVE_ROW, _BASE, _SCOPE_TYPES

if TYPE_CHECKING:
    from app.core.db import Tx
    from app.services.vector_db.pgvector.visibility import Scope

MAX_POINTS = 2_000
PER_GROUP = 16          # one long record must not stand for the whole scope
_EVERY_GROUP = 2**31 - 1
GROUPS = (500, 2_000, _EVERY_GROUP)          # how many groups to read, in turn, until the points are found

_MEMBERS = "retrieval.group_members m WHERE m.org_id = $1 AND m.collection_id = $2"


def scope_to_count(scope: Scope) -> Scope | None:
    """``scope`` over the points whose read access is established; None when the search leaves out no point of the organisation, so the kept
    counts of the organisation serve it."""
    if scope.scope_filter is not None:
        return replace(scope, scope_filter=replace(scope.scope_filter, defer=False)) if scope.scope_filter.defer else scope
    return None if scope.whole_org and scope.must_vrids is None and scope.extra is None else scope


def _first_groups(kinds: str, members: str) -> str:
    """The first ``$11`` groups by key of each member: the first ``$11`` of them all are among these."""
    return (f"SELECT x.group_key FROM unnest({members}) AS i(member_id) CROSS JOIN LATERAL ("
            f"SELECT m.group_key FROM {_MEMBERS} AND m.kind = {kinds} AND m.member_id = i.member_id ORDER BY m.group_key LIMIT $11) x")


def _arms() -> str:
    return " UNION ".join([_first_groups(str(kind), f"${kind + 4}::text[]") for kind in (1, 2, 3)] + ["SELECT unnest($8::text[])"])


def _stamped(first: int) -> str:
    """The groups that name an id the scope filter reads through, a superset of the ones it admits; ``first``: the number of its first
    parameter, in :func:`scope_filter.predicate`'s order."""
    apps, groups, reach = (f"${first + i}::text[]" for i in (1, 2, 3))
    return " UNION ".join(_first_groups(str(kind), ids) for kind, ids in ((1, apps), (2, groups), (3, groups), (4, reach), (5, reach)))


def groups_sql(scope: Scope, *, every: bool) -> tuple[str, str] | None:
    """``(groups, the conditions left to test on their points)``, or None for a scope that names no group. ``every``: read without a bound on
    the groups, so both lists are, and only the groups in both are probed."""
    if scope.must_vrids is not None:
        return "SELECT unnest($9::text[]) AS group_key", scope.probe(must=False)
    stamped = None if scope.scope_filter is None else _stamped(13 + len(replace(scope, scope_filter=None).extra_sql()[1]))
    if scope.whole_org:
        return None if stamped is None else (stamped, scope.tail())
    if stamped is not None and every:
        return f"({_arms()}) INTERSECT ({stamped})", scope.tail()
    return _arms(), scope.tail()


def counted_sql(scope: Scope, *, every: bool) -> str:
    """The points to count over, and in every row the number of groups read. Parameters as the dense statements number them: ``$10`` the
    points, ``$11`` the groups."""
    base = f"{_BASE} AND p.lex_terms IS NOT NULL AND {_ALIVE_ROW}"
    groups = groups_sql(scope, every=every)
    if groups is None:
        return f"""/* pipeshub:pgvector.lexical_counted */
        WITH {_SCOPE_TYPES}
        SELECT p.point_sk, 0 AS groups FROM retrieval.points p WHERE {base}{scope.tail()} ORDER BY p.group_key, p.point_sk LIMIT $10"""
    names, conditions = groups
    return f"""/* pipeshub:pgvector.lexical_counted */
        WITH {_SCOPE_TYPES},
        g AS MATERIALIZED (SELECT DISTINCT n.group_key FROM ({names}) n ORDER BY n.group_key LIMIT $11)
        SELECT c.point_sk, (SELECT count(*) FROM g) AS groups FROM (
          SELECT x.point_sk FROM (SELECT g.group_key FROM g ORDER BY g.group_key OFFSET 0) o CROSS JOIN LATERAL (
            SELECT p.point_sk FROM retrieval.points p WHERE {base} AND p.group_key = o.group_key{conditions} LIMIT {PER_GROUP}) x
           ORDER BY o.group_key LIMIT $10) c"""


async def points(tx: Tx, org: str, collection_id: int, space_id: int, scope: Scope | None) -> list[int] | None:
    """What ``p_counted`` of the function takes: the points, or None for the organisation's counts. A statement that read too few
    groups to find them is followed by one that reads more, which finds the same points and then others: how many were asked never shows in
    the choice."""
    if scope is None:
        return None
    if scope.matches_nothing:
        return []
    rows: list = []
    steps = GROUPS
    if scope.scope_filter is not None:
        steps = (GROUPS[0], _EVERY_GROUP)       # reading every group probes only the ones both lists name: cheaper than a second window
    elif scope.whole_org and scope.must_vrids is None:
        steps = (_EVERY_GROUP,)                 # conditions on point columns alone: the statement reads no groups
    for groups in steps:
        args = (org, collection_id, space_id, None, *scope.args(), MAX_POINTS, groups, scope.keys(), *scope.extra_sql()[1])
        rows = await tx.fetch(counted_sql(scope, every=groups == _EVERY_GROUP), *args)
        if len(rows) >= MAX_POINTS or (rows and rows[0]["groups"] < groups):
            break
    return [r["point_sk"] for r in rows]
