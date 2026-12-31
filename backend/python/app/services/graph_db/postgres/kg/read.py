"""The access check from kg: which of the asked nodes the viewer may open, decided from the stamped classes instead of the walk. On unless ``PG_KG_READ=0``.

The switch is per node and fails closed to today's walk (``access.accessible_rows``). A node is answered from kg only when its connector is served (``drainer.serves``: enforced,
verified by this code, nothing waiting that can alter it, no restamp job hiding it whole) and the row is stamped and not hidden; every other node, and the whole call when the switch is off,
inside an explicit transaction, for the system role or failing, takes the walk. The two answers are merged. What the walk keeps for itself:

- a row with no class (refused by the compiler), a placeholder, a record of no connector (``r13`` true or not yet stamped: NULL), a row with no ``path`` (not stamped, a cycle or a chain
  too deep), a hidden row (``fence_job``), an id kg does not hold and an id held in two collections;
- a virtual record id the vetted read cannot resolve (``access.vrid_rows``), or one of whose records kg leaves to the walk (kg has no index for virtual record ids: their
  records are read from the graph, in the check's snapshot, and decided here as any asked node);
- a node whose class names a literal that kg itself cannot vouch for (see :func:`class_verdicts`).

The viewer is the walk's own description (``get_knowledge_hub_access_v3``: the principals, the gated connectors and the grants per connector, or a gate whose grants are read per node:
``access.grants_of``). What differs between the two answers is how
a node is decided: the walk follows the hierarchy of each node, kg evaluates the node's class (``kg.scope_classes``) against those grants.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app import platform_events
from app.services.graph_db.postgres import access as access_sql
from app.services.graph_db.postgres.base import _pgbool
from app.services.graph_db.postgres.kg import drainer, flush, net
from app.services.graph_db.postgres.kg.listing import held_elsewhere
from app.utils.env_utils import env_int
from app.utils.threaded import to_thread_in

if TYPE_CHECKING:
    from collections.abc import (
        Awaitable,
        Callable,
        Collection,
        Hashable,
        Iterable,
        Iterator,
    )

    from app.core.db import KernelDB, Tx

logger = logging.getLogger(__name__)
ENV = "PG_KG_READ"
SELF = "@self"
CHUNK = 10_000
# What LITERALS answers for a literal (its id and whether it is deleted, or None when kg cannot vouch for it) depends on the org's kg rows only, not on the viewer: it is kept per org
# for the epoch it was read at (:class:`_Literals`), up to this many literals in all: about 200 bytes each, so at most about 65 MB a process (a 10M org's connectors name
# about 210,000). An answer past the cap is read, not kept.
LITERAL_CACHE_MAX = 300_000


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
# The org's kg write epoch covers all that :data:`LITERALS` reads (kg.records and kg.links). Each chunk of the literals carries the epoch of its own snapshot.
EPOCH_SQL = drainer.EPOCH_SQL
EPOCH = f"/* pipeshub:kg.read_epoch */ SELECT {EPOCH_SQL}"
LITERALS = LITERALS.replace(" FROM unnest($2::bigint[]) AS q(sk)", f", {EPOCH_SQL} AS epoch FROM unnest($2::bigint[]) AS q(sk)", 1)
# The connector's classes, one line each (its id, a space, its clauses as JSON), beside how many there are and the epoch of the same snapshot (what :func:`connector_classes`
# derives from them is kept only under that epoch). A line is parsed at a time: one JSON document of every class (2 MB at 50,000) left tens of thousands of lists alive while
# the index was built, and the collector then walked the whole process (0.7 s with the loop stopped).
# Counted first, then read, each up to ``$3`` by the connector's range of scope_classes_app (kg_0032) in its order, so the plan is that index whatever the statistics say
# (read unordered, statistics after a large churn of other connectors' classes made the read a bitmap scan of the organisation's classes): a connector with more classes than
# a page evaluates is refused without reading or aggregating them, and the classes of a small connector (a collection has one) are read without passing the organisation's.
CLASSES_AT = f"""/* pipeshub:kg.listing_classes */ SELECT k.n, {EPOCH_SQL} AS epoch, CASE WHEN k.n < $3 THEN (SELECT coalesce(string_agg(c.id::text || ' ' || c.clauses::text, E'\\n'), '')
    FROM (SELECT c.id, c.clauses FROM kg.scope_classes c WHERE c.org_id = $1 AND c.app_sk = $2 ORDER BY c.app_sk, c.id LIMIT $3) c) ELSE '' END AS doc
    FROM (SELECT count(*) AS n FROM (SELECT 1 FROM kg.scope_classes WHERE org_id = $1 AND app_sk = $2 ORDER BY id LIMIT $3) x) k"""
# A literal of a line of CLASSES_AT: a number after "[" or ", " (the class id starts the line).
_LITERAL = re.compile(r"[\[ ](\d+)")
# With no statistics a bitmap scan of the whole org can look cheaper than the index searches an array of ids needs (custom plans, plan_cache_mode, are the other half of the
# profile: set here, as the walk that shares the check's snapshot plans better without them).
# With sorts off nothing but the key's index can answer a seek above; the read's other statements ask for no order (a join, GROUP BY or DISTINCT is hashed instead).
# The short lock and statement limits hand a blocked or slow read to the walk at once, instead of holding a pooled connection for the service's own limits.
# The knowledge-hub listing asks class_verdicts in a transaction of its own, without PROFILE (its pages are ordered): sorts are off for the literals' seeks only.
SORTS_OFF = """/* pipeshub:kg.read_sorts_off */ WITH s AS MATERIALIZED (SELECT current_setting('enable_sort') AS was) SELECT was, set_config('enable_sort', 'off', true) FROM s"""
SORTS_BACK = "/* pipeshub:kg.read_sorts_back */ SELECT set_config('enable_sort', $1, true)"
# JIT is off as well: the planner's estimate of a seek per asked id passes jit_above_cost at about 9,500 ids (a CHUNK), and compiling the statement then costs more than reading it.
PROFILE = """/* pipeshub:kg.read_profile */ SELECT set_config('enable_bitmapscan', 'off', true), set_config('enable_sort', 'off', true), set_config('lock_timeout', '200ms', true),
    set_config('statement_timeout', '2s', true), set_config('jit', 'off', true), set_config('plan_cache_mode', 'force_custom_plan', true),
    set_config('enable_incremental_sort', 'off', true), set_config('enable_seqscan', 'off', true)"""      # with the first two, every setting of reader.SEEK_ON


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
        platform_events.emit("knowledge_graph.literal_cache.counted", count=self.size())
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


async def _epoch(tx: Tx, org: str) -> int:
    """The org's kg write epoch as this unit sees it: a snapshot unit that asked who serves (``drainer.STATE``) has read it already."""
    epoch = getattr(tx, "kg_epoch", None)
    return epoch if epoch is not None else await tx.fetchval(EPOCH, org)


