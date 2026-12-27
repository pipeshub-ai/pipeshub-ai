"""Verify: kg equals what the graph says, both ways.

For one connector: its nodes are read from graph.nodes in keyset batches, the rows kg should hold for them are derived (model.derive) and compared with what kg holds (records, the links
of the children, the grants on the nodes); what kg holds for the connector that no node of the graph accounts for is extra. For the org's principals: the closure rows of every user. The
digest is the SHA-256 of the expected rows in a fixed order. Two more checks that the writers cannot make: every record row's ``sk`` is the one ``kg.node_keys`` holds for its
``(coll, id)`` (``w_records_upsert`` takes any sk), and every connector the graph shares a hierarchy parent or a group with another connector for is marked ``cross_app``: kg may mark
more than the graph needs (the mark is sticky, written once), never less. And no grant carries a placement mark its rows no longer give (``grant_marks``).
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from app.services.graph_db.postgres.kg import grant_marks
from app.services.graph_db.postgres.kg.model import Key, derive_off_loop
from app.services.graph_db.postgres.kg.reader import (
    load_sks,
    records_after,
    seeks,
    snapshot,
)
from app.services.graph_db.postgres.kg.stamp import StampStats, stamp_app

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable

    from app.core.db import Tx

PAGE = 2000
LIMIT = 100                        # examples of one kind of difference kept in a result
# The verify's checks by key: each row they test is looked up by a seek (the first row at or after the key in the key's unique index, kept when it is the key;
# a range of one value for a multi-row read), as kg/read.py reads. Written as joins, on an org the statistics did not know yet (put at a row), the planner
# read the org on org_id alone once per row: verify_orphan_links crossed the org's links with its records, over 120 s for 47,000 links, past the timeout.
VERIFY_SK = """/* pipeshub:kg.verify_sk */ SELECT r.sk, r.coll, r.id, k.sk AS key_sk FROM kg.records r
    LEFT JOIN LATERAL (SELECT * FROM (SELECT k.sk, k.id FROM kg.node_keys k WHERE k.org_id = $1 AND k.coll = r.coll AND k.id >= r.id ORDER BY k.coll, k.id LIMIT 1) k
      WHERE k.id = r.id OFFSET 0) k ON true
    WHERE r.org_id = $1 AND r.app_sk = $2 AND k.sk IS DISTINCT FROM r.sk ORDER BY r.sk LIMIT $3"""
# The links under one of the connector's records whose child row is gone: under reader.seeks.
ORPHAN_LINKS = """/* pipeshub:kg.verify_orphan_links */ SELECT p.sk AS parent_sk, l.kind, l.child_sk FROM kg.records p
    CROSS JOIN LATERAL (SELECT l.kind, l.child_sk FROM kg.links l WHERE l.org_id = $1 AND l.parent_sk >= p.sk AND l.parent_sk <= p.sk ORDER BY l.parent_sk OFFSET 0) l
    WHERE p.org_id = $1 AND p.app_sk = $2
      AND NOT EXISTS (SELECT 1 FROM (SELECT c.sk FROM kg.records c WHERE c.org_id = $1 AND c.sk >= l.child_sk ORDER BY c.sk LIMIT 1) c WHERE c.sk = l.child_sk)
    ORDER BY p.sk, l.child_sk LIMIT $3"""
# A grant row without a connector whose node is gone (the per-connector scan cannot find it), and an access list of the connector whose record row is gone.
ORPHAN_GRANTS = """/* pipeshub:kg.verify_orphan_grants */ SELECT m.principal_sk, m.node_sk, m.gtype FROM kg.scope_members m WHERE m.org_id = $1 AND m.app_sk IS NULL
      AND NOT EXISTS (SELECT 1 FROM (SELECT r.sk FROM kg.records r WHERE r.org_id = $1 AND r.sk >= m.node_sk ORDER BY r.sk LIMIT 1) r WHERE r.sk = m.node_sk)
    ORDER BY m.node_sk LIMIT $2"""
ORPHAN_SCOPES = """/* pipeshub:kg.verify_orphan_scopes */ SELECT s.sk FROM kg.scopes s WHERE s.org_id = $1 AND s.app_sk = $2
      AND NOT EXISTS (SELECT 1 FROM (SELECT r.sk FROM kg.records r WHERE r.org_id = $1 AND r.sk >= s.sk ORDER BY r.sk LIMIT 1) r WHERE r.sk = s.sk)
    ORDER BY s.sk LIMIT $3"""


@dataclass
class Result:
    expected: int = 0
    missing: list[str] = field(default_factory=list)     # expected and not in kg (at most LIMIT examples)
    extra: list[str] = field(default_factory=list)       # in kg and not expected
    changed: list[str] = field(default_factory=list)     # in both, different
    digest: str = ""
    counts: dict[str, int] = field(default_factory=dict)  # how many of each kind there are, whatever was kept

    @property
    def ok(self) -> bool:
        return not (self.missing or self.extra or self.changed)

    def note(self, kind: str, item: str) -> None:
        """Count one difference of ``kind`` and keep it as an example while fewer than LIMIT are kept."""
        self.counts[kind] = self.counts.get(kind, 0) + 1
        kept = getattr(self, kind)
        if len(kept) < LIMIT:
            kept.append(item)

    def note_all(self, kind: str, items: Iterable[str]) -> None:
        for item in items:
            self.note(kind, item)

    def summary(self) -> str:
        n = {k: self.counts.get(k, len(getattr(self, k))) for k in ("missing", "extra", "changed")}
        return f"expected={self.expected} missing={n['missing']} extra={n['extra']} changed={n['changed']}"

    def __add__(self, other: Result) -> Result:
        out = Result(self.expected + other.expected, self.missing[:LIMIT], self.extra[:LIMIT], self.changed[:LIMIT],
                     hashlib.sha256((self.digest + other.digest).encode()).hexdigest(),
                     {k: self.counts.get(k, len(getattr(self, k))) + other.counts.get(k, len(getattr(other, k))) for k in ("missing", "extra", "changed")})
        for k in ("missing", "extra", "changed"):
            getattr(out, k).extend(getattr(other, k)[:max(0, LIMIT - len(getattr(out, k)))])
        return out


def _compare(res: Result, exp: dict[str, str], act: dict[str, str]) -> None:
    for k, v in exp.items():
        if k not in act:
            res.note("missing", f"{k} {v}")
        elif act[k] != v:
            res.note("changed", f"{k} expected {v} got {act[k]}")
    for k, v in act.items():
        if k not in exp:
            res.note("extra", f"{k} {v}")


def _line(row: dict, cols: tuple[str, ...]) -> str:
    return repr(tuple(row.get(c) for c in cols))


# The app and its record groups, in (collection, id) order (no index by connector: the org's groups are few beside its records).
APP_GROUPS = """/* pipeshub:kg.app_nodes */ SELECT n.coll, n.id FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = ANY($2::text[])
    AND ((n.coll = 'apps' AND n.id = $3) OR (n.coll = 'recordGroups' AND n.doc->>'connectorId' = $3)) AND (n.coll, n.id) > ($4, $5) ORDER BY n.coll, n.id LIMIT $6"""


async def app_nodes(tx: Tx, org: str, app_id: str, after: Key | None, limit: int) -> list[Key]:
    """The next page of a connector's nodes: the app and its record groups in (collection, id) order, then its records in byte order of id (at most 1,000 of them a page). A page
    costs its own rows, wherever the cursor is."""
    c0, i0 = after if after else ("", "")
    out: list[Key] = []
    if c0 != "records":
        out = [(r["coll"], r["id"]) for r in await tx.fetch(APP_GROUPS, org, ["apps", "recordGroups"], app_id, c0, i0, limit)]
        i0 = ""
    if len(out) < limit:
        out += [("records", i) for i in await records_after(tx, org, app_id, i0, limit - len(out))]
    return out


async def _readonly(tx: Tx, org: str):  # noqa: ANN202
    async def allocate(existing: set[Key]) -> dict[Key, int]:
        return await load_sks(tx, org, existing)
    return allocate


async def _check_page(tx: Tx, org: str, page: list[Key], alloc: Callable[..., Awaitable[dict[Key, int]]], res: Result, h: hashlib._Hash) -> tuple[set[int], set[int]]:
    """One page of a connector's nodes against kg: their records, links and grants. Returns the sks the graph explains and the connectors the page shares parents or groups with."""
    focus = set(page)
    snap = await snapshot(tx, org, focus, alloc)
    if lacking := sorted(k for k in snap.nodes if k not in snap.sk):     # a node of the graph that is connected to this connector and kg has no key for: it came after the copy
        res.note_all("missing", [f"k|{k[0]}:{k[1]} (no node key)" for k in lacking[:LIMIT]])
    try:
        d = await derive_off_loop(focus, snap)
    except KeyError as e:               # a node (or a neighbour) kg has no key for: the copy has not reached it
        res.note("missing", f"k|{e} (no node key)")
        return set(), set()
    sks = sorted(d.records)
    cols = tuple(sorted({c for row in d.records.values() for c in row}))
    exp = {f"r|{sk}": _line(d.records[sk], cols) for sk in sks}
    exp |= {f"l|{p}|{k}|{c}": "" for (p, k, c) in d.links}
    exp |= {f"g|{p}|{n}|{g}": repr(v) for (p, n, g), v in d.grants.items() if n in d.grant_nodes}
    act: dict[str, str] = {}
    if sks:
        for r in await tx.fetch("""/* pipeshub:kg.verify_records */ SELECT * FROM kg.records WHERE org_id = $1 AND sk = ANY($2::bigint[])""", org, sks):
            act[f"r|{r['sk']}"] = _line(dict(r), cols)
        for r in await tx.fetch("""/* pipeshub:kg.verify_links */ SELECT parent_sk, kind, child_sk FROM kg.links WHERE org_id = $1 AND child_sk = ANY($2::bigint[])""", org, sks):
            act[f"l|{r['parent_sk']}|{r['kind']}|{r['child_sk']}"] = ""
        for r in await tx.fetch("""/* pipeshub:kg.verify_grants */ SELECT principal_sk, node_sk, gtype, role, app_sk, leaf FROM kg.scope_members WHERE org_id = $1 AND node_sk = ANY($2::bigint[])""", org, sks):
            act[f"g|{r['principal_sk']}|{r['node_sk']}|{r['gtype']}"] = repr((r["role"], r["app_sk"], r["leaf"]))
    _compare(res, exp, act)
    res.expected += len(exp)
    for k in sorted(exp):
        h.update(f"{k}={exp[k]}\n".encode())
    return set(sks), d.cross_apps



