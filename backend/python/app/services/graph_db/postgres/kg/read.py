"""The access check from kg: which of the asked nodes the viewer may open, decided from the stamped classes instead of the walk. On unless ``PG_KG_READ=0``.

The switch is per node and fails closed to today's walk (``access.accessible_rows``). A node is answered from kg only when its connector is served (``drainer.serves``: enforced,
verified by this code, nothing waiting that can alter it, no restamp job hiding it whole) and the row is stamped and not hidden; every other node, and the whole call when the switch is off,
inside an explicit transaction, for the system role or failing, takes the walk. The two answers are merged. What the walk keeps for itself:

- a row with no class (refused by the compiler), a placeholder, a record of no connector (``r13`` true or not yet stamped: NULL), a row with no ``path`` (not stamped, a cycle or a chain
  too deep), a hidden row (``fence_job``), an id kg does not hold and an id held in two collections;
- every virtual record id (kg has no index for them yet);
- a node whose class names a literal that kg itself cannot vouch for (see :func:`class_verdicts`).

The viewer is the walk's own description (``get_knowledge_hub_access_v3``: the principals, the gated connectors and the grants per connector, or a gate whose grants are read per node:
``access.grants_of``). What differs between the two answers is how
a node is decided: the walk follows the hierarchy of each node, kg evaluates the node's class (``kg.scope_classes``) against those grants.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.services.graph_db.postgres import access as access_sql
from app.services.graph_db.postgres.kg import drainer, flush, net
from app.services.graph_db.postgres.kg.listing import held_elsewhere
from app.telemetry.backend import METRICS_BACKEND

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.core.db import KernelDB, Tx

logger = logging.getLogger(__name__)
ENV = "PG_KG_READ"
SELF = "@self"
CHUNK = 10_000
# What LITERALS answers for a literal (its id and whether it is deleted, or None when kg cannot vouch for it) depends on the org's kg rows only, not on the viewer: it is kept per org
# for the epoch it was read at (:class:`_Literals`), up to this many literals in all: about 200 bytes each, so at most about 65 MB a process (a 10M org's connectors name
# about 210,000). An answer past the cap is read, not kept.
LITERAL_CACHE_MAX = 300_000

LITERAL_CACHE = METRICS_BACKEND.counter("pipeshub_kg_literal_cache_total", "Literals a class verdict needed, by where their answer came from (hit: kept for the epoch; shared: kept by "
                                         "a read of the same epoch this one waited for; miss: read), and answers read but not kept because the cache is full (full)", ["result"])
LITERAL_CACHE_SIZE = METRICS_BACKEND.gauge("pipeshub_kg_literal_cache_entries", "Literals this process keeps, every org", [])
ANSWERS = METRICS_BACKEND.counter("pipeshub_kg_read_nodes_total", "Nodes an access check decided, by who answered", ["answer"])
FALLBACKS = METRICS_BACKEND.counter("pipeshub_kg_read_fallback_total", "Nodes (or whole calls) that kg handed to the walk, by reason", ["reason"])

# Every lookup by key below is a seek: the first row at or after the key in the key's unique index (``k >= q.k ORDER BY k LIMIT 1``), kept only when it is the key. Of the org's
# indexes only that one returns its rows in key order, and PROFILE turns sorts off, so the plan is that index whatever the statistics say. With ``k = q.k`` any index on the org
# answers too: when the statistics knew only small orgs and the asked org's rows were newer (its first large sync, before autovacuum analyses the table) the planner chose to
# scan the whole org once per asked key. OFFSET 0 keeps a seek's key check in its own subquery, so the plan shows it next to the seek (``s.id = q.id``) as the union does.
# The asked nodes: apps, record groups and records, one seek per id and collection, and the connector of each by its key. ``hidden`` is the record's own mark; the connector-wide
# one (a restamp job that hides the whole connector) is part of ``drainer.serves``.
BY_ID = """/* pipeshub:kg.read_rows */ SELECT r.coll, r.id, r.kind, r.deleted, r.placeholder, r.class_id, r.r13, r.path IS NULL AS no_path, r.fence_job IS NOT NULL AS hidden, a.id AS app_id
    FROM unnest($2::text[]) AS q(id)
    CROSS JOIN LATERAL (SELECT * FROM (SELECT * FROM kg.records k WHERE k.org_id = $1 AND k.coll = 1 AND k.id >= q.id ORDER BY k.id LIMIT 1) s WHERE s.id = q.id
        UNION ALL SELECT * FROM (SELECT * FROM kg.records k WHERE k.org_id = $1 AND k.coll = 2 AND k.id >= q.id ORDER BY k.id LIMIT 1) s WHERE s.id = q.id
        UNION ALL SELECT * FROM (SELECT * FROM kg.records k WHERE k.org_id = $1 AND k.coll = 3 AND k.id >= q.id ORDER BY k.id LIMIT 1) s WHERE s.id = q.id) r
    LEFT JOIN LATERAL (SELECT * FROM (SELECT * FROM kg.node_keys n WHERE n.org_id = $1 AND n.sk >= r.app_sk ORDER BY n.sk LIMIT 1) s WHERE s.sk = r.app_sk AND s.coll = 1 OFFSET 0) a
        ON true"""
CLASSES = """/* pipeshub:kg.read_classes */ SELECT c.id, c.clauses FROM unnest($2::bigint[]) AS q(id)
    CROSS JOIN LATERAL (SELECT * FROM (SELECT * FROM kg.scope_classes k WHERE k.org_id = $1 AND k.id >= q.id ORDER BY k.id LIMIT 1) s WHERE s.id = q.id OFFSET 0) c"""
# A literal is a node a grant can open the records below. A record that is a literal must have a child kg holds (a hierarchy child by ``parent_sk`` or a non-primary parent link, kinds as
# kg.model.LINK_HIERARCHY): its ``leaf`` flag alone is not trusted, because a stale flag is the only thing between a grant on a childless record and the records the class says it opens.
# Both children are found by a seek as well (the first child at or after the node in records_parent, and in links_pkey). The literals kg vouches for come back as two arrays (their
# keys and ids) in one row: a listing asks about every literal of a connector, and as a row each they took longer to decode than to read. A literal whose id kg holds in another
# of apps, groups and records is not vouched for either (a seek of records_id per other collection): a grant is named by its id, and the walk's answer to an id held in two
# is by id (``decide``'s "ambiguous"), so the walk decides its class whether the grants are read by id or by key.
LITERALS = """/* pipeshub:kg.read_literals */ SELECT coalesce(array_agg(r.sk), '{}') AS sks, coalesce(array_agg(r.id), '{}') AS ids, coalesce(array_agg(r.deleted), '{}') AS deleted FROM unnest($2::bigint[]) AS q(sk)
    CROSS JOIN LATERAL (SELECT * FROM (SELECT * FROM kg.records k WHERE k.org_id = $1 AND k.sk >= q.sk ORDER BY k.sk LIMIT 1) s WHERE s.sk = q.sk OFFSET 0) r
    WHERE r.leaf IS FALSE AND (r.kind <> 3 OR coalesce((SELECT true FROM (SELECT c.parent_sk FROM kg.records c WHERE c.org_id = r.org_id AND c.parent_sk >= r.sk ORDER BY c.parent_sk LIMIT 1) x WHERE x.parent_sk = r.sk),
        (SELECT true FROM (SELECT l.parent_sk, l.kind FROM kg.links l WHERE l.org_id = r.org_id AND (l.parent_sk, l.kind) >= (r.sk, 1) ORDER BY l.parent_sk, l.kind LIMIT 1) x
            WHERE x.parent_sk = r.sk AND x.kind = 1), false))
      AND NOT """ + held_elsewhere("r")
# The org's kg write epoch (kg_0034): the sum of its write marks, the kg.counts rows under app_sk 0 and facet 0 (marks, not counts: no connector has key 0). Two snapshots that
# read the same sum saw the same committed writes to kg.records and kg.links, which is all :data:`LITERALS` reads. Each chunk of the literals carries the epoch of its own snapshot.
EPOCH_SQL = "(SELECT coalesce(sum(m.n), 0)::bigint FROM kg.counts m WHERE m.org_id = $1 AND m.app_sk = 0 AND m.facet = 0)"
EPOCH = f"/* pipeshub:kg.read_epoch */ SELECT {EPOCH_SQL}"
LITERALS = LITERALS.replace(" FROM unnest($2::bigint[]) AS q(sk)", f", {EPOCH_SQL} AS epoch FROM unnest($2::bigint[]) AS q(sk)", 1)
# With no statistics a bitmap scan of the whole org can look cheaper than the index searches an array of ids needs (custom plans, plan_cache_mode, are the other half of the
# profile: set here, as the walk that shares the check's snapshot plans better without them).
# With sorts off nothing but the key's index can answer a seek above; the read's other statements ask for no order (a join, GROUP BY or DISTINCT is hashed instead).
# The short lock and statement limits hand a blocked or slow read to the walk at once, instead of holding a pooled connection for the service's own limits.
# The knowledge-hub listing asks class_verdicts in a transaction of its own, without PROFILE (its pages are ordered): sorts are off for the literals' seeks only.
SORTS_OFF = """/* pipeshub:kg.read_sorts_off */ WITH s AS MATERIALIZED (SELECT current_setting('enable_sort') AS was) SELECT was, set_config('enable_sort', 'off', true) FROM s"""
SORTS_BACK = "/* pipeshub:kg.read_sorts_back */ SELECT set_config('enable_sort', $1, true)"
# JIT is off as well: the planner's estimate of a seek per asked id passes jit_above_cost at about 9,500 ids (a CHUNK), and compiling the statement then costs more than reading it.
# Statement timeout is capped at 2s without raising a shorter active unit limit (e.g. an access-check deadline).
PROFILE = """/* pipeshub:kg.read_profile */ WITH cur AS (SELECT NULLIF(setting::bigint, 0) AS ms FROM pg_settings WHERE name = 'statement_timeout')
    SELECT set_config('enable_bitmapscan', 'off', true), set_config('enable_sort', 'off', true), set_config('lock_timeout', '200ms', true),
    set_config('statement_timeout', COALESCE(LEAST((SELECT ms FROM cur), 2000), 2000)::text || 'ms', true),
    set_config('jit', 'off', true), set_config('plan_cache_mode', 'force_custom_plan', true)"""


def enabled() -> bool:
    """On unless PG_KG_READ=0 (the off switch): with 0 nothing reads kg and every check is the walk's. Unset and 1 are on; any other value raises (``flush.check_env``). Whatever this
    says, a connector that is not served, a node kg cannot decide and a read that is blocked or slow take the walk."""
    flush.check_env()
    return os.environ.get(ENV) != "0"


class _Literals:
    """What :data:`LITERALS` answered per literal (sk -> (id, deleted), or None: not vouched for), per org, for one epoch of the org's kg writes. Answers are kept only when the
    statement that read them saw the epoch they are kept under (one snapshot); answers read at a newer epoch replace the org's. Bounded by LITERAL_CACHE_MAX literals in all."""

    def __init__(self) -> None:
        self.by_org: dict[str, tuple[int, dict[int, tuple[str, bool] | None]]] = {}

    def size(self) -> int:
        return sum(len(m) for _, m in self.by_org.values())

    def at(self, org: str, epoch: int) -> dict[int, tuple[str, bool] | None]:
        """The answers kept for the org at ``epoch`` (empty when none, or kept at another epoch, which go)."""
        got = self.by_org.get(org)
        return got[1] if got is not None and got[0] == epoch else {}

    def keep(self, org: str, epoch: int, answers: dict[int, tuple[str, bool] | None]) -> bool:
        """Keep ``answers`` (read at ``epoch``). Epochs only grow: answers of an older one than the org's kept answers (a unit begun before a write) are not kept.
        False only when the cap left no room for them."""
        got = self.by_org.get(org)
        if got is not None and got[0] > epoch:
            return True
        kept = got[1] if got is not None and got[0] == epoch else {}
        if self.size() - (len(got[1]) if got is not None else 0) + len(kept) + len(answers) > LITERAL_CACHE_MAX:
            return False
        kept.update(answers)
        self.by_org[org] = (epoch, kept)
        LITERAL_CACHE_SIZE.set(value=self.size())
        return True