async def _classes(tx: Tx, org: str, ids: list[int]) -> dict[int, list[list[Any]]]:
    """The clauses of these classes (:data:`CLASSES`; a class that is not there is left out). In a snapshot unit whose epoch is known they are kept for the epoch beside the
    literals' answers, under ``("class", id)``: a snapshot of an epoch holds every class a row of that epoch names, and a class never changes (:class:`ClassIndex`)."""
    epoch = getattr(tx, "kg_epoch", None)
    kept = LITERALS_KEPT.at(org, epoch) if epoch is not None else {}
    out = {i: kept[("class", i)] for i in ids if ("class", i) in kept}
    if need := [i for i in ids if i not in out]:
        read = {c["id"]: (json.loads(c["clauses"]) if isinstance(c["clauses"], str) else list(c["clauses"])) for c in await tx.fetch(CLASSES, org, need)}
        if epoch is not None:
            LITERALS_KEPT.keep(org, epoch, {("class", i): cl for i, cl in read.items()})
        out.update(read)
    return out


async def literals(tx: Tx, org: str, lits: list[Any], *, epoch: int | None = None, epochs: set[int] | None = None) -> dict[int, tuple[str, bool] | None]:
    """:data:`LITERALS`' answer for each of ``lits`` (sks): the kept ones for the epoch this unit reads (after waiting for a read of them at that epoch in progress), the rest read
    (and kept when their read saw that epoch). ``epoch``: the epoch the caller's unit read just before (not read again). ``epochs`` receives the epoch of every statement
    whose answers were read here: when it holds ``epoch`` alone every answer is of that epoch."""
    if epoch is None:
        epoch = await _epoch(tx, org)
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
    platform_events.emit("knowledge_graph.literal_cache.looked_up", result="hit", count=hit)
    platform_events.emit("knowledge_graph.literal_cache.looked_up", result="shared", count=len(out) - hit)
    platform_events.emit("knowledge_graph.literal_cache.looked_up", result="miss", count=len(need))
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
            if epochs is not None:
                epochs.add(r["epoch"])
            # read at the epoch it is kept under: a unit that reads each statement at a new commit may have seen a later one
            if r["epoch"] == epoch:
                mine[2].update(got)
                if not LITERALS_KEPT.keep(org, epoch, got):
                    platform_events.emit("knowledge_graph.literal_cache.looked_up", result="full", count=len(got))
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
                         sorts_off_held: bool = False, see: Iterable[str] = ()) -> dict[int, tuple[bool, bool] | None]:
    """Per class, ``(plain, own)`` for a viewer whose grants are ``granted`` (node ids): ``plain`` when some clause with no ``@self`` has every literal granted, ``own`` when a clause with
    ``@self`` has every other literal granted (the row is then readable if its own id is granted too). ``None`` when a literal of the class is a node kg cannot vouch for: not held, not
    stamped (``leaf`` NULL), flagged a leaf, a record without a child, or one whose id another collection holds too (:data:`LITERALS`). A consistent projection has no such literal, so it is a stale or half-written one: the walk decides.
    ``by_sk``: ``granted`` holds kg keys (grants read from kg's members, which keep the grants of a deleted node): a deleted literal is then met by no grant, as the read by id
    leaves deleted nodes out. ``see``: more node ids whose grants ``granted`` (a :class:`access.Grants`) reads in the same statements as the literals'."""
    lits = sorted({x for cl in classes.values() for clause in cl for x in clause if x != SELF})
    # @self counts as seen and met, so a clause is one set test: a connector has tens of thousands of clauses, and this runs on the event loop.
    live: set[Any] = {SELF}
    seen: set[Any] = {SELF}
    was = await tx.fetchval(SORTS_OFF) if lits and not sorts_off_held else None      # ``sorts_off_held``: the caller's unit already reads with sorts off
    answers = {sk: a for sk, a in (await literals(tx, org, lits)).items() if a is not None} if lits else {}
    if isinstance(granted, access_sql.Grants):
        ids = [*(a[0] for a in answers.values()), *see]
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