async def verify_app(tx: Tx, org: str, app_id: str) -> Result:
    """Everything kg holds for one connector against the graph. Call under the connector's lock, in a unit that stays open for the whole read."""
    res = Result()
    h = hashlib.sha256()
    expected_sks: set[int] = set()
    cross: set[int] = set()
    alloc = await _readonly(tx, org)
    after: Key | None = None
    while True:
        page = await app_nodes(tx, org, app_id, after, PAGE)
        if not page:
            break
        after = page[-1]
        sks_, cross_ = await _check_page(tx, org, page, alloc, res, h)
        expected_sks |= sks_
        cross |= cross_
    app_sk = (await load_sks(tx, org, {("apps", app_id)})).get(("apps", app_id))
    if app_sk is not None:
        sk_after = 0
        while True:        # kg rows of the connector that no node of the graph explains
            rows = await tx.fetch("""/* pipeshub:kg.verify_extra_records */ SELECT sk FROM kg.records WHERE org_id = $1 AND app_sk = $2 AND sk > $3 ORDER BY sk LIMIT $4""", org, app_sk, sk_after, PAGE)
            if not rows:
                break
            sk_after = rows[-1]["sk"]
            res.note_all("extra", [f"r|{r['sk']} (no node)" for r in rows if r["sk"] not in expected_sks])
        cur = (0, 0, "")
        while True:
            rows = await tx.fetch("""/* pipeshub:kg.verify_extra_grants */ SELECT principal_sk, node_sk, gtype FROM kg.scope_members WHERE org_id = $1 AND app_sk = $2
                AND (node_sk, principal_sk, gtype) > ($3, $4, $5) ORDER BY node_sk, principal_sk, gtype LIMIT $6""", org, app_sk, *cur, PAGE)
            if not rows:
                break
            cur = (rows[-1]["node_sk"], rows[-1]["principal_sk"], rows[-1]["gtype"])
            res.note_all("extra", [f"g|{r['principal_sk']}|{r['node_sk']}|{r['gtype']} (no node)" for r in rows if r["node_sk"] not in expected_sks])
        cur = (0, 0, "")
        while (cur := await _check_marks(tx, org, app_sk, cur, PAGE, res)) is not None:
            pass
        # a record row whose sk is not the one node_keys holds for its (coll, id): the writers take any sk
        res.note_all("changed", [f"s|{r['sk']} {r['coll']}:{r['id']} (node_keys holds {r['key_sk']})" for r in await tx.fetch(
            VERIFY_SK, org, app_sk, LIMIT)])
    if app_sk is not None:
        async with seeks(tx):
            orphans = await tx.fetch(ORPHAN_LINKS, org, app_sk, LIMIT)
        for r in orphans:
            res.note("extra", f"l|{r['parent_sk']}|{r['kind']}|{r['child_sk']} (child gone)")        # a link under one of this connector's records whose child row is gone
    for r in await tx.fetch(ORPHAN_GRANTS, org, LIMIT):
        res.note("extra", f"g|{r['principal_sk']}|{r['node_sk']}|{r['gtype']} (node gone)")      # a grant on a node that is gone leaves its row without a connector: the per-connector scan cannot find it
    if app_sk is not None:
        for r in await tx.fetch(ORPHAN_SCOPES, org, app_sk, LIMIT):
            res.note("extra", f"sc|{r['sk']} (node gone)")        # an access list of this connector whose record row is gone: no reader counts it; a restart backfill removes it
    if cross:   # superset: kg may mark a connector the graph no longer needs marked, never miss one
        marked = {r["app_sk"] for r in await tx.fetch("""/* pipeshub:kg.verify_cross */ SELECT app_sk FROM kg.projection_state WHERE org_id = $1 AND cross_app AND app_sk = ANY($2::bigint[])""",
                                                      org, sorted(cross))}
        res.note_all("missing", [f"x|{sk} (shares a parent or group with another connector, not marked)" for sk in sorted(cross - marked)])
    st = StampStats()                                      # every record's stamps against a fresh compile (a dry run of the stamper, which reads the graph)
    after_id: str | None = None
    while True:
        after_id = await stamp_app(tx, org, app_id, after_id, PAGE, st, dry=True)
        if after_id is None:
            break
    res.note_all("changed", st.diffs)
    res.digest = h.hexdigest()
    return res