LITERALS_KEPT = _Literals()
# The literals this process is reading now, per event loop, org and epoch: (their sks, set once the read has ended, its answers read at that epoch). Every listing of a connector asks for all of its
# literals (tens of thousands at 10M records), so after a start or a write to the org's kg, concurrent listings each read the same set: 16 at once read it 16 times, and each
# read took seconds. A unit of the same epoch that needs some of them waits for that read and takes its answers: the answers of one epoch are the same in every snapshot.
# They are handed over from the read itself, not only from the cache, which keeps nothing more once it is full.
_READING: dict[tuple[int, str, int], list[tuple[frozenset[int], asyncio.Event, dict[int, tuple[str, bool] | None]]]] = {}
# The longest a unit waits for others' reads in all, in seconds: its transaction is idle meanwhile, and a pooler ends a transaction idle too long (PgBouncer's
# idle_transaction_timeout, 30 s in deployment/docker-compose/postgres/pgbouncer.ini).
SHARED_WAIT_S = 10.0


async def literals(tx: Tx, org: str, lits: list[Any]) -> dict[int, tuple[str, bool] | None]:
    """:data:`LITERALS`' answer for each of ``lits`` (sks): the kept ones for the epoch this unit reads (after waiting for a read of them at that epoch in progress), the rest read
    (and kept when their read saw that epoch)."""
    epoch = await tx.fetchval(EPOCH, org)
    key = (id(asyncio.get_running_loop()), org, epoch)
    kept = LITERALS_KEPT.at(org, epoch)
    out = {sk: kept[sk] for sk in lits if sk in kept}
    need = [sk for sk in lits if sk not in kept]
    hit = len(out)
    # looked up again after each wait: a waiter woken by a read that kept nothing it needs finds the read another waiter started meanwhile
    until = asyncio.get_running_loop().time() + SHARED_WAIT_S
    while need and (flight := next(((done, read) for sks, done, read in _READING.get(key, ()) if not sks.isdisjoint(need)), None)) is not None:
        done, read = flight
        try:
            await asyncio.wait_for(done.wait(), until - asyncio.get_running_loop().time())
            spent = False
        except TimeoutError:
            spent = True                                # this unit's transaction has been idle long enough: it reads the rest itself
        got = {**read, **LITERALS_KEPT.at(org, epoch)}  # also after a spent wait: the chunks the other read has answered so far are not read again
        out.update({sk: got[sk] for sk in need if sk in got})
        need = [sk for sk in need if sk not in got]
        if spent:
            break
    LITERAL_CACHE.inc("hit", value=hit)
    LITERAL_CACHE.inc("shared", value=len(out) - hit)
    LITERAL_CACHE.inc("miss", value=len(need))
    if not need:
        return out
    mine: tuple[frozenset[int], asyncio.Event, dict[int, tuple[str, bool] | None]] = (frozenset(need), asyncio.Event(), {})
    _READING.setdefault(key, []).append(mine)
    try:
        for k in range(0, len(need), CHUNK):
            part = need[k:k + CHUNK]
            r = await tx.fetchrow(LITERALS, org, part)
            got: dict[int, tuple[str, bool] | None] = dict.fromkeys(part)
            got.update({sk: (i, gone) for sk, i, gone in zip(r["sks"], r["ids"], r["deleted"], strict=True)})
            out.update(got)
            # read at the epoch it is kept under: a unit that reads each statement at a new commit may have seen a later one
            if r["epoch"] == epoch:
                mine[2].update(got)
                if not LITERALS_KEPT.keep(org, epoch, got):
                    LITERAL_CACHE.inc("full", value=len(got))
    finally:
        mine[1].set()                                   # answered, or not (a failed read, another epoch): a waiter reads what it still needs itself
        reading = _READING[key]
        reading.remove(mine)
        if not reading:
            del _READING[key]
    return out