# The clauses of the connectors' classes this process keeps (:data:`CLASSES_KEPT`), every connector together: about 300 bytes each with the literal answers beside them, so the
# default is about 90 MB a process (a connector of 10M records has about 106,000). A connector with more than the cap is judged per request, as before.
CLASS_CACHE_MAX = env_int("PG_KG_CLASS_CACHE_MAX", 300_000, lo=0)
# A class document longer than this (characters of JSON) is parsed, and its index built, off the event loop: 2 MB (50,000 classes) took 0.5-1 s of the loop.
PARSE_INLINE_MAX = 100_000


@dataclass(frozen=True)
class ClassIndex:
    """A connector's classes judged against the literal answers of one kg epoch: everything of :func:`class_verdicts` that does not depend on the viewer. ``anchors`` holds each
    clause of a vouched class under one of its literals (other than ``@self``) with the rest of them, so a viewer's clauses are found from the literals the viewer's grants meet.

    Its inputs are the connector's kg.scope_classes rows and :data:`LITERALS` answers, nothing of a viewer. The epoch counts writes to kg.records and kg.links only, and
    covers the classes too: a class is content-addressed (``kg.w_classes_set`` refuses other content under a taken id, and ids come from a sequence), and a row is stamped
    with a class only by a write to kg.records, after or with the class itself. So a snapshot of an epoch holds every class a row of that epoch names."""
    n: int                                                     # classes of the connector
    ids: frozenset[int]                                        # their ids: a row stamped with any other class is not judged by this index
    unvouched: frozenset[int]                                  # classes naming a literal kg cannot vouch for
    always: tuple[tuple[int, bool], ...]                       # (class, has @self) of the clauses with no literal but @self
    anchors: dict[Any, tuple[tuple[int, tuple, bool], ...]]
    by_id: dict[str, tuple[Any, ...]]                          # node id -> its literal sks (deleted ones too, as the read by id matches them)
    live: frozenset[Any]                                       # literal sks that are not deleted
    clauses: int                                               # what the cache counts against CLASS_CACHE_MAX