async def _check_marks(tx: Tx, org: str, app_sk: int, after: tuple[int, int, str], page: int, res: Result) -> tuple[int, int, str] | None:
    """One page of the connector's grants: a placement mark their rows no longer give (``grant_marks.unsafe``) would leave a chain-top off the browse. A mark not written
    yet leaves nothing out, so only these differ. Where the next page goes on, or None after the last."""
    rows = await grant_marks.app_page(tx, org, app_sk, after, page)
    res.note_all("changed", [f"m|{r['principal_sk']}|{r['node_sk']}|{r['gtype']} (marks {r['parent_held']}, {r['node_group']}; rows give {r['want_held']}, {r['want_group']})"
                             for r in rows if grant_marks.unsafe(r)])
    return (rows[-1]["node_sk"], rows[-1]["principal_sk"], rows[-1]["gtype"]) if len(rows) == page else None


async def verify_principals(tx: Tx, org: str) -> Result:
    """The closure rows of every user of the org."""
    res = Result()
    h = hashlib.sha256()
    alloc = await _readonly(tx, org)
    expected_users: set[int] = set()
    after = ""
    while True:
        rows = await tx.fetch("""/* pipeshub:kg.verify_users */ SELECT id FROM graph.nodes WHERE org_id = $1 AND coll = 'users' AND id > $2 ORDER BY id LIMIT $3""", org, after, PAGE)
        if not rows:
            break
        after = rows[-1]["id"]
        focus = {("users", r["id"]) for r in rows}
        snap = await snapshot(tx, org, focus, alloc, closure_only=True)
        if lacking := sorted(k for k in snap.nodes if k not in snap.sk):
            res.note_all("missing", [f"k|{k[0]}:{k[1]} (no node key)" for k in lacking[:LIMIT]])
        try:
            d = await derive_off_loop(focus, snap)
        except KeyError as e:
            res.note("missing", f"k|{e} (no node key)")
            continue
        expected_users |= d.closure_users
        exp = {f"c|{u}|{p}|{a}": v for (u, p, a), v in d.closure.items()}
        act: dict[str, str] = {}
        if d.closure_users:
            for r in await tx.fetch("""/* pipeshub:kg.verify_closure */ SELECT user_sk, principal_sk, app_sk, via FROM kg.principal_closure WHERE org_id = $1 AND user_sk = ANY($2::bigint[])""",
                                    org, sorted(d.closure_users)):
                act[f"c|{r['user_sk']}|{r['principal_sk']}|{r['app_sk']}"] = r["via"]
        _compare(res, exp, act)
        res.expected += len(exp)
        for k in sorted(exp):
            h.update(f"{k}={exp[k]}\n".encode())
    cur = (0, 0, 0)
    while True:
        rows = await tx.fetch("""/* pipeshub:kg.verify_extra_closure */ SELECT user_sk, principal_sk, app_sk FROM kg.principal_closure WHERE org_id = $1
            AND (user_sk, principal_sk, app_sk) > ($2, $3, $4) ORDER BY user_sk, principal_sk, app_sk LIMIT $5""", org, *cur, PAGE)
        if not rows:
            break
        cur = (rows[-1]["user_sk"], rows[-1]["principal_sk"], rows[-1]["app_sk"])
        res.note_all("extra", [f"c|{r['user_sk']}|{r['principal_sk']}|{r['app_sk']} (no user)" for r in rows if r["user_sk"] not in expected_users])
    res.digest = h.hexdigest()
    return res