@dataclass
class Decision:
    admit: set[str] = field(default_factory=set)               # answered from kg: admitted (still to be shaped from the documents)
    walk: list[str] = field(default_factory=list)              # node ids the walk decides
    denied: int = 0                                            # answered from kg: not admitted
    deny: set[str] = field(default_factory=set)                # the same, by id
    apps: dict[str, str] = field(default_factory=dict)         # connector of each node kg decided


async def class_verdicts(tx: Tx, org: str, classes: dict[int, list[list[Any]]], granted: set[Any], *, by_sk: bool = False,
                         sorts_off_held: bool = False) -> dict[int, tuple[bool, bool] | None]:
    """Per class, ``(plain, own)`` for a viewer whose grants are ``granted`` (node ids): ``plain`` when some clause with no ``@self`` has every literal granted, ``own`` when a clause with
    ``@self`` has every other literal granted (the row is then readable if its own id is granted too). ``None`` when a literal of the class is a node kg cannot vouch for: not held, not
    stamped (``leaf`` NULL), flagged a leaf, a record without a child, or one whose id another collection holds too (:data:`LITERALS`). A consistent projection has no such literal, so it is a stale or half-written one: the walk decides.
    ``by_sk``: ``granted`` holds kg keys (grants read from kg's members, which keep the grants of a deleted node): a deleted literal is then met by no grant, as the read by id
    leaves deleted nodes out."""
    lits = sorted({x for cl in classes.values() for clause in cl for x in clause if x != SELF})
    # @self counts as seen and met, so a clause is one set test: a connector has tens of thousands of clauses, and this runs on the event loop.
    live: set[Any] = {SELF}
    seen: set[Any] = {SELF}
    was = await tx.fetchval(SORTS_OFF) if lits and not sorts_off_held else None      # ``sorts_off_held``: the caller's unit already reads with sorts off
    answers = {sk: a for sk, a in (await literals(tx, org, lits)).items() if a is not None} if lits else {}
    if isinstance(granted, access_sql.Grants):
        ids = [a[0] for a in answers.values()]
        for k in range(0, len(ids), CHUNK):
            await granted.see(tx, org, ids[k:k + CHUNK])
    seen.update(answers)
    if by_sk:
        live.update(sk for sk, (_, gone) in answers.items() if sk in granted and not gone)
    else:
        live.update(sk for sk, (i, _) in answers.items() if i in granted)
    if was is not None:
        await tx.fetchval(SORTS_BACK, was)
    out: dict[int, tuple[bool, bool] | None] = {}
    for c, cl in classes.items():
        plain = own = False
        for clause in cl:
            s = set(clause)
            if not s <= seen:
                out[c] = None
                break
            if s <= live:
                if SELF in s:
                    own = True
                else:
                    plain = True
        else:
            out[c] = (plain, own)
    return out