@dataclass(frozen=True)
class OverBound:
    """A connector with at least ``n`` classes (:data:`CLASSES_AT` counts up to its bound and one more), kept for the epoch it was counted at, so that a request of that
    epoch asks no count again. A class deleted at the same epoch (``kg.w_classes_delete``) can leave it over a bound its connector now meets: that connector's pages are
    then decided window by window, as they were before the delete, until the next write moves the epoch."""
    n: int
    clauses: int = 0                                           # nothing for the cap to count but its place


def index_classes(classes: Iterable[tuple[int, list[list[Any]]]], answers: dict[Any, tuple[str, bool]]) -> ClassIndex:
    """The viewer-independent part of :func:`class_verdicts` over ``classes`` (class id, clauses) and the vouched ``answers`` (sk -> (id, deleted)) of one epoch. What it keeps
    is tuples of numbers and flags, which the collector stops tracking at its next pass, so a large index does not make every later full collection longer."""
    seen = set(answers) | {SELF}
    unvouched: set[int] = set()
    always: list[tuple[int, bool]] = []
    anchors: dict[Any, list[tuple[int, tuple, bool]]] = {}
    ids: set[int] = set()
    clauses = 0
    for c, cl in classes:
        ids.add(c)
        clauses += len(cl)
        sets = [set(clause) for clause in cl]
        if any(not s <= seen for s in sets):
            unvouched.add(c)
            continue
        for s in sets:
            has_self = SELF in s
            s.discard(SELF)
            if s:
                anchors.setdefault(max(s), []).append((c, tuple(s), has_self))
            else:
                always.append((c, has_self))
    by_id: dict[str, list[Any]] = {}
    for sk, (i, _) in answers.items():
        by_id.setdefault(i, []).append(sk)
    return ClassIndex(n=len(ids), ids=frozenset(ids), unvouched=frozenset(unvouched), always=tuple(always), anchors={k: tuple(v) for k, v in anchors.items()},
                      by_id={k: tuple(v) for k, v in by_id.items()}, live=frozenset(sk for sk, (_, gone) in answers.items() if not gone), clauses=clauses)


def merge_index(a: ClassIndex, b: ClassIndex) -> ClassIndex:
    """One index of the classes of ``a`` and of ``b`` (other classes, indexed against literal answers of the same epoch)."""
    anchors = dict(a.anchors)
    for lit, filed in b.anchors.items():
        anchors[lit] = anchors.get(lit, ()) + filed
    by_id = dict(a.by_id)
    for i, sks in b.by_id.items():
        by_id[i] = tuple(dict.fromkeys(by_id.get(i, ()) + sks))
    return ClassIndex(n=a.n + b.n, ids=a.ids | b.ids, unvouched=a.unvouched | b.unvouched, always=a.always + b.always, anchors=anchors, by_id=by_id, live=a.live | b.live,
                      clauses=a.clauses + b.clauses)


def judge(ix: ClassIndex, granted: Collection[Any], *, by_sk: bool = False) -> tuple[set[int], set[int]]:
    """:func:`class_verdicts` from an index, for the viewer's grants ``granted`` (as there: node ids, or kg keys with ``by_sk``): the classes met with no grant of the row's own
    (``plain``) and those met only with it (``own``). A clause is met only when every literal of it is, so only the clauses anchored at a met literal are tested."""
    if by_sk:
        live = {sk for sk in granted if sk in ix.live} if len(granted) < len(ix.live) else {sk for sk in ix.live if sk in granted}
    else:
        live = {sk for i in granted for sk in ix.by_id.get(i, ())}
    plain: set[int] = set()
    own: set[int] = set()
    for c, has_self in ix.always:
        (own if has_self else plain).add(c)
    for lit in live:
        for c, rest, has_self in ix.anchors.get(lit, ()):
            if live.issuperset(rest):
                (own if has_self else plain).add(c)
    return plain, own - plain