# ---- the chunked verify of the periodic net -------------------------------------------------------------------------------------------------------
# One page of the verify at a time, each in a snapshot of its own, so a connector too large to verify in one unit is verified over several passes. Every page is an index range
# (the next keys of the connector in graph.nodes, the next sks of kg.records, the next grants of kg.scope_members), self-consistent in its own snapshot; the caller skips a page
# when the connector is not served in it (a change waits in the log: kg is behind by design). It makes the checks of the promotion's verify except the three orphan scans
# (links without a child, grants without a connector, access lists without a record), which read a whole connector in one statement.
@dataclass
class Cursor:
    """Where a chunked verify of one connector goes on, and what it found so far."""
    phase: str = "nodes"                     # nodes, stamps, ghosts, grants, marks
    after: Key | None = None                 # nodes: the last key checked
    after_id: str | None = None              # stamps: the last record id compiled
    sk_after: int = 0                        # ghosts: the last sk checked
    grant_after: tuple[int, int, str] = (0, 0, "")
    marks_after: tuple[int, int, str] = (0, 0, "")
    pages: int = 0
    res: Result = field(default_factory=Result)


# Under reader.seeks, each page a range of its index in the index's order and each row's key, node and record a seek, whatever the statistics say: on an org they did not know yet, the
# planner read the connector's records by records_id bounded on the org alone, and all of the org's keys for every one of them.
GHOSTS = """/* pipeshub:kg.verify_chunk_ghosts */ SELECT r.sk, r.coll, r.id, k.sk AS key_sk, x.found IS NULL AS ghost
    FROM (SELECT * FROM kg.records r WHERE r.org_id = $1 AND (r.app_sk, r.sk) > ($2, $3) AND r.app_sk <= $2 ORDER BY r.app_sk, r.sk LIMIT $4) r
    LEFT JOIN LATERAL (SELECT * FROM (SELECT k.sk, k.id FROM kg.node_keys k WHERE k.org_id = $1 AND k.coll = r.coll AND k.id >= r.id ORDER BY k.coll, k.id LIMIT 1) k
      WHERE k.id = r.id OFFSET 0) k ON true
    LEFT JOIN LATERAL (SELECT 1 AS found FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = CASE r.coll WHEN 1 THEN 'apps' WHEN 2 THEN 'recordGroups' ELSE 'records' END AND n.id = r.id
      AND (n.coll = 'apps' OR n.doc->>'connectorId' = $5) LIMIT 1) x ON true
    ORDER BY r.app_sk, r.sk"""