async def serves(tx: Tx, org: str, app: str) -> bool:
    """Whether kg answers access for the connector's rows: ``drainer.serves`` and not distrusted by this process (:mod:`net`). Every reader that decides access from kg asks this."""
    return not (net.DISTRUSTED and await net.distrusted(tx, org, app)) and await drainer.serves(tx, org, app)


async def decide(tx: Tx, org: str, ids: list[str], access: dict[str, Any]) -> Decision:
    """Classify the asked nodes: admitted by kg, denied by kg, or left to the walk (module docstring). Runs in one snapshot."""
    d = Decision()
    gated = set(access["gated_app_ids"])
    granted = access_sql.grants_of(access)
    ids = list(dict.fromkeys(ids))
    by_id: dict[str, list[Any]] = {}
    for i in range(0, len(ids), CHUNK):
        for r in await tx.fetch(BY_ID, org, ids[i:i + CHUNK]):
            by_id.setdefault(r["id"], []).append(r)
    served: dict[str, bool] = {}

    def to_walk(i: str, reason: str) -> None:
        FALLBACKS.inc(reason)
        d.walk.append(i)

    verdict: dict[str, bool] = {}                                      # id -> admitted, for the nodes kg decides
    need: dict[str, int] = {}                                          # id -> class id still to evaluate
    for i in ids:
        rs = by_id.get(i)
        if rs is None:
            to_walk(i, "unknown")                                      # kg has no row (not projected yet, or never existed): the walk knows
            continue
        if len(rs) > 1:
            to_walk(i, "ambiguous")                                    # one id in two collections: the walk's answer is by id
            continue
        r = rs[0]
        app = r["app_id"]
        if app is None:
            to_walk(i, "no_app")
            continue
        if app not in served:
            served[app] = await serves(tx, org, app)
        if not served[app]:
            to_walk(i, "not_current")
        elif r["deleted"]:
            verdict[i] = False
        elif r["kind"] == 1:
            verdict[i] = app in gated                                  # an app carries no stamps: the gate alone decides it
        elif r["placeholder"] or r["hidden"] or r["r13"] is not False or r["no_path"]:     # r13 NULL is not stamped: never read as false
            to_walk(i, "placeholder" if r["placeholder"] else ("hidden" if r["hidden"] else ("r13" if r["r13"] is not False else "no_path")))
        elif app not in gated:
            verdict[i] = False
        elif r["class_id"] is None:
            to_walk(i, "legacy")
        else:
            need[i] = r["class_id"]
    if need:
        classes = {c["id"]: (json.loads(c["clauses"]) if isinstance(c["clauses"], str) else list(c["clauses"])) for c in await tx.fetch(CLASSES, org, sorted(set(need.values())))}
        by_class = await class_verdicts(tx, org, classes, granted)
        await granted.see(tx, org, list(need))
        for i, c in need.items():
            if by_class.get(c) is None:                                # no class row, or a literal kg cannot vouch for: never decide from it
                to_walk(i, "legacy" if c not in classes else "stale_literal")
                continue
            plain, own = by_class[c]  # type: ignore[misc]
            verdict[i] = plain or (own and i in granted)
    for i, ok in verdict.items():
        d.apps[i] = by_id[i][0]["app_id"]
        if ok:
            d.admit.add(i)
        else:
            d.denied += 1
            d.deny.add(i)
    return d