class EpochKept:
    """Values derived from an org's kg rows that a kg epoch covers (kg.records and kg.links, plus rows only written together with them), each kept for one epoch under its
    key, least recently used first. A value is kept only when every statement it was read from saw the epoch it is kept under; an older epoch's never replaces a newer one.
    Bounded by ``cap()`` in units of ``size`` (read at each keep, so a test or a setting can change it). Nothing that depends on a viewer, a grant, a membership or a
    connector's state may be kept here: no write mark counts those (kg_0034). Instances: :data:`CLASSES_KEPT` and :data:`ROOT_FACTS_KEPT`."""

    def __init__(self, cap: Callable[[], int], size: Callable[[Any], int], counted: Callable[[int], None]) -> None:
        self.by_key: OrderedDict[Hashable, tuple[int, Any]] = OrderedDict()
        self.used = 0
        self._cap, self._size, self._counted = cap, size, counted   # announces ``used`` after each change
        self._lock = threading.Lock()                          # a process may run more than one event loop, each in its own thread

    def at(self, key: Hashable, epoch: int) -> Any:  # noqa: ANN401
        """The value kept under ``key`` for ``epoch``, or None."""
        with self._lock:
            return self._at(key, epoch)

    def _at(self, key: Hashable, epoch: int) -> Any:  # noqa: ANN401
        got = self.by_key.get(key)
        if got is None:
            return None
        if got[0] != epoch:
            if got[0] < epoch:                                 # written since: it can serve no unit from now on
                self._drop(key)
            return None
        self.by_key.move_to_end(key)
        return got[1]

    def keep(self, key: Hashable, epoch: int, value: Any, *, evict: bool = True) -> bool:  # noqa: ANN401
        """Keep ``value`` (read at ``epoch``), evicting the least recently used. False when it is larger than the cap, or the cap is 0 (not kept). ``size`` must be positive,
        or entries the cap cannot evict would pile up. ``evict=False``: kept only in the room left, never in place of another key's value."""
        with self._lock:
            return self._keep(key, epoch, value, evict=evict)

    def _keep(self, key: Hashable, epoch: int, value: Any, *, evict: bool = True) -> bool:  # noqa: ANN401
        got = self.by_key.get(key)
        if got is not None and got[0] > epoch:
            return True
        size, cap = self._size(value), self._cap()
        if cap <= 0 or size > cap:
            return False
        if not evict and self.used - (self._size(got[1]) if got is not None else 0) + size > cap:
            return False
        if got is not None:
            self._drop(key)
        while self.by_key and self.used + size > cap:
            self._drop(next(iter(self.by_key)))
        self.by_key[key] = (epoch, value)
        self.used += size
        self._counted(self.used)
        return True

    def _drop(self, key: Hashable) -> None:
        self.used -= self._size(self.by_key.pop(key)[1])
        self._counted(self.used)


def _classes_counted(clauses: int) -> None:
    platform_events.emit("knowledge_graph.class_cache.counted", count=clauses)


def _classes_kept() -> EpochKept:
    return EpochKept(lambda: CLASS_CACHE_MAX, lambda ix: max(ix.clauses, 1), _classes_counted)      # a source with no class still takes a place: the cap bounds how many


CLASSES_KEPT = _classes_kept()
# What a root browse reads of kg's rows to judge the viewer's chain-tops (``grant_marks.RootFacts``: the rows behind the grants and their judges, the App's hidden rows), per
# connector and epoch, up to this many entries in all: about 150 bytes each, so about 45 MB a process. Facts past the cap are read, not kept.
ROOT_FACTS_MAX = env_int("PG_KG_ROOT_FACTS_MAX", 300_000, lo=0)