# The index of a connector's grants orders them by node only, so the grants of one node are sorted: ``seeks(ties=True)``.
GRANT_GHOSTS = """/* pipeshub:kg.verify_chunk_grants */ SELECT g.principal_sk, g.node_sk, g.gtype, r.sk IS NULL AS ghost
    FROM (SELECT * FROM kg.scope_members m WHERE m.org_id = $1 AND (m.app_sk, m.node_sk, m.principal_sk, m.gtype) > ($2, $3, $4, $5) AND m.app_sk <= $2
          ORDER BY m.app_sk, m.node_sk, m.principal_sk, m.gtype LIMIT $6) g
    LEFT JOIN LATERAL (SELECT * FROM (SELECT r.sk FROM kg.records r WHERE r.org_id = $1 AND r.sk >= g.node_sk ORDER BY r.sk LIMIT 1) r WHERE r.sk = g.node_sk OFFSET 0) r ON true
    ORDER BY g.app_sk, g.node_sk, g.principal_sk, g.gtype"""


async def verify_chunk(tx: Tx, org: str, app_id: str, cur: Cursor, *, page: int | None = None) -> bool:
    """Advance the verify of one connector by one page, recording what it finds in ``cur.res``. True when every phase is done. Call in a read unit that is not held open between pages."""
    cur.pages += 1
    res = cur.res
    page = page or PAGE
    if cur.phase == "nodes":
        keys = await app_nodes(tx, org, app_id, cur.after, page)
        if not keys:
            cur.phase = "stamps"
            return False
        cur.after = keys[-1]
        _, cross = await _check_page(tx, org, keys, await _readonly(tx, org), res, hashlib.sha256())
        if cross:
            marked = {r["app_sk"] for r in await tx.fetch("""/* pipeshub:kg.verify_cross */ SELECT app_sk FROM kg.projection_state WHERE org_id = $1 AND cross_app AND app_sk = ANY($2::bigint[])""",
                                                          org, sorted(cross))}
            res.note_all("missing", [f"x|{sk} (shares a parent or group with another connector, not marked)" for sk in sorted(cross - marked)])
        return False
    if cur.phase == "stamps":
        st = StampStats()
        cur.after_id = await stamp_app(tx, org, app_id, cur.after_id, page, st, dry=True)
        res.note_all("changed", st.diffs)
        if cur.after_id is None:
            cur.phase = "ghosts"
        return False
    app_sk = (await load_sks(tx, org, {("apps", app_id)})).get(("apps", app_id))
    if app_sk is None:
        return True
    if cur.phase == "ghosts":
        async with seeks(tx):
            rows = await tx.fetch(GHOSTS, org, app_sk, cur.sk_after, page, app_id)
        if not rows:
            cur.phase = "grants"
            return False
        cur.sk_after = rows[-1]["sk"]
        res.note_all("extra", [f"r|{r['sk']} (no node)" for r in rows if r["ghost"]])
        res.note_all("changed", [f"s|{r['sk']} {r['coll']}:{r['id']} (node_keys holds {r['key_sk']})" for r in rows if not r["ghost"] and r["key_sk"] != r["sk"]])
        return False
    if cur.phase == "marks":
        nxt = await _check_marks(tx, org, app_sk, cur.marks_after, page, res)
        if nxt is None:
            return True
        cur.marks_after = nxt
        return False
    async with seeks(tx, ties=True):
        rows = await tx.fetch(GRANT_GHOSTS, org, app_sk, *cur.grant_after, page)
    if not rows:
        cur.phase = "marks"
        return False
    cur.grant_after = (rows[-1]["node_sk"], rows[-1]["principal_sk"], rows[-1]["gtype"])
    res.note_all("extra", [f"g|{r['principal_sk']}|{r['node_sk']}|{r['gtype']} (no node)" for r in rows if r["ghost"]])
    return False