async def _read(tx: Tx, org: str, ids: list[str], access: dict[str, Any]) -> tuple[Decision, list[dict[str, Any]]]:
    await tx.fetchval(PROFILE)
    d = await decide(tx, org, ids, access)
    return d, (await access_sql.admitted_rows(tx, org, sorted(d.admit)) if d.admit else [])


class _Kept(Exception):
    def __init__(self, value: object) -> None:
        self.value = value


async def in_savepoint(tx: Tx, fn: Callable[[Tx], Awaitable[Any]]) -> Any:  # noqa: ANN401
    """``fn`` inside a longer read-only transaction, in a savepoint that is always rolled back: the settings it makes (:data:`PROFILE`) end with it, and a statement
    of it that fails (its own timeout) leaves the transaction usable."""
    try:
        async with tx.savepoint("kg_read"):
            raise _Kept(await fn(tx))
    except _Kept as k:
        return k.value


async def accessible_rows(run: Callable[[Callable[[Tx], Awaitable[Any]]], Awaitable[Any]], org: str, ids: list[str], vrids: list[str], access: dict[str, Any],
                          walk: Callable[[list[str], list[str], dict[str, Any]], Awaitable[list[dict[str, Any]]]], db: KernelDB | None = None,
                          sample_run: Callable[[Callable[[Tx], Awaitable[Any]]], Awaitable[Any]] | None = None) -> list[dict[str, Any]]:
    """``access.accessible_rows`` with kg answering for the nodes it may. ``run`` opens a read unit (one snapshot, the kg planner profile); ``walk(ids, vrids, access)`` is the walk.
    With ``db``, a share of the answers kg gave is repeated by the walk off this call's path (:mod:`net`), and a difference takes the connector back to the walk; the samples
    read by ``sample_run`` (default ``run``), which must outlive the call."""
    if access.get("probe"):                                            # grants tested from the node: the walk reads them (access.probe_grants)
        return await walk(ids, vrids, access)
    try:
        d, shaped = await run(lambda tx: _read(tx, org, ids, access))
    except Exception:
        logger.warning("kg access check failed; the walk answers", exc_info=True)
        FALLBACKS.inc("error")
        return await walk(ids, vrids, access)
    rows = {r["id"]: r for r in shaped}
    if d.walk or vrids:
        for r in await walk(d.walk, vrids, access):
            rows.setdefault(r["id"], r)
    ANSWERS.inc("kg", value=len(d.admit) + d.denied)
    ANSWERS.inc("walk", value=len(d.walk))
    if db is not None and (d.admit or d.denied):
        net.maybe_sample(sample_run or run, db, org, d.admit | d.deny, access)
    return list(rows.values())