def _root_facts_counted(entries: int) -> None:
    platform_events.emit("knowledge_graph.root_facts.counted", count=entries)


def _root_facts_kept() -> EpochKept:
    return EpochKept(lambda: ROOT_FACTS_MAX, lambda f: max(f.size, 1), _root_facts_counted)


ROOT_FACTS_KEPT = _root_facts_kept()
# The newest epoch a root browse of each org has read in this process: facts are kept only from a second read at the same epoch, so a sync, whose every commit moves the
# epoch, never pays for keeping facts no later browse can use.
ROOT_SEEN: dict[str, int] = {}


def _lines(doc: str) -> Iterator[tuple[int, list[list[Any]]]]:
    for line in doc.splitlines():
        c, _, cl = line.partition(" ")
        yield int(c), json.loads(cl)


def _literals_of(doc: str) -> list[int]:
    return sorted({int(x) for x in _LITERAL.findall(doc)})


def _index(doc: str, answers: dict[Any, tuple[str, bool]]) -> ClassIndex:
    return index_classes(_lines(doc), answers)


# The connector indexes this process is building now, per event loop, org, connector, bound and epoch: (set once the build has ended, its answer when every statement of it
# saw that epoch). Concurrent pages of an epoch that found nothing kept each built the same index: four at once in a process read the classes four times and parsed them four
# times (a connector of 49,000 classes: 0.5 s of CPU each, 1.2-1.8 s each together). A unit of the same epoch waits for that build and takes its answer instead.
_BUILDING: dict[tuple[int, str, int, int, int], tuple[asyncio.Event, list[ClassIndex | None]]] = {}


async def connector_classes(tx: Tx, org: str, app_sk: int, bound: int, *, sorts_off_held: bool = False, evict: bool = True) -> ClassIndex | None:
    """The index of the connector's classes at the epoch this unit reads: kept from an earlier unit of that epoch, built by one this unit waited for, or read
    (:data:`CLASSES_AT` and the literals they name) and built. None when the connector has more than ``bound`` classes (that count is kept for the epoch too: :class:`OverBound`).
    ``sorts_off_held``: the caller's unit already reads with sorts off. ``evict=False`` (a warm-up): the index is kept only in the room the cache has left."""
    epoch = await _epoch(tx, org)
    # a count kept for a lower bound than this caller's says nothing of this one: read again
    if (ix := CLASSES_KEPT.at((org, app_sk), epoch)) is not None and (ix.n > bound or not isinstance(ix, OverBound)):
        platform_events.emit("knowledge_graph.class_cache.looked_up", result="hit")
        return None if ix.n > bound else ix
    key = (id(asyncio.get_running_loop()), org, app_sk, bound, epoch)
    if (flight := _BUILDING.get(key)) is not None:
        # this unit's transaction is idle meanwhile: past SHARED_WAIT_S it builds the index itself
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(flight[0].wait(), SHARED_WAIT_S)
        if flight[1]:
            platform_events.emit("knowledge_graph.class_cache.looked_up", result="shared")
            # kept as this unit's own build would keep it: a warm-up keeps an index only in the room left, and a page that waited for it would otherwise leave it unkept
            if (ix := flight[1][0]) is not None and CLASSES_KEPT.at((org, app_sk), epoch) is None and not CLASSES_KEPT.keep((org, app_sk), epoch, ix, evict=evict):
                platform_events.emit("knowledge_graph.class_cache.looked_up", result="full")
            return ix
    mine: tuple[asyncio.Event, list[ClassIndex | None]] = (asyncio.Event(), [])
    _BUILDING.setdefault(key, mine)
    try:
        return await _build(tx, org, app_sk, bound, epoch, mine[1], sorts_off_held=sorts_off_held, evict=evict)
    finally:
        mine[0].set()                                          # built, or not (a failed read, a statement of another epoch): a waiter builds it itself
        if _BUILDING.get(key) is mine:
            del _BUILDING[key]


async def classes_at_hand(tx: Tx, org: str, app_sk: int) -> bool:
    """Whether this process keeps the index of the connector's classes for the epoch this unit reads: :func:`connector_classes` then reads and builds nothing."""
    return isinstance(CLASSES_KEPT.at((org, app_sk), await _epoch(tx, org)), ClassIndex)


async def _build(tx: Tx, org: str, app_sk: int, bound: int, epoch: int, out: list[ClassIndex | None], *, sorts_off_held: bool, evict: bool) -> ClassIndex | None:
    """:func:`connector_classes` read and built in this unit, kept when every statement saw ``epoch``, and then also put in ``out`` for the units waiting for it."""
    platform_events.emit("knowledge_graph.class_cache.looked_up", result="miss")
    # The connector's classes are read in the order of their index with sorts off (as the literals after them are), so the plan is that index whatever the statistics say:
    # with sorts on, statistics that put the organisation at a few classes made it a bitmap read of the organisation's classes, then a sort.
    was = await tx.fetchval(SORTS_OFF) if not sorts_off_held else None
    epochs: set[int] = set()
    try:
        got = await tx.fetchrow(CLASSES_AT, org, app_sk, bound + 1)
        if got["n"] > bound:
            if got["epoch"] == epoch:                          # a count of this epoch's snapshot: a connector over the bound is not counted again until a write
                CLASSES_KEPT.keep((org, app_sk), epoch, OverBound(got["n"]), evict=evict)
                out.append(None)
            return None
        epochs.add(got["epoch"])
        doc = got["doc"]
        lits = await to_thread_in(None, _literals_of, doc) if len(doc) > PARSE_INLINE_MAX else _literals_of(doc)
        answers = {sk: a for sk, a in (await literals(tx, org, lits, epoch=epoch, epochs=epochs)).items() if a is not None} if lits else {}
    except BaseException:
        # a failed read aborted the unit, which ends the setting with it: a statement now would fail too and hide the read's own error (as hierarchy.depths)
        was = None
        raise
    finally:
        if was is not None:
            await tx.fetchval(SORTS_BACK, was)
    ix = await to_thread_in(None, _index, doc, answers) if len(doc) > PARSE_INLINE_MAX else _index(doc, answers)
    if epochs != {epoch}:
        platform_events.emit("knowledge_graph.class_cache.looked_up", result="stale")                               # a statement saw a write the epoch read did not (read committed): used for this unit only
        return ix
    if not CLASSES_KEPT.keep((org, app_sk), epoch, ix, evict=evict):
        platform_events.emit("knowledge_graph.class_cache.looked_up", result="full")
    out.append(ix)                                             # handed over from the build itself, not only from the cache, which keeps nothing more once it is full
    return ix


async def serves(tx: Tx, org: str, app: str) -> bool:
    """Whether kg answers access for the connector's rows: ``drainer.serves`` and not distrusted by this process (:mod:`net`). Every reader that decides access from kg asks this."""
    return app in await serving(tx, org, {app})


async def serving(tx: Tx, org: str, apps: set[str]) -> set[str]:
    """Of ``apps``, the connectors :func:`serves` holds, read once for all of them."""
    trusted = [a for a in sorted(apps) if not (net.DISTRUSTED and await net.distrusted(tx, org, a))]
    return await drainer.serving_apps(tx, org, trusted) if trusted else set()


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
    served = await serving(tx, org, {rs[0]["app_id"] for rs in by_id.values() if len(rs) == 1 and rs[0]["app_id"] is not None})

    def to_walk(i: str, reason: str) -> None:
        platform_events.emit("knowledge_graph.access.fell_back", reason=reason)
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
        classes = await _classes(tx, org, sorted(set(need.values())))
        # under PROFILE (``accessible_rows``' unit), whose sorts are off already; the rows' own grants are read with the literals'
        by_class = await class_verdicts(tx, org, classes, granted, sorts_off_held=True, see=need)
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


async def _read(tx: Tx, org: str, ids: list[str], vrids: list[str], access: dict[str, Any]) -> tuple[Decision, list[dict[str, Any]], list[str]]:
    """The decision on the asked nodes and on the records of the asked virtual record ids, the rows of those admitted, and the virtual record ids left to the walk."""
    asked = set(ids)
    found = await access_sql.vrid_rows(tx, org, vrids, asked) if vrids else []
    unread = found is None
    # a record the source deleted: the walk refuses it and kg does not tell it apart (``listing_flags``), so the walk answers for its virtual record id
    gone = {r["id"] for r in found or [] if _pgbool(r["doc"].get("isDeletedAtSource"))}
    by_vrid = [(r["coll"], r["id"], r["doc"], r["app_id"]) for r in found or [] if r["id"] not in gone]
    groups = {(r["coll"], r["id"]): r["groups"] for r in found or []}
    d = await decide(tx, org, list(dict.fromkeys([*ids, *(t[1] for t in by_vrid)])), access)
    rows = await access_sql.admitted_rows(tx, org, sorted(d.admit & asked)) if d.admit & asked else []
    if any(t[1] in d.admit for t in by_vrid):
        rows += await access_sql.shape(tx, org, by_vrid, d.admit, groups)
    walk = set(d.walk)
    by_vrid += [(r["coll"], r["id"], r["doc"], r["app_id"]) for r in found or [] if r["id"] in gone]
    walk |= gone
    d.walk = [i for i in d.walk if i in asked]
    return d, rows, list(vrids) if unread else list(dict.fromkeys(t[2]["virtualRecordId"] for t in by_vrid if t[1] in walk))


async def in_savepoint(tx: Tx, fn: Callable[[Tx], Awaitable[Any]], *, profiled: bool = False) -> Any:  # noqa: ANN401
    """``fn`` inside a longer read-only transaction, in a savepoint that is always rolled back: the settings it makes (:data:`PROFILE`) end with it, and a statement
    of it that fails (its own timeout) leaves the transaction usable. ``profiled``: ``fn`` runs under :data:`PROFILE`, set in the savepoint's own round trip."""
    held = getattr(tx, "seeks_held", False)
    try:
        async with tx.savepoint("kg_read", prelude=PROFILE if profiled else None, discard=True):
            tx.seeks_held = held or profiled       # what ``fn`` reads under reader.seeks need not switch the settings on and off again
            return await fn(tx)
    finally:
        tx.seeks_held = held


async def accessible_rows(run: Callable[[Callable[[Tx], Awaitable[Any]]], Awaitable[Any]], org: str, ids: list[str], vrids: list[str], access: dict[str, Any],
                          walk: Callable[[list[str], list[str], dict[str, Any]], Awaitable[list[dict[str, Any]]]], db: KernelDB | None = None,
                          sample_run: Callable[[Callable[[Tx], Awaitable[Any]]], Awaitable[Any]] | None = None) -> list[dict[str, Any]]:
    """``access.accessible_rows`` with kg answering for the nodes it may. ``run`` opens a read unit (one snapshot) under the kg planner profile (:data:`PROFILE`, as
    ``in_savepoint(..., profiled=True)`` sets it); ``walk(ids, vrids, access)`` is the walk.
    With ``db``, a share of the answers kg gave is repeated by the walk off this call's path (:mod:`net`), and a difference takes the connector back to the walk; the samples
    read by ``sample_run`` (default ``run``), which must outlive the call."""
    if access.get("probe"):                                            # grants tested from the node: the walk reads them (access.probe_grants)
        return await walk(ids, vrids, access)
    try:
        d, shaped, left = await run(lambda tx: _read(tx, org, ids, vrids, access))
    except Exception:
        logger.warning("kg access check failed; the walk answers", exc_info=True)
        platform_events.emit("knowledge_graph.access.fell_back", reason="error")
        return await walk(ids, vrids, access)
    rows = {r["id"]: r for r in shaped}
    if d.walk or left:
        for r in await walk(d.walk, left, access):
            rows.setdefault(r["id"], r)
    platform_events.emit("knowledge_graph.access.decided", answer="kg", count=len(d.admit) + d.denied)
    platform_events.emit("knowledge_graph.access.decided", answer="walk", count=len(d.walk) + len(left))
    if db is not None and (d.admit or d.denied):
        net.maybe_sample(sample_run or run, db, org, d.admit | d.deny, access)
    return list(rows.values())
