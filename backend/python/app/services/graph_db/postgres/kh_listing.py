"""The knowledge hub's connector listing on PostgreSQL: All Records (the flat listing of one connector) read from the typed graph.

The structure of a page (which rows, their order, the keyset) comes from ``kg.records``; who may see a row is asked of the access check for every row a page keeps, so an answer is never
older than the check (kg classes for a connector kg serves, the live walk otherwise). A listing therefore works while a connector syncs: structure may lag the drain, access never does.
A connector is listed once kg has finished copying it, before the copy is verified or promoted (``head``); one that holds no node yet lists nothing.
shortcut: a connector that holds nodes and whose copy is not finished (an existing connector's first copy, or one kg took back after a difference) is refused as not ready
(``_kh_not_ready``), which the knowledge hub answers as an empty page marked ``preparing``: PostgreSQL keeps no other structure of a connector to list from. Upgrade to a
listing over ``graph.edges`` if such copies are long enough to matter.

A page scans windows of the sort order until it has the rows asked for, the end, or a bound (time or rows looked at). At a bound it hands back the position it reached (``resume``), so that
a page with no rows can still be continued. The total counts the rows the check admits among the first :data:`COUNT_SCAN` candidates: exact when that was all of them, else a lower bound
(``totalCapped``) that never includes a row the viewer may not read.

The arrow of a group or a folder is on exactly when the browse of it (``kh_browse``) lists something: one rule, :meth:`KhListingMixin._kh_lists`, for both.
"""
from __future__ import annotations

import contextlib
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import FOLDER_MIME_TYPES
from app.core.org_context import current_or_system, current_org_id
from app.exceptions.graph_db_exceptions import (
    KnowledgeHubListingNotReady,
    KnowledgeHubListingTooLarge,
)
from app.models.entities import shown_weburl
from app.models.permission import ORG_SHARE_PERMISSION_TYPES
from app.services.graph_db.common.app_opens import app_opens
from app.services.graph_db.common.name_match import file_name_query
from app.services.graph_db.common.utils import (
    kh_author_edges,
    kh_author_ids,
    kh_modifier_edges,
    kh_modifier_ids,
)
from app.services.graph_db.postgres import access as access_sql
from app.services.graph_db.postgres.base import PgBase, _doc
from app.services.graph_db.postgres.kg import counts as kg_counts
from app.services.graph_db.postgres.kg import drainer, grant_marks, net
from app.services.graph_db.postgres.kg import hierarchy as kg_hierarchy
from app.services.graph_db.postgres.kg import listing as kgl
from app.services.graph_db.postgres.kg import read as kg_read
from app.services.graph_db.postgres.kg.model import CODE_COLL, CODE_EPOCH, COLL_CODE
from app.utils import error_class

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection

    from app.core.db import Tx

BUDGET_S = 1.0               # how long one request keeps scanning for rows before it hands back the position it reached
MAX_SCANNED = 50_000         # candidates one request looks at, at most
# shortcut: a flatten below a start, or with a depth bound, carries the rows it may list to its statements: past this many it is refused as a view too wide. Upgrade to a
# statement over the hierarchy if a folder that large must be searched whole.
SCOPE_MAX = 100_000
# The rows a depth bound from the connector carries to its statements: past this many each row's own hops are asked instead (``kgl.within_sql``), so a bound over a large
# connector lists its page rather than reading every row within it first (at 10M records a drive's second level is millions of rows).
WITHIN_MAX = 10_000
# The deepest bound a listing reads by stored depth (``kgl.depth_scopes``: one range per depth, merged in the order): a deeper one reads the connector's order, as before.
DEPTH_SCOPES_MAX = 8
COUNT_CAP = 10_000          # a count of what kg decides is exact up to this many rows; a listing with more reports the cap
PENDING_KEY = re.compile(r"[1-8]:[\s\S]+\Z")      # a change-log key the drain can read (drainer.quarantined refuses the others)
NAME_HITS_MAX = 10_000      # nodes a name search reads by the name index (``_kh_name_hits``); a search that matches more walks the sort order with the search as a mark
NAME_PROOF_MAX = 50_000     # rows (by key, live or not) a name search reads at most to prove it matches more than NAME_HITS_MAX (``_kh_name_hits``)
NAME_SAMPLE = 200           # probes of the connector's rows (spread over its keys) that size the proof: at least three quarters distinct rows, half of them live and matched
UNDECIDED_MAX = 200         # rows kg does not decide that a count may hand to the walk
CLASS_MAX = 50_000          # classes of a connector a count evaluates
# The classes one window of the flat listing asks about (``class_sets`` with ``only``) when the connector has more than CLASS_MAX: a window holds at most WINDOW_MAX rows, so
# at most that many classes. Apart from CLASS_MAX, so that the connector's threshold can be set (in tests, to 0) without turning the window's own read off.
CLASS_WINDOW_MAX = 2_000
# The children of a page's rows whose classes a browse reads to decide their arrows by those classes only: up to about this many, one read of their class ids costs less than
# deciding every class of the connector (each literal of each class a seek); past it the browse decides every class.
CLASS_COVER = 2_000
COUNT_SCAN = 500            # candidates the total asks the access check about when kg does not serve the connector (the check is the expensive part during a sync); more than that is reported as "at least"
WINDOW_MAX = 2_000
# A window the classes admit in its statement (``kgl.page_sql`` with ``admit``) hands back only the rows they open and its boundary, never its other rows, so once it grows
# it reads up to this many rows: a viewer who sees few of a large connector's rows reads it in a quarter of the windows, and each window binds the viewer's class arrays
# (thousands of keys, encoded on the event loop) once. A window that hands back every row it reads stays at WINDOW_MAX.
ADMITTED_WINDOW_MAX = 8_000
# The rows a page whose windows hand back every row they read reads in one statement once its windows reach WINDOW_MAX, handed out a window at a time (``read_window``).
WINDOW_AHEAD = 8_000
ADMIT_CHUNK = 2_000
ARROW_CHILDREN = 200         # the children of a row asked about for its arrow when the access check decides them (a sample: a row whose only readable child is further down shows no arrow)
# shortcut: each placeholder's own walk follows its way down for LEAD_NODES rows, LEAD_DEPTH levels and LEAD_PER children of a node; past those it is taken as leading nowhere (not listed, never a leak).
# Upgrade to a statement over the closure if a connector writes chains of placeholders that wide.
LEAD_NODES = 5_000
LEAD_DEPTH = 50
LEAD_PER = 1_000
ANY_GROUP = ""      # ``only_group`` of the chain-top walk for the records of every group at once (``_kh_tops_under``): each is placed under its own groups, as for one
# The key a connector that holds no node is listed by before kg has copied it: no row of kg has it, so its listing is the empty one its copy would give (a new collection opened
# the moment it is created).
NOTHING = -1

@dataclass
class LeadBudget:
    """One request's placeholder walks (its page, its total and its arrows): the answers it holds, the rows and group checks they read against LEAD_NODES, and when it began."""
    decided: dict[int, bool] = field(default_factory=dict)
    spent: int = 0
    t0: float = field(default_factory=time.monotonic)


LINKS = "/* pipeshub:kg.listing_links */ SELECT child_sk, parent_sk, kind FROM kg.links WHERE org_id = $1 AND child_sk = ANY($2::bigint[])"
APP_DOC = "/* pipeshub:kg.chain_app */ SELECT doc FROM graph.nodes WHERE org_id = $1 AND coll = 'apps' AND id = $2"
# Whether the user $2 is linked to a source account in the connector $3: kg keys no source account (kg.model.PRINCIPALS), so kg.grant_marks holds none of its grants.
LINKED_ACCOUNT = """/* pipeshub:kg.chain_linked_account */ SELECT EXISTS (SELECT 1 FROM graph.edges e WHERE e.org_id = $1 AND e.coll = 'authenticatedAs'
    AND e.from_coll = 'users' AND e.from_id = $2 AND e.to_coll = 'sourceAccounts' AND e.doc->>'connectorId' = $3)"""
KEYS = "/* pipeshub:kg.listing_keys */ SELECT sk, coll, id FROM kg.node_keys WHERE org_id = $1 AND sk = ANY($2::bigint[])"
# The classes of a name search's rows (``_kh_name_hits``), each row by its key: the page decides them by those classes only (``class_sets`` with ``only``), never by every
# class of the connector, whose literals a first page of a kg epoch read whole (43,000 literals, seconds per page at 16 at once for a connector of 49,000 classes).
SCOPE_CLASSES = ("/* pipeshub:kg.listing_scope_classes */ SELECT coalesce(array_agg(DISTINCT r.class_id) FILTER (WHERE r.class_id IS NOT NULL), '{}') AS ids "
                 f"FROM {kgl.keyed_rows('$2')} WHERE r.app_sk = $3")
DOCS = """/* pipeshub:kg.listing_docs */ SELECT n.coll, n.id, n.doc FROM unnest($2::text[], $3::text[]) AS q(coll, id)
    JOIN graph.nodes n ON n.org_id = $1 AND n.coll = q.coll AND n.id = q.id"""
FILES = """/* pipeshub:kg.listing_files */ SELECT e.from_id, f.doc->>'extension' AS ext, f.doc->>'sizeInBytes' AS size FROM graph.edges e
    JOIN graph.nodes f ON f.org_id = e.org_id AND f.coll = 'files' AND f.id = e.to_id WHERE e.org_id = $1 AND e.coll = 'isOfType' AND e.from_coll = 'records' AND e.from_id = ANY($2::text[])"""


# Every grant of a viewer as kg holds it (kg.model.derive mirrors the walk's read, ``permissions._GRANTS_SQL``): the principals of the user's closure, each a range of
# kg.scope_members by its key. Of their grants: none on an App (a connector's own grant is the gate's), no ``@uar`` row (the gate's too), an organisation's only of a sharing type
# ($4), a source account's and its groups' (closure rows of a connector, ``app_sk`` <> 0) only inside that connector, and only on the gated connectors (their keys, $3: tested on
# the member row, never a key read per grant). A deleted node keeps its members: every reader of these keys tests the row's own ``deleted`` (``read.class_verdicts``, the listing's
# live rows).
VIEWER_GRANTS = """/* pipeshub:kg.viewer_grants */ SELECT m.app_sk, array_agg(DISTINCT m.node_sk) AS sks
    FROM (SELECT k.sk FROM kg.node_keys k WHERE k.org_id = $1 AND k.coll = 4 AND k.id = $2) u
    JOIN kg.principal_closure c ON c.org_id = $1 AND c.user_sk = u.sk
    CROSS JOIN LATERAL (SELECT m.node_sk, m.app_sk FROM kg.scope_members m WHERE m.org_id = $1 AND m.principal_sk = c.principal_sk AND m.node_sk <> m.app_sk AND m.gtype <> '@uar'
      AND m.app_sk = ANY($3::bigint[]) AND (c.via <> 'org' OR m.gtype = ANY($4::text[])) AND (c.app_sk = 0 OR m.app_sk = c.app_sk) OFFSET 0) m
    GROUP BY m.app_sk"""
APP_KEYS = "/* pipeshub:kg.app_keys */ SELECT sk, id FROM kg.node_keys WHERE org_id = $1 AND coll = 1 AND id = ANY($2::text[])"
# Every connector kg holds a key for (``kh_warm_classes``).
WARM_APPS = "/* pipeshub:kg.warm_apps */ SELECT sk, id FROM kg.node_keys WHERE org_id = $1 AND coll = 1 ORDER BY id"


@dataclass(frozen=True)
class KhGrants:
    """The viewer's grants as a page reads them: ``own`` the App's, ``held`` every gated connector's (a clause's literals are nodes of any connector a walk passes through).
    Node ids (the read of ``get_knowledge_hub_access_v3``, or the caller's), or kg keys (``by_sk``: :data:`VIEWER_GRANTS`, for a page whose every gated connector kg holds
    current). ``access`` is what the access check is given: the grants by connector, or (``by_sk``) the gate alone, whose grants the check reads per node (``access.grants_of``)."""
    own: frozenset = frozenset()
    held: frozenset = frozenset()
    access: dict[str, Any] = field(default_factory=dict)
    by_sk: bool = False

    def has(self, r: Any) -> bool:  # noqa: ANN401
        """Whether a kg row (with ``sk`` and ``id``) is one of the App's own grants."""
        # shortcut: by id a row's own grant is matched by its id alone, as the walk matches it; upgrade when the grants read by id carry their collection
        return (r["sk"] if self.by_sk else r["id"]) in self.own

    def __bool__(self) -> bool:
        return bool(self.own)


class TopGrants:
    """The viewer's grants of one connector that can be chain-tops (``kg.grant_marks``: no parent the same principal holds covers them), by the record group of their node
    (None: none, several, a group), as the chain-top walk takes them: ids of granted nodes. Without kg's answer (``by_group`` None: a connector kg does not serve, no user, the
    walk) every grant, of no known group: the walk's own input. Every grant that is a chain-top is among them, so the walk over them places exactly what it places over all."""

    def __init__(self, granted: KhGrants, by_group: dict[int | None, list[int]] | None, loose: dict[int, str], keys: Callable[[list[int]], Awaitable[dict[int, str]]],
                 parents: dict[int, int] | None = None) -> None:
        self.granted, self.by_group, self._ids, self._keys = granted, by_group, dict(loose), keys
        self.parents = parents or {}      # node sk -> its one hierarchy parent, where kg's mark has it (``grant_marks`` node_parent)
        self.groups: frozenset[int] = frozenset(g for g in by_group or () if g is not None)      # the record groups of the grants (by_group is never changed)

    async def ids(self, groups: Collection[int] | None = None) -> list[str]:
        """Those of the record groups ``groups`` (sks) and of no known group; every one when ``groups`` is None. Not inside a read unit of the caller (it may read the ids)."""
        if self.by_group is None:
            return sorted(await self._every()) if self.granted.by_sk else sorted(self.granted.own)
        sks = [sk for g, gs in self.by_group.items() if groups is None or g is None or g in groups for sk in gs]
        if need := [sk for sk in sks if sk not in self._ids]:
            self._ids |= await self._keys(need)
        return sorted({i for sk in sks if (i := self._ids.get(sk)) is not None and self.has(sk, i)})

    async def _every(self, tx: Tx | None = None, org: str = "") -> set[str]:
        """The ids of every grant of the App when they are kg keys (the walk's input, when kg has no answer for the chain-tops): read once, in ``tx`` when given."""
        if need := [sk for sk in self.granted.own if sk not in self._ids]:
            self._ids |= {r["sk"]: r["id"] for r in await tx.fetch(KEYS, org, sorted(need))} if tx is not None else await self._keys(sorted(need))
        return {self._ids[sk] for sk in self.granted.own if sk in self._ids}

    def has(self, sk: int, node_id: str) -> bool:
        """Whether the node (its key and id) is one of the App's own grants."""
        return self.granted.has({"sk": sk, "id": node_id})

    async def held(self, tx: Tx, org: str, groups: list[int]) -> set[int]:
        """Of the groups ``groups`` (sks), the ones that hold one of them: never fewer than the groups a chain-top is placed under. In the caller's unit."""
        loose = sorted(await self._every(tx, org) if self.granted.by_sk else self.granted.own) if self.by_group is None else sorted({i for sk in self.by_group.get(None, []) if (i := self._ids.get(sk)) is not None and self.has(sk, i)})
        found = {r["sk"] for r in await tx.fetch(kgl.HELD, org, groups, loose)} if loose and groups else set()
        return found | (set(groups) & self.groups)


def flat_row_fields(d: dict[str, Any], app_id: str, app_doc: dict[str, Any], f: Any) -> dict[str, Any]:  # noqa: ANN401
    """The fields of a listing row that come from the node's document, its connector and its File node (``f``: ``ext`` and ``size`` of the record's file, or None): the one place
    the flat page and the named listing (which has no kg rows) both take them from, so the two cannot drift."""
    return {
        "connector": d.get("connector") or app_doc.get("type"), "connectorId": d.get("connectorId") or app_id,
        # The record's own source name: the link rule checks it against its app (``keeps_source_link``).
        "connectorName": d.get("connectorName"),
        "sizeInBytes": d.get("sizeInBytes") if d.get("sizeInBytes") is not None else (int(f["size"]) if f and f["size"] not in (None, "") else None),
        "extension": f["ext"] if f else d.get("extension"), "sharingStatus": d.get("sharingStatus"), "isInternal": bool(d.get("isInternal")),
    }


def _node_type(coll: str, doc: dict) -> str:
    if coll == "recordGroups":
        return "recordGroup"
    if coll == "apps":
        return "app"
    return "folder" if doc.get("mimeType") in FOLDER_MIME_TYPES or str(doc.get("recordType") or "").upper() == "FOLDER" else "record"


async def class_sets(tx: Tx, org: str, app_sk: int, held: KhGrants, only: list[int] | None = None, *, app_id: str, bound: int | None = None,
                     why: list[str] | None = None, sorts_off_held: bool = False) -> dict[str, Any] | None:
    """What the viewer's grants open of a connector kg serves, per class: met with no grant of the row's own (``plain``), met with the row's own grant (``own``), and the classes kg cannot vouch
    for (``unvouched``). ``held``: every grant of every gated connector. None when the connector has too many classes to evaluate. With ``only``, just those of the connector's classes
    are decided (``known``; one that is not the connector's opens nothing, as when every class is read): a row of any other class is the access check's (``_kh_class_split``), a
    statement handed the sets reads only rows of known classes, and :func:`cover_children` decides more of them. None too when this process distrusts ``app_id`` or a connector whose
    grants ``held`` holds once the classes are read (``net.distrust``): the access check then decides every row. ``bound``: the most classes it evaluates (CLASS_MAX by
    default). ``why`` receives the reason for a None: ``class_max`` or ``distrusted``. ``known`` holds the classes the read returned (rows of this connector): an asked class
    with no row, or another connector's, is no class the sets decide, so its rows are the access check's, as ``read.decide`` sends them to the walk."""
    bound = CLASS_MAX if bound is None else bound
    if only is None:
        # every class of the connector: its index is kept per kg epoch (``kg_read.connector_classes``), and only the clauses the viewer's grants can meet are tested
        ix = await kg_read.connector_classes(tx, org, app_sk, bound, sorts_off_held=sorts_off_held)
        if ix is None:
            if why is not None:
                why.append("class_max")
            return None
        plain, own = kg_read.judge(ix, held.held, by_sk=held.by_sk)
        sets = {"plain": plain, "own": own, "unvouched": set(ix.unvouched), "known": None}
    else:
        got = await tx.fetchrow(kgl.CLASSES_OF, org, app_sk, only)
        if got["n"] > bound:
            if why is not None:
                why.append("class_max")
            return None
        found = {int(c): cl for c, cl in json.loads(got["doc"]).items()}
        verdicts = await kg_read.class_verdicts(tx, org, found, held.held, by_sk=held.by_sk, sorts_off_held=sorts_off_held)
        sets = {"plain": {c for c, v in verdicts.items() if v and v[0]}, "own": {c for c, v in verdicts.items() if v and v[1] and not v[0]},
                "unvouched": {c for c, v in verdicts.items() if v is None}, "known": set(found)}
    # after the last await: a connector distrusted while the classes were read decides nothing by class, the page's own nor one whose grants the verdicts used
    # shortcut: a distrust after this returns still leaves the sets to the statements this page runs with them; re-check before each one if a page must stop mid-read
    if distrusted(org, app_id, held):
        if why is not None:
            why.append("distrusted")
        return None
    return {"app_id": app_id, "app_sk": app_sk, **sets, "held": held}


def distrusted(org: str, app_id: str, held: KhGrants) -> bool:
    """This process distrusts kg for the connector or for a connector whose grants ``held`` holds (``net.DISTRUSTED``, in memory): nothing of it is decided by class."""
    return bool(net.DISTRUSTED) and any((org, a) in net.DISTRUSTED for a in (app_id, *(held.access.get("gated_app_ids") or ())))


async def cover_children(tx: Tx, org: str, sets: dict[str, Any], parents: list[int], hidden: int | None) -> dict[str, Any] | None:
    """Sets read for some classes (``class_sets`` with ``only``) extended, in place, by the classes of the live children of ``parents`` (what their arrows decide by class), or by every
    class of the connector when they have more than CLASS_COVER children. None when those cannot be decided by class (too many classes): the check decides the children then."""
    kids = await tx.fetch(kgl.CHILD_CLASSES, org, parents, CLASS_COVER + 1, hidden)
    new = None if len(kids) > CLASS_COVER else sorted({k["class_id"] for k in kids if k["class_id"] is not None} - sets["known"])
    if new == []:
        return sets
    got = await class_sets(tx, org, sets["app_sk"], sets["held"], new, app_id=sets["app_id"])
    if got is None:
        return None
    for k in ("plain", "own", "unvouched"):
        sets[k] |= got[k]
    sets["known"] = None if new is None else sets["known"] | got["known"]
    return sets


async def head(tx: Tx, org: str, app_id: str, held: KhGrants, *, by_class: bool, why: list[str] | None = None) -> tuple[int | None, dict, int | None, bool, dict[str, set[int]] | None]:
    """A connector's listing state: its node key (None when kg holds no finished copy of it and it holds a node; :data:`NOTHING` when it holds none), its document, its node key again when
    a group of it hides its children (what the statements hand ``kgl.not_hidden``: each row is decided by its own ancestors, so no set of hidden rows is read or counted, and none
    can refuse a listing), else None, whether kg serves it, and what the viewer's grants open of it by class (None unless ``by_class``: the page reads one snapshot, so the stamps it
    admits by are the ones the currency check saw). ``held``: every grant of every gated connector, since a clause's literals are the nodes a walk passes through, of any connector;
    a row's own grant is still the App's."""
    k = await tx.fetchrow(kgl.STATE, org, app_id)
    # A finished copy made by this code is listed from whether or not it is verified yet: every change since the copy is in the log the drain projects, so its structure lags the graph
    # by the drain, as an enforced connector's does while it syncs, and who may see a row stays the live walk's until kg serves the connector. A copy of an older code lacks the
    # listing columns, and a copy whose verify found a difference is set back to epoch 0 (``backfill.backfill``): neither is listed from.
    ready = bool(k["sk"] is not None and k["code_epoch"] == CODE_EPOCH and k["backfill_cursor"] == "done")
    if not ready:
        holds = await tx.fetchval(kgl.HOLDS, org, app_id)
        return (None if holds else NOTHING), (_doc(k["app_doc"]) if k["app_doc"] else {}), None, False, None
    hidden = k["sk"] if await tx.fetchval(kgl.HIDES, org, k["sk"]) else None
    served = kg_read.enabled() and await kg_read.serves(tx, org, app_id)      # PG_KG_READ=0, or a connector this process distrusts (as ``read.decide``): every row is the live check's
    return k["sk"], (_doc(k["app_doc"]) if k["app_doc"] else {}), hidden, served, (await class_sets(tx, org, k["sk"], held, app_id=app_id, why=why) if served and by_class else None)


async def hidden_among(tx: Tx, org: str, hidden: int | None, sks: Collection[int]) -> set[int]:
    """Which of the rows ``sks`` a group that hides its children hides (``hidden``: as :func:`head` gives it), each by its own ancestors (``kgl.HIDDEN_OF``)."""
    if hidden is None or not sks:
        return set()
    return {r["sk"] for r in await tx.fetch(kgl.HIDDEN_OF, org, sorted(set(sks)), hidden)}


def origin_of(app_doc: dict) -> str:
    return "COLLECTION" if app_doc.get("type") == "KB" else "CONNECTOR"


def chain_tops_apply(app_doc: dict) -> bool:
    """Whether a browse of the connector places chain-tops: not in an App that opens everything (``_kh_v3_chain_top_groups``)."""
    return not app_opens(app_doc)


def filtered_out(app_id: str, app_doc: dict, filters: dict[str, Any]) -> bool:
    """Whether the connector and origin filters leave the whole connector out."""
    return bool((filters.get("connector_ids") and app_id not in filters["connector_ids"]) or (filters.get("origins") and origin_of(app_doc) not in filters["origins"]))


def where_of(org: str, app_sk: int, app_doc: dict, filters: dict[str, Any], hidden: int | None, *, browse: bool = False) -> tuple[kgl.Params, str]:
    """The parameters (``$1`` the org, ``$2`` the connector, ``$3`` the window) and the conditions on a row ``r`` of the filters and of what groups that hide their children hide
    (``hidden``: as :func:`head` gives it; each row by its own ancestors) (``browse``: a browse's)."""
    base = kgl.Params([org, app_sk, None])
    where = kgl.filters_sql(filters, base, browse=browse)
    if origin_of(app_doc) == "COLLECTION" and (groups := filters.get("record_group_ids")):
        # As the other stores do: the list narrows a collection's record groups only; records and folders pass.
        where += f" AND (r.kind <> 2 OR r.id = ANY({base.add(list(groups))}::text[]))"
    if hidden is not None:
        where += " AND NOT " + kgl.hidden_row("r", f"{base.add(hidden)}::bigint")
    return base, where


async def indexed_fetch(tx: Tx, sql: str, *values: Any) -> list[Any]:  # noqa: ANN401
    """``sql`` under ``kgl.PAGE_PROFILE``: a page's window, or a node's children read up to a bound. The page's other reads share its transaction (its snapshot), so the
    settings come back once the read answered (a failed read aborts the transaction anyway)."""
    was = await tx.fetchrow(kgl.PAGE_PROFILE)
    got = list(await tx.fetch(sql, *values))
    await tx.fetchval(kgl.PAGE_RESTORE, was["o"], was["q"], was["b"], was["j"])
    return got


class HeldProfile:
    """``kgl.PAGE_PROFILE`` held over a page's consecutive window reads: set before the first, restored once after the last (``drop``), instead of around every window.
    Any other read of the page's unit drops it first (``drop``), so the access check, its walk and a scope's keyed read run with the unit's own settings, as before."""

    def __init__(self, kq: Callable[[Callable[[Tx], Awaitable[Any]], str | None], Awaitable[Any]], transaction: str | None) -> None:
        self._kq, self._transaction = kq, transaction
        self._was: Any = None

    @property
    def held(self) -> bool:
        return self._was is not None

    async def fetch(self, sql: str, values: tuple[Any, ...]) -> list[Any]:
        if self._transaction is None:      # each read is a unit of its own: nothing to hold the settings in
            return await self._kq(lambda tx: indexed_fetch(tx, sql, *values), None)

        async def read(tx: Tx) -> list[Any]:
            if self._was is None:
                self._was = await tx.fetchrow(kgl.PAGE_PROFILE)
            return list(await tx.fetch(sql, *values))
        return await self._kq(read, self._transaction)

    async def drop(self) -> None:
        if self._was is None:
            return
        was, self._was = self._was, None
        await self._kq(lambda tx: tx.fetchval(kgl.PAGE_RESTORE, was["o"], was["q"], was["b"], was["j"]), self._transaction)


class WindowClasses:
    """The windows of a connector kg serves whose classes are too many to read whole (CLASS_MAX), decided by the classes they hold: each window reads only the classes no
    window before it read (``class_sets`` with ``only``; their verdicts kept for the page, which is one snapshot and one viewer's grants), and ``_kh_class_split`` decides each row
    by them, as a connector under CLASS_MAX is decided. Every row the classes do not decide goes to the access check, as ``read.decide`` sends it to the walk: one kg cannot
    vouch for, one whose class has no row of this connector, and one whose id kg holds in two collections (``ambiguous``). A distrust of the connector (``net.DISTRUSTED``),
    seen before any window or met by a class read, and a class read that fails, hand the window and every later one to the access check. A share of the class decisions is
    repeated by the walk off the page's path (``net.maybe_sample``), as for a check kg answers. Rows the classes admit are refused when their document is not one the access
    check would admit (``refuse``: the check's own target read, once a page)."""

    def __init__(self, owner: KhListingMixin, org: str, app_id: str, app_sk: int, gset: KhGrants, profile: HeldProfile,
                 checked: Callable[[list[str]], Awaitable[set[str]]], transaction: str | None) -> None:
        self._owner, self._org, self._app_id, self._gset, self._profile, self._checked, self._transaction = owner, org, app_id, gset, profile, checked, transaction
        self._sets: dict[str, Any] = {"app_id": app_id, "app_sk": app_sk, "plain": set(), "own": set(), "unvouched": set(), "known": set(), "held": gset}
        self._asked: set[int] = set()
        self._off = False
        self._unchecked: set[str] = set()      # admitted by class, document not read yet

    async def admit(self, rows: list[Any]) -> set[str]:
        ids = [r["id"] for r in rows]
        if self._off or distrusted(self._org, self._app_id, self._gset):
            self._off = True
            return await self._checked(ids)
        new = self._new(rows)
        if new:
            why: list[str] = []
            try:
                got = await self._classes(new, why)
            except Exception as e:      # kg's read is optional, as the check's own kg read is: a failed one leaves the window, and the page's later ones, to the check
                error_class.log_failure(self._owner.logger, "graph.provider.step_failed", e, include_error_text=False, level=logging.WARNING,
                                        op="admit", step="window_classes")
                self._off = True
                return await self._checked(ids)
            if got is None:
                self._off = "distrusted" in why or self._off
                return await self._checked(ids)
            self._keep(new, got)
        plain = [r for r in rows if not r["ambiguous"]]
        ok, left = KhListingMixin._kh_class_split(plain, self._sets, self._gset)
        rest = [*(r["id"] for r in left), *(r["id"] for r in rows if r["ambiguous"])]
        decided = {r["id"] for r in plain} - {r["id"] for r in left}
        if decided:
            db = self._owner._db
            net.maybe_sample(lambda fn: db.run(fn, isolation="repeatable_read", jobs=current_or_system().kind == "system"), db, self._org, decided, self._gset.access)
        self._unchecked |= ok
        return ok | (await self._checked(rest) if rest else set())

    async def prime(self, rows: list[Any]) -> None:
        """What :meth:`admit` reads for rows of windows read ahead of them (``read_window``): their new classes in one read instead of one a window. A read admit would not
        keep (more classes than a window asks, a distrust, a failure) keeps nothing here: each window's admit then meets it as before."""
        new = self._new(rows)
        if not new or len(new) > CLASS_WINDOW_MAX or self._off or distrusted(self._org, self._app_id, self._gset):
            return
        try:
            got = await self._classes(new, [])
        except Exception as e:      # each window's admit reads its own classes again, as before
            error_class.log_failure(self._owner.logger, "graph.provider.step_failed", e, include_error_text=False, level=logging.WARNING,
                                    op="prime", step="window_classes_ahead")
            return
        if got is not None:
            self._keep(new, got)

    def _new(self, rows: list[Any]) -> list[int]:
        return sorted({r["class_id"] for r in rows if r["class_id"] is not None} - self._asked)

    async def _classes(self, new: list[int], why: list[str]) -> dict[str, Any] | None:
        org, sk, gset, held = self._org, self._sets["app_sk"], self._gset, self._profile.held
        return await self._owner._kq(lambda tx: kg_read.in_savepoint(tx, lambda t: class_sets(t, org, sk, gset, new, app_id=self._app_id, bound=CLASS_WINDOW_MAX, why=why,
                                                                                         sorts_off_held=held)), self._transaction)

    def _keep(self, new: list[int], got: dict[str, Any]) -> None:
        for k in ("plain", "own", "unvouched", "known"):
            self._sets[k] |= got[k]
        self._asked |= set(new)

    async def refuse(self, rows: list[Any]) -> set[str]:
        """Of ``rows``, those the classes admitted whose document the access check's target read refuses (``access._TARGETS_SQL``: the org on the document, not deleted, no
        placeholder, a record, group or app), as the check's kg answer passes its admits through ``access.admitted_rows``. Each row's document is read once a page."""
        ids = sorted({r["id"] for r in rows} & self._unchecked)
        if not ids:
            return set()
        await self._profile.drop()
        org = self._org
        passed = {r["id"] for r in await self._owner._kq(lambda tx: tx.fetch(access_sql._TARGETS_SQL, org, ids), self._transaction)}
        self._unchecked -= set(ids)
        return set(ids) - passed


def capped_counts(rows: list[Any]) -> tuple[dict[str, int], bool]:
    """The counts by type of a count statement's rows (``count_sql``, ``browse_count_sql``: read up to COUNT_CAP + 1), and whether they reached past the cap. A count past it keeps
    COUNT_CAP: the row past the cap is dropped from its largest type, so the counts add up to what the total reports."""
    counts = {"record": 0, "folder": 0, "recordGroup": 0}
    for r in rows:
        counts["recordGroup" if r["kind"] == 2 else "folder" if r["folder"] else "record"] += r["n"]
    over = sum(counts.values()) - COUNT_CAP
    if over > 0:
        counts[max(counts, key=counts.__getitem__)] -= over
    return counts, over > 0


class KhListingMixin(PgBase):
    async def _kq(self, fn: Any, transaction: str | None) -> Any:  # noqa: ANN401
        """A read unit of the listing: custom plans (a statement that carries arrays of ids is planned for them, not generically after the fifth run), in the page's transaction when it has one."""
        if transaction:
            return await self._q(fn, transaction)
        return await self._db.run(fn, jobs=current_or_system().kind == "system", custom_plan=True)

    async def _kq_page(self, sql: str, values: tuple[Any, ...], transaction: str | None) -> list[Any]:
        """A read of :func:`indexed_fetch` in the page's transaction."""
        return await self._kq(lambda tx: indexed_fetch(tx, sql, *values), transaction)

    async def kh_warm_classes(self) -> int:
        """The class index of each connector of the bound org that kg serves (``kg_read.connector_classes``, kept per kg epoch), built at the epoch kg holds now, so that
        a page finds it kept: else the first page of each process and epoch built it (for a connector of 49,000 classes, 43,000 literals read and 0.5 s of parsing, seconds
        at 16 pages at once). The index holds nothing of a viewer, and is kept only in the room the cache has left. How many connectors it built one for at this epoch (a connector over CLASS_MAX has its count only)."""
        if not kg_read.enabled():
            return 0
        org = current_org_id()

        async def read(tx: Tx) -> tuple[int, list[Any]]:
            return await tx.fetchval(kg_read.EPOCH, org), await tx.fetch(WARM_APPS, org)
        epoch, apps = await self._q(read, None)
        for app in apps:      # an index of an older epoch serves no unit: a look at this one drops it, so it never counts as a full cache below
            kg_read.CLASSES_KEPT.at((org, app["sk"]), epoch)
        n = 0
        for app in apps:
            if kg_read.CLASSES_KEPT.used >= kg_read.CLASS_CACHE_MAX:      # full of indexes of this epoch
                break

            async def build(tx: Tx, sk: int = app["sk"], app_id: str = app["id"]) -> bool:
                # never evicting: an index a page uses, put out for one nobody may ask for, would only be built again on that page's path
                return await kg_read.serves(tx, org, app_id) and await kg_read.connector_classes(tx, org, sk, CLASS_MAX, evict=False) is not None
            n += await self._q(build, None)
        return n

    async def get_knowledge_hub_connector_page_v3(
        self, app_id: str, org_id: str, grantee_ids: list[str], gated_app_ids: list[str], granted_ids: list[str] | None = None, limit: int = 50, *, flatten: bool = True,
        sort_field: str = "name", sort_dir: str = "ASC", after: dict[str, Any] | None = None, direction: str = "next", filters: dict[str, Any] | None = None, include_total: bool = True,
        start_id: str | None = None, start_type: str = "app", grants_by_connector: dict[str, list[str]] | None = None, include_scope: bool = False, via_parent_id: str | None = None,
        transaction: str | None = None, name_parents: bool = True, user_key: str | None = None, grants_out: dict[str, list[str]] | None = None, max_depth: int = 50,
    ) -> dict[str, Any]:
        """One page of the flat listing of a connector (``flatten`` from the app), of what lies below a record group or a record (``flatten`` from it), or the browse of a node
        (``kh_browse``). ``max_depth`` bounds the flatten in hierarchy hops from its start, as on Neo4j and ArangoDB."""
        if direction not in ("next", "prev"):
            raise ValueError(f"Unsupported page direction: {direction!r}.")
        order = (sort_dir or "").strip().upper()
        if order not in ("ASC", "DESC"):
            raise ValueError(f"Unsupported sort order: {sort_dir!r}. Use 'asc' or 'desc'.")
        if sort_field in ("nodeType", "origin"):
            # The API offers both sorts, no index holds either, and one connector's rows share an origin: listed by name.
            sort_field = "name"
        if sort_field not in kgl.SORTS:
            raise ValueError(f"Unsupported sort field: {sort_field!r}. Allowed: {sorted(kgl.SORTS)}")
        start_id = start_id or app_id
        scoped = flatten and not (start_type in ("app", "kb") or start_id == app_id)
        org = current_org_id()
        filters = filters or {}
        start = None
        deferred = scoped and transaction is None      # the start is read once, in the page's snapshot below, not in a unit of its own before it
        if scoped and not deferred:      # a flatten below the connector lists the start's connector, as a browse of the start resolves it (``_kh_browse``)
            found = await self._kq(lambda tx: tx.fetch(kgl.BROWSE_START, org, start_id), transaction) if org_id == org else []
            start = found[0] if len(found) == 1 else None
            app_id = (start["app_id"] if start else None) or ""
        if flatten and not deferred and (org_id != org or app_id not in set(gated_app_ids)):
            return self._kh_v3_empty_page(start_id, include_scope=include_scope, include_total=include_total, admitted=False)
        if flatten and not deferred:      # a browse resolves its App from its start first (``_kh_browse``)
            self._kh_v3_require_other_grants(app_id, gated_app_ids, granted_ids, grants_by_connector, user_key)      # before any read
        if transaction is None:
            # One snapshot for the page (a browse's too): whether kg serves the connector and the rows its classes admit are read at one commit. A change to the connector as a whole hides it
            # from kg without marking its rows (restamp.py), so a page read after such a commit, by a check made before it, would admit by stamps that are hidden.
            # Every read of the page runs on this one connection, the access checks included: a page that held one pooled connection and waited for another would
            # starve the pool under as many concurrent pages as it has connections.
            snap = await self.begin_snapshot()
            try:
                return await self.get_knowledge_hub_connector_page_v3(
                    app_id, org_id, grantee_ids, gated_app_ids, granted_ids, limit, flatten=flatten, sort_field=sort_field, sort_dir=sort_dir, after=after, direction=direction,
                    filters=filters, include_total=include_total, start_id=start_id, start_type=start_type, grants_by_connector=grants_by_connector, include_scope=include_scope,
                    via_parent_id=via_parent_id, transaction=snap, name_parents=name_parents, user_key=user_key, grants_out=grants_out, max_depth=max_depth)
            finally:
                await self.rollback_transaction(snap)
        # Admission by class trusts that the stamps read are the ones the currency check saw: only in the page's snapshot. A caller's own transaction (read committed) reads
        # each statement at a new commit, so its rows are asked of the access check, which reads kg's currency with the stamps it reads.
        snapshot = bool(getattr(self._txns.get(transaction), "snapshot", False))
        if not flatten:
            return await self._kh_browse(
                org=org, org_id=org_id, app_id=app_id, start_id=start_id, grantee_ids=grantee_ids, gated_app_ids=gated_app_ids, granted_ids=granted_ids, grants_by_connector=grants_by_connector,
                user_key=user_key, grants_out=grants_out, limit=limit, sort_field=sort_field, order=order, after=after, direction=direction, filters=filters, include_total=include_total,
                include_scope=include_scope, via_parent_id=via_parent_id, transaction=transaction, name_parents=name_parents, by_class=snapshot)
        # Every gated connector's grants (`_kh_grants`); a row's own grant is this App's.
        gset = await self._kh_grants(app_id, org_id, grantee_ids, gated_app_ids, granted_ids, grants_by_connector, user_key, transaction, by_class=snapshot)
        if grants_out is not None and not gset.by_sk:      # grants read from kg are keys: the merged page's naming reads them per node (``name_knowledge_hub_parents``)
            grants_out[app_id] = sorted(gset.own)
        access, held = gset.access, gset

        why: list[str] = []
        # a name search's page reads the classes once its rows are known (below), not every class of the connector first
        searched = snapshot and not scoped and max_depth >= 50 and kgl.name_pattern(filters.get("search_query")) is not None
        app_sk, app_doc, hidden, served, sets = await self._kq(lambda tx: head(tx, org, app_id, held, by_class=snapshot and not searched, why=why), transaction)
        if app_sk is None:
            return await self._kh_not_ready(org, start_id, at_app=not scoped, access=access, transaction=transaction, include_scope=include_scope, include_total=include_total)
        admit = self._kh_admitter(org, access, transaction, served=served)
        admitted_of = self._kh_admitted_of(sets, gset, admit)
        # A flatten below a start: the classes decide the start, each level of the walk down and the trail, as they do the page's rows, but never more than the check would.
        # A connector this snapshot's gate left out is the check's alone (``read.decide`` refuses it), and so is an id kg holds in two collections (its "ambiguous": the walk
        # answers by id).
        below = sets if app_id in set(access.get("gated_app_ids") or ()) else None
        below_of = self._kh_admitted_of(below, gset, admit)

        async def opened_of(rows: list[Any]) -> set[str]:
            if below is None or not rows:
                return await below_of(rows) if rows else set()
            twice = {r["id"] for r in await self._kq(lambda tx: tx.fetch(kgl.HELD_TWICE, org, [r["sk"] for r in rows]), transaction)}
            return await below_of([r for r in rows if r["id"] not in twice]) | (await admit(sorted(twice)) if twice else set())
        scope: list[int] | None = None
        deep: tuple[list[int], list[int], int] | None = None      # a depth bound too wide to carry as rows: each row's way up is part of the conditions
        crumbs: tuple[list[dict[str, Any]], list[dict[str, Any]]] | None = None
        named = None
        if scoped:
            # a start of this connector that is live, not hidden by a group above it and that the viewer may open (else the flatten's 404, as the browse's)
            if start["app_sk"] != app_sk or start["deleted"] or start["alien"] or await self._kq(lambda tx: hidden_among(tx, org, hidden, [start["sk"]]), transaction) or start_id not in await opened_of([start]):
                return self._kh_v3_empty_page(start_id, include_scope=include_scope, include_total=include_total, admitted=False)
            scope = await self._kh_flat_below(org, start["sk"], app_sk, hidden, opened_of, max_depth, transaction)
            if include_scope:
                trail = await self._kq(lambda tx: self._kh_browse_trail(tx, org, start), transaction)
                opened = await opened_of([r for sk, r in trail[4].items() if sk != start["sk"] and r["kind"] != 1]) | {start_id}
                crumbs = self._kh_browse_scope(app_id, app_doc, start["sk"], trail, opened, set(gated_app_ids))
        elif max_depth < 50:
            within = await self._kh_flat_within(org, app_id, app_sk, max_depth, transaction)
            scope, deep = (within, None) if isinstance(within, list) else (None, within)
        elif snapshot:      # its reads (the graph's names, the change log, the rows) must be of one commit: a caller's transaction reads each at a new one, and walks
            scope = await self._kh_name_hits(org, app_id, app_sk, filters, transaction)
            if searched and served and scope is not None:
                # every row the page can read is one of the scope's, so their classes decide it as every class of the connector would
                async def judge(tx: Tx) -> dict[str, Any] | None:
                    return await class_sets(tx, org, app_sk, held, list(await tx.fetchval(SCOPE_CLASSES, org, scope, app_sk)), app_id=app_id, why=why)
                sets = await self._kq(judge, transaction)
                admitted_of = self._kh_admitted_of(sets, gset, admit)
            elif searched and served and sort_field != "name":
                # a search the index could not narrow is a mark its windows count either way, so each window is decided by the classes it holds
                why.append("windows")
            elif searched and served:      # in name order the search stays a condition, whose total is counted by class: every class of the connector, as before
                sets = await self._kq(lambda tx: class_sets(tx, org, app_sk, held, app_id=app_id, why=why), transaction)
                admitted_of = self._kh_admitted_of(sets, gset, admit)
            # A search the index could not narrow walks the order with the search as a mark, as a depth bound too wide to carry: as a condition, one statement read the
            # connector until it found a window of matches (a rare one, the whole connector), past the scan budget.
            # shortcut: not in name order, whose window past a boundary reads the name index from the connector's start (``kgl.after``), so windows to a rare match
            # read the connector quadratically; upgrade with the stored, indexed name prefix ``kgl.after`` names.
            named = filters.get("search_query") if scope is None and sort_field != "name" else None
        if filtered_out(app_id, app_doc, filters):
            return self._kh_v3_empty_page(start_id, include_scope=include_scope, include_total=include_total, admitted=True)
        authored = await self._kh_people_scope(org, app_sk, filters, hidden, admit, transaction)
        if authored is not None:
            # Read and admitted before the page: every window, scan bound and count below then meets readable rows only, so none of them depends on a
            # record the viewer cannot read. A record must be in the scope of every people facet sent: the facets are intersected in the read, and the bound
            # on a view too wide applies to that intersection.
            scope = authored if scope is None else sorted(set(scope) & set(authored))
            named = None      # a scope is read by its keys: the search is a condition of that read, not a window mark (``bare`` carries no keys)
        base, where = where_of(org, app_sk, app_doc, {**filters, "search_query": None} if named else filters, hidden)
        bare, name_mark = where, None
        if named:      # the classes' undecided rows are still read with the search as a condition (``_kh_flat_viewer``), its parameter shared with the windows' mark
            cond = kgl.filters_sql({"search_query": named}, base)
            where, name_mark = where + cond, cond.removeprefix(" AND ")
        keys = None
        if scope is not None:
            keys = base.add(scope)
            where += f" AND r.sk = ANY({keys}::bigint[])"
        viewer = await self._kh_flat_viewer(sets, where, base, admit, gset, transaction, keys)
        admit_sql, pbase, page_where = None, kgl.Params(list(base.values)), bare if named else where
        # A bound too wide to carry is no condition of the read: each window reads its candidates in the order (at most a window of them, whatever few lie within the
        # bound) and marks the ones that do (``hit``), so no statement reads further than its window and the scan budget below holds between windows.
        within = kgl.within_sql(pbase, app_id, *deep) if deep is not None else name_mark
        scopes = None
        if snapshot and deep is not None and max_depth <= DEPTH_SCOPES_MAX and (sort_field, order) in kgl.DEPTH_SORTS and await self._kq(
                lambda tx: tx.fetchval(kgl.DEPTH_READY, org, app_sk), transaction):
            # The connector's stored depths are current in this snapshot (``kg.depth``): its rows are read by depth, one range per depth within the bound, and the rows of
            # depth 0 (not reached from the connector) as a range of their own, which each row's way up still decides (the mark). No row deeper than the bound is read. Only in the page's own
            # snapshot: a caller's transaction reads each statement at a new commit, so the depths and the rows could be of two hierarchies.
            scopes = kgl.depth_scopes(max_depth)
        if viewer is not None and scope is not None:
            # The rows of a scope are read by their keys whatever the window, so each window read them all again: the classes admit inside the read, and one window is the page.
            page_where += f" AND {kgl.class_admit('r', pbase, viewer, raw=True)}"
            admit_sql = "true"
        elif viewer is not None:      # a connector kg serves: the classes admit in the statement, so a window needs no question to the access check
            admit_sql = kgl.class_admit("w", pbase, viewer)
        need, kept, boundary, scanned, resume = limit + 1, [], after, 0, None
        window, t0 = min(WINDOW_MAX, max(need * 4, 100)), time.monotonic()
        # A first page whose windows reach the end of the listing has read every row its total counts, each with what the classes say of it (``ok``): counted from the windows,
        # the total needs no second read of the connector (a search for a rare word reads the whole connector to find its few rows, and the count read it again).
        found = {"record": 0, "folder": 0, "recordGroup": 0} if include_total and (viewer is not None or within is not None) and after is None else None
        whole = False
        # A bound too wide to carry has no count of its own (it would read the connector for its few rows): a first page reads on past its rows, up to COUNT_SCAN
        # candidates, to count the rest; its total is exact when the windows reach the end, else a lower bound.
        counting = within is not None and found is not None
        profile = HeldProfile(self._kq, transaction)

        async def checked(ids: list[str]) -> set[str]:
            await profile.drop()      # the access check reads with the unit's settings, not the window's
            return await admit(ids)
        by_class = self._kh_window_classes(org, app_id, app_sk, gset, profile, checked, transaction) if viewer is None and served and snapshot and why in (["class_max"], ["windows"]) else None
        value_col, order_col = kgl.SORTS[sort_field]

        def edge(r: Any) -> dict[str, Any]:  # noqa: ANN401
            return {"nullRank": 1 if r[order_col] is None else 0, "sortKey": r[value_col], "id": r["id"]}      # rank by the column the statement orders by: a NULL there sorts last, by id
        refused: set[str] = set()      # rows the classes admitted whose documents the page refused (``WindowClasses.refuse``): never admitted again on a re-read
        counted: dict[str, Any] = {}      # the rows ``found`` counts, by id
        # Rows of the order read in one chain from ``chain_at`` (the edge before the first): those already handed out, from the window the page's last kept row is
        # in (where a refusal rewinds to), and those read ahead of the windows (``read_window``).
        chain: list[Any] = []
        chain_at: dict[str, Any] | None = None
        chain_end = False

        async def read_order(n: int, at: dict[str, Any] | None) -> list[Any]:
            p = kgl.Params(list(pbase.values))
            p.values[2] = n
            branches = kgl.after(sort_field, order, direction, at, p) if at is not None else None
            return await profile.fetch(kgl.page_sql(sort_field, order, direction, page_where, branches, admit_sql, scopes, mark=within, held_twice=by_class is not None), tuple(p.values))

        def past(at: dict[str, Any] | None) -> int | None:
            """Where the rows past ``at`` start in ``chain`` (past every row with its key and id, as ``kgl.after`` reads), or None when ``chain`` does not hold ``at``."""
            if at == chain_at:
                return 0
            i = next((k for k in range(len(chain) - 1, -1, -1) if edge(chain[k]) == at), None)
            if i is None:
                return None
            while i + 1 < len(chain) and edge(chain[i + 1]) == at:
                i += 1
            return i + 1

        async def read_window(n: int, at: dict[str, Any] | None) -> list[Any]:
            """The window of ``n`` rows past ``at``, as its own statement would read it. While a page still looks for rows, windows at WINDOW_MAX that hand back every row
            they read are read WINDOW_AHEAD rows (within the scan budget) at a time and handed out a window at a time, and the classes of those rows are read at once
            (``WindowClasses.prime``): a sparse listing at 10M records read 18 windows, each its statement and its classes' four, for one page. A window the chain holds
            (one read ahead, or one after a refusal's rewind) is not read again, so no row is read twice and the rows read stay within the scan budget."""
            nonlocal chain, chain_at, chain_end
            if admit_sql is not None:      # an admitted window hands back only the rows it admits: it cannot be cut into windows
                return await read_order(n, at)
            pos = past(at)
            if pos is None:
                chain, chain_at, chain_end, pos = [], at, False, 0
            elif len(kept) < need:      # the page's last kept row will be in this window or a later one: nothing before it is rewound to
                chain, chain_at, pos = chain[pos:], at, 0
            if len(chain) - pos < n and not chain_end:
                more = WINDOW_AHEAD if n >= WINDOW_MAX and len(kept) < need else n
                want = pos + max(n, min(more, MAX_SCANNED - scanned)) - len(chain)
                got = await read_order(want, edge(chain[-1]) if chain else chain_at)
                chain_end = len(got) < want
                chain += got
                if by_class is not None and len(chain) - pos > n:
                    await by_class.prime(got if within is None else [r for r in got if r["hit"]])
            return chain[pos:pos + n]
        try:
            while True:
                while len(kept) < need or counting:
                    if scope is None:
                        got = await read_window(window, boundary)
                    else:      # a scope's rows by their keys, then sorted: as a condition, a new organisation's connector looked small enough to read whole in the order's index
                        p = kgl.Params(list(pbase.values))
                        p.values[2] = window
                        branches = kgl.after(sort_field, order, direction, boundary, p) if boundary is not None else None
                        sql = kgl.page_sql(sort_field, order, direction, page_where, branches, admit_sql, kgl.keyed_scope(keys), mark=within, held_twice=by_class is not None)
                        got = await self._kq(lambda tx, s=sql, v=tuple(p.values): tx.fetch(s, *v), transaction)
                    cand = got if within is None else [r for r in got if r["hit"]]
                    if viewer is not None:
                        allowed = None
                    elif not cand:
                        allowed = set()
                    else:
                        allowed = await by_class.admit(cand) if by_class is not None else await checked([r["id"] for r in cand])
                    admitted = [r for r in cand if (r["ok"] if allowed is None else r["id"] in allowed) and r["id"] not in refused]
                    kept += admitted[:need - len(kept)]
                    if found is not None:
                        for r in admitted:
                            if r["id"] not in counted:
                                counted[r["id"]] = r
                                found["recordGroup" if r["kind"] == 2 else "folder" if r["folder"] else "record"] += 1
                    read = kgl.window_size(got, admitted=admit_sql is not None)
                    scanned += read      # every read counts, a page's refills too: the budget and the cap hold across them
                    if read < window:
                        whole = True
                        break
                    if len(kept) >= need and (not counting or scanned >= COUNT_SCAN):
                        break
                    boundary = edge(got[-1])
                    if scanned >= MAX_SCANNED or time.monotonic() - t0 > BUDGET_S:
                        if len(kept) < need:
                            resume = boundary
                        break
                    # never past the scan budget: the windows stop at MAX_SCANNED rows whatever their size
                    window = min(ADMITTED_WINDOW_MAX if admit_sql is not None else WINDOW_MAX, window * 8, MAX_SCANNED - scanned)
                    if len(kept) >= need:      # past a full page only the count reads on: no more than what is left of COUNT_SCAN
                        window = min(window, COUNT_SCAN - scanned)
                dropped = await by_class.refuse(kept[:need]) if by_class is not None else set()
                if not dropped:
                    break
                full, last = len(kept) >= need, kept[-1] if kept else None
                refused |= dropped
                if found is not None:
                    for r in kept:
                        if r["id"] in dropped and r["id"] in counted:
                            del counted[r["id"]]
                            found["recordGroup" if r["kind"] == 2 else "folder" if r["folder"] else "record"] -= 1
                kept = [r for r in kept if r["id"] not in dropped]
                if not full:      # the windows kept every row they admitted (none was cut at the page's end): what they read is decided, and the page ends where they ended
                    break
                # The page was cut at its last row: the rows the last window admitted past it were dropped unread, so the page resumes right after the page's last row
                # (not after that window). Every row up to it is decided (kept, refused, or not admitted), so a page all of whose rows were refused still moves on.
                boundary = edge(last)
                whole, resume = False, None
                if scanned >= MAX_SCANNED or time.monotonic() - t0 > BUDGET_S:      # a refill is a read like any other: past the budget or the cap, hand back the position reached
                    resume = boundary
                    break
                window = min(WINDOW_MAX, max(need * 4, 100))
            if by_class is not None and found is not None and counted:
                # the windows counted rows the classes admitted past the page too: their documents are read as the page's own were, so a total the windows count
                # never includes a row the access check would refuse
                for i in await by_class.refuse(list(counted.values())):
                    r = counted.pop(i)
                    found["recordGroup" if r["kind"] == 2 else "folder" if r["folder"] else "record"] -= 1
        except BaseException:
            with contextlib.suppress(Exception):      # a failed read aborted the unit: its own error is the one to raise
                await profile.drop()
            raise
        await profile.drop()
        total = counts = None
        capped = False
        if whole and found is not None and (within is not None or sum(found.values()) <= COUNT_CAP):
            total, counts = sum(found.values()), {k: v for k, v in found.items() if v}
        elif within is not None and found is not None:
            # a bound too wide to carry is counted from the windows only (a count of the connector would read it whole for a few rows): what they admitted, a lower bound
            # when they stopped before the end
            total, counts, capped = sum(found.values()), {k: v for k, v in found.items() if v}, True
        elif within is not None and include_total:
            # a later page's windows start past its cursor: the total is the listing's from its start, read as a first page counts it (up to COUNT_SCAN candidates)
            total, counts, capped = await self._kh_within_count(pbase, sort_field, order, page_where, admit_sql, within, admit if viewer is None else None, transaction,
                                                                 scopes=scopes)
        elif include_total:
            total, counts, capped = await self._kh_flat_exact(org, app_sk, where, base, viewer, transaction, keys) if viewer is not None else await self._kh_flat_count(org, app_sk, where, base, admit, transaction)
        # the arrow of a group or a folder: on exactly when a browse of it lists something
        containers = [c for c in kept[:need] if c["kind"] == 2 or c["folder"]]
        top = await self._kh_top_grants(org, app_id, user_key, gset, transaction) if chain_tops_apply(app_doc) and containers else None
        rows, read = await self._kh_flat_rows(org, app_id, app_doc, kept[:need], sort_field, transaction,
                                              also=lambda tx: self._kh_arrows_read(tx, org, containers, hidden, sets, gset, access, tops=top))
        tops = self._kh_tops_under(org, app_id, access, top, transaction, apply=True) if top else None
        lists = await self._kh_lists(read, hidden, admitted_of, org, transaction, tops) if read else set()
        lists |= await self._kh_held_lists(kept[:need], read, lists, tops)
        for row, c in zip(rows, kept[:need], strict=True):
            row["hasChildren"] = c["sk"] in lists
        payload = {"rows": rows, "total": total, "nRecord": (counts or {}).get("record", 0), "nFolder": (counts or {}).get("folder", 0), "nGroup": (counts or {}).get("recordGroup", 0)}
        if crumbs is not None:
            payload["crumbNodes"], payload["crumbEdges"] = crumbs
        page = await self._kh_v3_page_result(
            payload, limit=limit, direction=direction, include_total=include_total, include_scope=include_scope, scoped_start=scoped, start_id=start_id, app_id=app_id,
            via_parent_id=via_parent_id, transaction=transaction, org_id=org_id, access=access, listed_under=None, name_parents=name_parents)
        if capped:
            page["totalCapped"] = True
        if resume is not None:       # looked at as many rows as it may and found fewer than a page: the rows are complete up to ``resume``, and the next page starts there
            page["hasMore"] = True
            page["resume"] = resume
        return page

    async def _kh_people_scope(self, org: str, app_sk: int, filters: dict[str, Any], hidden: int | None, admit: Callable[[list[str]], Awaitable[set[str]]],
                               transaction: str | None) -> list[int] | None:
        """The admitted rows meeting every people facet the request sent (Author, Last modified by), or None when it sent none."""
        facets = [(ids, edges) for ids, edges in ((kh_author_ids(filters), kh_author_edges()), (kh_modifier_ids(filters), kh_modifier_edges())) if ids]
        if not facets:
            return None
        return await self._kh_author_scope(org, app_sk, facets[0][0], hidden, admit, transaction, edges=facets[0][1], also=facets[1] if len(facets) > 1 else None)

    async def _kh_author_scope(self, org: str, app_sk: int, author_ids: list[str], hidden: int | None, admit: Callable[[list[str]], Awaitable[set[str]]],
                               transaction: str | None, *, edges: list[str] | None = None, also: tuple[list[str], list[str]] | None = None) -> list[int]:
        """The rows of the connector the Author filter keeps that the viewer may open: the candidates by the authors' edges (``kgl.AUTHOR_ROWS``), then the
        access check. ``also`` is a second people facet (ids, edge types) the rows must meet too, intersected in the read (``kgl.AUTHOR_ROWS_AND``).
        More than SCOPE_MAX of them is a view too wide, decided on the admitted rows only, of the facets together."""
        # An empty edge list is a registry that lost a facet's roles: refuse it, never read another facet's edges in its place.
        edges = kh_author_edges() if edges is None else edges
        if not edges or (also is not None and not also[1]):
            raise ValueError("a people facet needs at least one edge type")
        if also is None:
            rows = await self._kq(lambda tx: tx.fetch(kgl.AUTHOR_ROWS, org, app_sk, author_ids, edges, hidden), transaction)
        else:
            rows = await self._kq(lambda tx: tx.fetch(kgl.AUTHOR_ROWS_AND, org, app_sk, author_ids, edges, hidden, also[0], also[1]), transaction)
        allowed = await admit(sorted({r["id"] for r in rows})) if rows else set()
        authored = sorted({r["sk"] for r in rows if r["id"] in allowed})
        if len(authored) > SCOPE_MAX:
            raise KnowledgeHubListingTooLarge
        return authored

    async def _kh_flat_below(self, org: str, start_sk: int, app_sk: int, hidden: int | None, admitted_of: Callable[[list[Any]], Awaitable[set[str]]], depth: int,
                             transaction: str | None) -> list[int]:
        """What a flatten below a start lists before its filters: the rows of the connector that browsing down from the start reaches in ``depth`` hops, each one a hierarchy child
        the viewer may open (the walk of Neo4j's and ArangoDB's flatten from a start, by the browse's rule: ``_kh_browse``). Not hidden by a group that hides its children."""
        seen, frontier, out = {start_sk}, [start_sk], []
        for level in range(depth):
            if not frontier:
                break
            rows = await self._kq(lambda tx, f=frontier: tx.fetch(kgl.children_of_sql("", total=True), org, f, SCOPE_MAX + 1, hidden, SCOPE_MAX + 1), transaction)      # at most SCOPE_MAX + 1 rows in all, whatever the frontier
            fresh = {r["sk"]: r for r in rows if r["sk"] not in seen and r["app_sk"] == app_sk}
            seen |= set(fresh)
            if len(rows) > SCOPE_MAX or len(seen) > SCOPE_MAX:
                raise KnowledgeHubListingTooLarge
            if level == depth - 1:      # the last level leads nowhere further, and the page and its count admit each row they keep
                out += list(fresh)
                break
            opened = await admitted_of(list(fresh.values())) if fresh else set()
            frontier = [sk for sk, r in fresh.items() if r["id"] in opened]      # whether the viewer may open a row does not depend on the way to it: a row it may not is passed once
            out += frontier
        return out

    async def _kh_flat_within(self, org: str, app_id: str, app_sk: int, depth: int, transaction: str | None) -> list[int] | tuple[list[int], list[int], int]:
        """The rows within ``depth`` hierarchy hops of the connector, and the records the hierarchy does not place that belong to it or to a group less than ``depth`` hops down
        (Neo4j's and ArangoDB's bound on the flatten of a connector: a placed record counts by its hops, an unplaced one as one below its group). The hops pass through any node,
        a deleted one too, as Neo4j's walk does (ArangoDB's stops at a deleted one). When they are more than WITHIN_MAX, the levels that fit instead: the rows of the first ``k``
        levels, those of level ``k`` and the hops left (``kgl.within_sql`` asks each row of the page its way up to level ``k``)."""
        levels: list[list[int]] = [[app_sk]]
        seen = {app_sk}
        groups: list[int] = []

        def wide(k: int) -> tuple[list[int], list[int], int]:
            # levels[:k + 1] are read whole: the first k levels fit, the rest is too many to carry
            return sorted({sk for lv in levels[1:k + 1] for sk in lv}), levels[k], depth - k
        for k in range(depth):
            # Read only as many rows as could still fit: a level that fills them is too wide already, unless rows met before took some (then it is read again whole).
            room = WITHIN_MAX + 1 - len(seen)
            rows = await self._kq(lambda tx, f=levels[-1], n=room: tx.fetch(kgl.HIER_CHILDREN, org, f, n), transaction)
            if len(rows) == room:
                if len(seen | {r["sk"] for r in rows}) > WITHIN_MAX:
                    return wide(k)
                rows = await self._kq(lambda tx, f=levels[-1]: tx.fetch(kgl.HIER_CHILDREN, org, f, WITHIN_MAX + 1), transaction)
            fresh = [r for r in rows if r["sk"] not in seen]
            if len(rows) > WITHIN_MAX or len(seen | {r["sk"] for r in fresh}) > WITHIN_MAX:
                return wide(k)
            seen |= {r["sk"] for r in fresh}
            if k < depth - 1:
                groups += [r["sk"] for r in fresh if r["kind"] == 2]
            levels.append(list(dict.fromkeys(r["sk"] for r in fresh)))
            if not levels[-1]:
                break
        async def read_unplaced(tx: Tx) -> list[Any]:
            return await tx.fetch(kgl.UNPLACED, org, groups, app_id, WITHIN_MAX + 1)
        unplaced = await self._kq(lambda tx: kg_read.in_savepoint(tx, read_unplaced), transaction)
        if len(seen) + len(unplaced) > WITHIN_MAX:
            # the groups that place them are of the first depth - 1 levels; at depth 0 only the connector's own records list (no hop, as carried)
            return wide(max(0, min(depth, len(levels)) - 1))
        return sorted((seen - {app_sk}) | {r["sk"] for r in unplaced})

    async def _kh_name_hits(self, org: str, app_id: str, app_sk: int, filters: dict[str, Any], transaction: str | None) -> list[int] | None:
        """The rows of the connector a name search can match, found by the trigram index of the graph nodes' names (``kgl.name_pattern``): every row the search keeps
        and some more, which the page's own conditions (the search's among them) drop. None, so that the page walks its sort order as before, when the search has
        nothing the index can look up, matches more than NAME_HITS_MAX nodes, or runs as a job (the vetted read is the services' only). Called for a page that
        reads one snapshot only.
        The org is the session's: ``graph.records_by_name`` reads ``app.org_id`` itself.
        The index reads the graph's names and the search's condition kg's, which differ for a node whose change the drain has not projected: those nodes (the
        connector's keys in the change log, read in the same snapshot as the rows, since a drain projects and acknowledges in one commit) are candidates too, so
        a row still listed under its old name is found by it, as the walk finds it. More than NAME_HITS_MAX of them, or a key that cannot be read, walks.
        A search the connector's own rows prove would match more than NAME_HITS_MAX walks before the index is read, as it would after it: the read costs the whole bitmap
        of the pattern whatever its limit. A sample of NAME_SAMPLE rows spread over the keys says how many rows the proof must read (none when at least a quarter of the
        probes land on rows already seen, or fewer than half of the rows are live and match), and the proof reads at most NAME_PROOF_MAX rows by key, live or not, and
        counts the live matches.
        A search by a whole file name can also mean the rows named without the ending (``filters_sql``): that name is looked up as well.
        Either way the page lists the same rows, but one:
        shortcut: a file name whose part before the ending the index cannot narrow is looked for in the connector's first NAME_PROOF_MAX rows only; upgrade with the
        ending stored in the row."""
        file = file_name_query(filters.get("search_query") or "")
        pattern = kgl.name_pattern(filters.get("search_query"))
        if pattern is None or current_or_system().kind == "system" or not 0 < len(app_id) <= 200:      # the function's own argument check
            return None

        async def common(tx: Any, query: str) -> bool:  # noqa: ANN401
            p = kgl.Params([org, app_sk, NAME_SAMPLE])
            s = (await indexed_fetch(tx, kgl.name_sample_sql(query, p), *p.values))[0]
            if s["seen"] * 4 < NAME_SAMPLE * 3 or s["hits"] * 2 < s["seen"]:      # a quarter of the probes on rows already seen: keys too gapped to judge by
                return False
            q = kgl.Params([org, app_sk, min(NAME_PROOF_MAX, 2 * NAME_HITS_MAX * s["seen"] // s["hits"])])
            return (await indexed_fetch(tx, kgl.name_proof_sql(query, q), *q.values))[0]["hits"] > NAME_HITS_MAX

        async def read(tx: Any) -> list[int] | None:  # noqa: ANN401
            if await common(tx, filters["search_query"]):
                return None
            nodes = await tx.fetch(kgl.NAME_NODES, app_id, pattern, NAME_HITS_MAX + 1)
            if len(nodes) > NAME_HITS_MAX:
                return None
            rows: set[int] = set()
            if file:
                stem = kgl.name_pattern(file[0])
                named = await tx.fetch(kgl.NAME_NODES, app_id, stem, NAME_HITS_MAX + 1) if stem and not await common(tx, file[0]) else None
                if named is not None and len(named) <= NAME_HITS_MAX:
                    nodes = [*nodes, *named]
                else:
                    rows = {r["sk"] for r in await indexed_fetch(tx, kgl.NAME_FILES, org, app_sk, file[0], NAME_PROOF_MAX)}
            keys = {(COLL_CODE[n["coll"]], n["node_id"]) for n in nodes}
            pending = [r["key"] for r in await tx.fetch(kgl.NAME_PENDING, org, app_id, NAME_HITS_MAX + 1)]
            if len(pending) > NAME_HITS_MAX or any(k is None or not PENDING_KEY.match(k) for k in pending):
                return None
            keys |= {(int(k[0]), k[2:]) for k in pending if k[0] in "23"}
            if keys:
                colls, ids = zip(*sorted(keys), strict=True)
                rows |= {r["sk"] for r in await tx.fetch(kgl.NAME_ROWS, org, list(colls), list(ids))}
            return sorted(rows)
        return await self._kq(read, transaction)

    async def _kh_not_ready(self, org: str, start_id: str, *, at_app: bool, access: dict[str, Any], transaction: str | None, include_scope: bool, include_total: bool) -> dict[str, Any]:
        """A start of a connector that holds nodes kg has not finished copying (``head``): nothing can be listed below it yet, which the caller answers as a source being prepared.
        Refused as not ready only when the viewer may open the start (the App itself is gated already); a start they may not open is the not-found page, so the answer says
        nothing of a node they cannot see."""
        if not at_app and start_id not in await self._kh_admitter(org, access, transaction, served=False)([start_id]):
            return self._kh_v3_empty_page(start_id, include_scope=include_scope, include_total=include_total, admitted=False)
        raise KnowledgeHubListingNotReady

    async def _kh_grants(self, app_id: str, org_id: str, grantee_ids: list[str], gated_app_ids: list[str], granted_ids: list[str] | None,
                         grants_by_connector: dict[str, list[str]] | None, user_key: str | None, transaction: str | None, *, by_class: bool) -> KhGrants:
        """The viewer's grants for a page of ``app_id``. A page that reads them itself (``user_key``, no grants given) in its own snapshot (``by_class``) reads them from kg when
        kg serves every gated connector (:meth:`_kh_kg_grants`); otherwise, and for the grants a caller gives, by node id (``_kh_v3_page_grants``)."""
        if by_class and user_key and granted_ids is None and grants_by_connector is None and kg_read.enabled() and current_or_system().kind != "system":
            org = current_org_id()
            got = None
            if org_id == org:
                try:      # in a savepoint of the page's snapshot: a failed statement of it leaves the snapshot usable for the read by id
                    got = await self._kq(lambda tx: kg_read.in_savepoint(tx, lambda t: self._kh_kg_grants(t, org, app_id, user_key, gated_app_ids)), transaction)
                except Exception as e:      # kg's read is optional: a failed one is the read by id's, as the check's own kg read is the walk's
                    error_class.log_failure(self.logger, "graph.provider.step_failed", e, include_error_text=False, level=logging.WARNING, op="_kh_grants", step="kg_grants")
            if got is not None:
                return got
        every = await self._kh_v3_page_grants(app_id, org_id, gated_app_ids, granted_ids, grants_by_connector, user_key, transaction)
        return KhGrants(frozenset(every.get(app_id) or ()), frozenset(g for ids in every.values() for g in ids),
                        {"grantee_ids": grantee_ids, "gated_app_ids": gated_app_ids, "by_connector": every})

    async def _kh_kg_grants(self, tx: Tx, org: str, app_id: str, user_key: str, gated_app_ids: list[str]) -> KhGrants | None:
        """The viewer's grants as kg keys (:data:`VIEWER_GRANTS`), in the page's snapshot, and the gate the access check reads the rest by (``_check_gate``). None, for the read
        by id, unless kg serves every connector the viewer is gated into (``drainer.serving_apps``, ``serves`` for each: current, enforced, verified by this code, the principals'
        copy finished) and this process distrusts none of them once their grants are read."""
        gate = await self._check_gate(tx, org, user_key)
        if "linked" not in gate:      # the user is no node of the graph: no grants, as the read by id says
            return KhGrants(access={**gate, "gated_app_ids": list(gated_app_ids)})
        # the gate of this snapshot, within the caller's: a connector the caller was gated into and this snapshot is not has no grant, as the read by id buckets them
        gated = set(gate["gated_app_ids"])
        apps = [a for a in gated_app_ids if a in gated]
        # kg keys no source account (kg.model.PRINCIPALS): the closure holds none of its links, so a viewer linked to one in a gated connector is the read by id's
        if any(coll == "sourceAccounts" for a in apps for coll, _ in gate["linked"].get(a, ())):
            return None
        if apps and set(apps) - await drainer.serving_apps(tx, org, apps):
            return None
        keys = {r["sk"]: r["id"] for r in await tx.fetch(APP_KEYS, org, apps)} if apps else {}
        by = {keys[r["app_sk"]]: r["sks"] for r in await tx.fetch(VIEWER_GRANTS, org, user_key, sorted(keys), list(ORG_SHARE_PERMISSION_TYPES))} if keys else {}
        # after the grants are read: a connector distrusted while they were read is the read by id's
        for a in apps if net.DISTRUSTED else ():
            if await net.distrusted(tx, org, a):
                return None
        wanted = set(apps)
        # and after the last await: a check that read a connector's state let another task distrust one the loop had already passed
        if any((org, a) in net.DISTRUSTED for a in wanted):
            return None
        access = {"grantee_ids": gate["grantee_ids"], "gated_app_ids": apps, "linked": {c: hs for c, hs in gate["linked"].items() if c in wanted}}
        return KhGrants(frozenset(by.get(app_id) or ()), frozenset(sk for sks in by.values() for sk in sks), access, by_sk=True)

    async def kh_pages_read_grants(self, user_key: str, org_id: str, gated_app_ids: list[str]) -> bool:
        """Whether each page of a global listing can read the viewer's grants from kg now (the page's own read, :meth:`_kh_kg_grants`, answers); otherwise the listing reads them by
        node id once, for every page."""
        org = current_org_id()
        if org_id != org or not user_key or not kg_read.enabled() or current_or_system().kind == "system":
            return False
        try:
            return await self._q(lambda tx: self._kh_kg_grants(tx, org, "", user_key, gated_app_ids), None, isolation="repeatable_read") is not None
        except Exception as e:      # kg's read is optional, as on the page (``_kh_grants``): a failed one is the read by id's
            error_class.log_failure(self.logger, "graph.provider.failed", e, include_error_text=False, level=logging.WARNING, op="kh_pages_read_grants", step="kg_grants")
            return False

    async def name_knowledge_hub_parents(self, rows: list[dict[str, Any]], org_id: str, access: dict[str, Any], *, transaction: str | None = None,
                                         user_key: str | None = None) -> None:
        """The interface's naming. When the pages left grants by node id for some gated connector unread (they read them from kg), the check reads the viewer's grants per node
        from the gate instead (``access.grants_of``), so a parent is named the same as with every grant."""
        by = access.get("by_connector")
        gated = list(access.get("gated_app_ids") or ())
        if user_key and (by is None or not set(gated) <= set(by)) and org_id == current_org_id():
            org = org_id
            gate = await self._q(lambda tx: self._check_gate(tx, org, user_key), transaction, isolation="repeatable_read")
            keep = [a for a in gated if a in set(gate["gated_app_ids"])]
            access = {**gate, "gated_app_ids": gated} if "linked" not in gate else \
                {"grantee_ids": gate["grantee_ids"], "gated_app_ids": keep, "linked": {c: hs for c, hs in gate["linked"].items() if c in set(keep)}}
            await self._kh_v3_name_parents(rows, org_id=org_id, apps=set(gated), access=access, listed_under=None, transaction=transaction)
            return
        await super().name_knowledge_hub_parents(rows, org_id, access, transaction=transaction)

    async def _kh_within_count(self, pbase: kgl.Params, sort_field: str, order: str, where: str, admit_sql: str | None, within: str,
                               admit: Callable[[list[str]], Awaitable[set[str]]] | None, transaction: str | None, *,
                               scopes: list[tuple[str, str]] | None = None) -> tuple[int, dict[str, int], bool]:
        """The total of a depth bound too wide to carry, from the start of its listing: the candidates within the bound that the classes (``admit_sql``) or, without them,
        ``admit`` admit, among the first COUNT_SCAN rows of the order, by type; capped (a lower bound) when the listing goes on past them."""
        found = {"record": 0, "folder": 0, "recordGroup": 0}
        scanned, boundary = 0, None
        while True:
            p = kgl.Params(list(pbase.values))
            p.values[2] = window = min(WINDOW_MAX, COUNT_SCAN - scanned)
            branches = kgl.after(sort_field, order, "next", boundary, p) if boundary is not None else None
            got = await self._kq_page(kgl.page_sql(sort_field, order, "next", where, branches, admit_sql, scopes, mark=within), tuple(p.values), transaction)
            cand = [r for r in got if r["hit"]]
            allowed = await admit([r["id"] for r in cand]) if admit is not None and cand else set()
            for r in cand:
                if r["ok"] if admit is None else r["id"] in allowed:
                    found["recordGroup" if r["kind"] == 2 else "folder" if r["folder"] else "record"] += 1
            read = kgl.window_size(got, admitted=admit_sql is not None)
            scanned += read
            if read < window or scanned >= COUNT_SCAN:
                return sum(found.values()), {k: v for k, v in found.items() if v}, read >= window
            value_col, order_col = kgl.SORTS[sort_field]
            last = got[-1]
            boundary = {"nullRank": 1 if last[order_col] is None else 0, "sortKey": last[value_col], "id": last["id"]}

    def _kh_window_classes(self, org: str, app_id: str, app_sk: int, gset: KhGrants, profile: HeldProfile, checked: Callable[[list[str]], Awaitable[set[str]]],
                           transaction: str | None) -> WindowClasses:
        return WindowClasses(self, org, app_id, app_sk, gset, profile, checked, transaction)

    def _kh_admitter(self, org: str, access: dict[str, Any], transaction: str | None, *, served: bool) -> Callable[[list[str]], Awaitable[set[str]]]:
        """The access check for a list of ids: kg first for a connector it serves, the live walk otherwise."""
        async def admit(ids: list[str]) -> set[str]:
            out: set[str] = set()
            for i in range(0, len(ids), ADMIT_CHUNK):
                chunk = ids[i:i + ADMIT_CHUNK]
                if served:
                    rows = await self._kh_v3_accessible_rows("", org, chunk, [], access=access, transaction=transaction)
                else:      # kg decides nothing for a connector it does not serve: the live check is asked directly, without the read of kg that would hand every row back to it
                    rows = await self._kq(lambda tx, c=chunk: access_sql.accessible_rows(tx, org, c, [], access), transaction)
                out |= {r["id"] for r in rows}
            return out
        return admit

    def _kh_admitted_of(self, sets: dict[str, Any] | None, gset: KhGrants, admit: Callable[[list[str]], Awaitable[set[str]]]) -> Callable[[list[Any]], Awaitable[set[str]]]:
        """Of rows of the listing's window, the ids the viewer may open: the classes decide what they can, the access check the rest."""
        async def admitted_of(rows: list[Any]) -> set[str]:
            ok, left = self._kh_class_split(rows, sets, gset)
            return ok | (await admit([r["id"] for r in left]) if left else set())
        return admitted_of

    @staticmethod
    def _kh_class_split(rows: list[Any], sets: dict[str, Any] | None, granted: KhGrants) -> tuple[set[str], list[Any]]:
        """Of rows, the ids the stamped classes admit, and the rows the classes do not decide (no stamp, a placeholder, a pending restamp, a class kg cannot vouch for): those go to the access check."""
        if sets is None:
            return set(), list(rows)
        ok: set[str] = set()
        left: list[Any] = []
        for r in rows:
            # a row of another connector has its connector's classes, not these: the check decides it, as it does a deleted or a foreign one
            if (r["r13"] is False and r["has_path"] and r["class_id"] is not None and not r["fenced"] and not r["placeholder"] and r["class_id"] not in sets["unvouched"]
                    and r["app_sk"] == sets["app_sk"] and not r["deleted"] and not r["alien"] and (sets["known"] is None or r["class_id"] in sets["known"])):
                if r["class_id"] in sets["plain"] or (r["class_id"] in sets["own"] and granted.has(r)):
                    ok.add(r["id"])
            else:
                left.append(r)
        return ok, left

    async def _kh_top_grants(self, org: str, app_id: str, user_key: str | None, granted: KhGrants, transaction: str | None) -> TopGrants:
        """The viewer's grants of the connector that can be chain-tops (:class:`TopGrants`), read from kg by the principals the user holds in it (``kg.grant_marks``) for a
        connector kg serves; every grant otherwise (``kg.hierarchy.answer``: the switch off, a caller's own transaction, the system role, a connector not served, an error)."""
        async def keys(sks: list[int]) -> dict[int, str]:
            return {r["sk"]: r["id"] for r in await self._kq(lambda tx: tx.fetch(KEYS, org, sks), transaction)}

        async def read(tx: Tx) -> tuple[dict[int | None, list[int]], dict[int, str], dict[int, int]]:
            app_sk = await kg_hierarchy._served(tx, org, app_id)
            by: dict[int | None, list[int]] = {}
            parents: dict[int, int] = {}
            if (app := await tx.fetchval(APP_DOC, org, app_id)) is None or not chain_tops_apply(_doc(app)):
                return by, {}, parents
            # shortcut: a viewer linked to a source account here gets every grant (the walk's input, as before kg.grant_marks); key source accounts in kg to read theirs
            if await tx.fetchval(LINKED_ACCOUNT, org, user_key, app_id):
                raise kg_hierarchy.Fallback("source_account")
            for sk, (g, par) in (await grant_marks.candidates(tx, org, app_sk, user_key)).items():
                by.setdefault(g, []).append(sk)
                if par is not None:
                    parents[sk] = par
            loose = {r["sk"]: r["id"] for r in await tx.fetch(KEYS, org, by[None])} if by.get(None) else {}      # read here: ``TopGrants.held`` runs inside the caller's units
            return by, loose, parents
        got = await kg_hierarchy.answer(self, "chain_top_grants", transaction, read) if user_key and granted else None
        by, loose, parents = got or (None, {}, {})
        return TopGrants(granted, by, loose, keys, parents)

    async def _kh_open_groups(self, org_id: str, top: TopGrants, access: dict[str, Any], transaction: str | None) -> set[int]:
        """Of the record groups the grants ``top`` are in, the ones the viewer may open (as the chain-top walk asks: ``check_access``): a chain-top in one is listed there, not under the App."""
        org = current_org_id()
        ids = {r["sk"]: r["id"] for r in await self._kq(lambda tx: tx.fetch(KEYS, org, sorted(top.groups)), transaction)} if top.groups else {}
        opened = (await self.check_access("", org_id, node_ids=set(ids.values()), access=access, transaction=transaction)).node_ids if ids else frozenset()
        return {sk for sk, i in ids.items() if i in opened}

    def _kh_tops_under(self, org: str, app_id: str, access: dict[str, Any], top: TopGrants, transaction: str | None, *, apply: bool) -> Callable[[list[Any]], Awaitable[set[int]]] | None:
        """Of group rows, the sks the chain-top walk places a record under (``_kh_v3_chain_tops``, the rule every store shares), for the placeholder walk and the arrows. Held for
        the request: the groups that hold a grant that can be a chain-top (``kgl.HELD_ANY`` for those of no known group), then, for the groups asked that hold one, the
        placements of the grants of those groups (and of no known group) in one pass; each question after that is answered from them. None in an App that opens everything."""
        if not apply or not top.granted:
            return None
        held: set[int] | None = None
        placed: set[str] = set()
        done: set[int] = set()

        async def under(groups: list[Any]) -> set[int]:
            nonlocal held
            if held is None:
                loose = await top.ids(())
                held = top.groups | ({r["sk"] for r in await self._kq(lambda tx: tx.fetch(kgl.HELD_ANY, org, loose), transaction)} if loose else set())
            asked = [g for g in groups if g["sk"] in held]
            if new := {g["sk"] for g in asked} - done:
                ids = await top.ids(new)
                by_groups = await self._kh_v3_chain_top_groups(app_id, org, ids, ANY_GROUP, transaction) if ids else []
                found = await self._kh_v3_chain_tops(app_id, org, access, transaction, only_group=ANY_GROUP, by_groups=by_groups) if by_groups else {}
                placed.update(g for g, rows in found.items() if rows and g != app_id)
                done.update(new if top.by_group is not None else held)      # without kg's groups the one pass placed every grant
            return {g["sk"] for g in asked if g["id"] in placed}
        return under

    @staticmethod
    async def _kh_held_lists(page: list[Any], read: tuple | None, lists: set[int], tops: Callable[[list[Any]], Awaitable[set[int]]] | None) -> set[int]:
        """Of the page's groups that hold a granted record (``read[3]``) and list nothing else, those a chain-top is placed under: their arrow is on too."""
        held = [c for c in page if read and c["sk"] in read[3] and c["sk"] not in lists]
        return await tops(held) if tops and held else set()

    async def _kh_leads(self, stubs: list[Any], hidden: int | None, admitted_of: Callable[[list[Any]], Awaitable[set[str]]], org: str, transaction: str | None, *,
                        tops: Callable[[list[Any]], Awaitable[set[int]]] | None = None, budget: LeadBudget | None = None) -> tuple[set[int], set[int]]:
        """Of placeholders the viewer may open (rows, in the caller's order), the sks that lead somewhere (:meth:`_kh_lead`), and the sks left undecided. Each placeholder is decided by
        a walk of its own, so its answer is the same in any window, page or cursor. ``budget`` is the request's (:class:`LeadBudget`, shared by every call of one page: its rows,
        its total and its arrows): LEAD_NODES rows at most over all their walks, none started after BUDGET_S. The request's first walk has all of it, so a caller that resumes at
        the first undecided placeholder always moves on; the next ones share what is left (their first level in one statement), and one the request cannot finish within it is
        left undecided, never taken as leading nowhere."""
        budget = budget or LeadBudget()
        memo = budget.decided
        todo = [r for r in {r["sk"]: r for r in stubs}.values() if r["sk"] not in memo]

        def may_start() -> bool:
            return budget.spent == 0 or (budget.spent < LEAD_NODES and time.monotonic() - budget.t0 <= BUDGET_S)
        if todo and may_start():
            found, used = await self._kh_lead(todo[0], hidden, admitted_of, org, transaction, tops, allowance=LEAD_NODES - budget.spent)
            budget.spent += used
            if found is not None:
                memo[todo[0]["sk"]] = found
        rest = todo[1:] if todo and todo[0]["sk"] in memo else []
        if rest and may_start():
            b = LEAD_NODES - budget.spent
            got = await self._kq(lambda tx, f=[r["sk"] for r in rest]: tx.fetch(kgl.children_of_sql(total=True), org, f, LEAD_PER, hidden, b), transaction)
            budget.spent += len(got)
            kids: dict[int, list[Any]] = {}
            for r in got:
                kids.setdefault(r["parent"], []).append(r)
            # the statement reads the placeholders in the order asked: cut at its bound, the last one read may be partial and those after it are unread (undecided)
            whole = rest if len(got) < b else rest[:[r["sk"] for r in rest].index(got[-1]["parent"])]
            read = {w["sk"] for w in whole}
            ok = await admitted_of([r for r in got if r["parent"] in read]) if whole else set()
            for r in whole:
                if not may_start():
                    break
                found, used = await self._kh_lead(r, hidden, admitted_of, org, transaction, tops, allowance=LEAD_NODES - budget.spent, first=(kids.get(r["sk"], []), ok))
                budget.spent += used
                if found is None:      # the request's rows ran out before this walk ended: it and the ones after it wait for the next page
                    break
                memo[r["sk"]] = found
        return {r["sk"] for r in stubs if memo.get(r["sk"])}, {r["sk"] for r in stubs if r["sk"] not in memo}

    async def _kh_lead(self, root: Any, hidden: int | None, admitted_of: Callable[[list[Any]], Awaitable[set[str]]], org: str, transaction: str | None,  # noqa: ANN401
                       tops: Callable[[list[Any]], Awaitable[set[int]]] | None, *, allowance: int, first: tuple[list[Any], set[str]] | None = None) -> tuple[bool | None, int]:
        """Whether a path of nodes the viewer may open leads from the placeholder ``root`` to a node that is no placeholder, or to a placeholder group a chain-top is placed under
        (``tops``): its walk alone, level by level through the open placeholders below it, each node once, at most LEAD_NODES rows and group checks of its own; and the rows it read
        here (``first``, its own children and the ids among them the viewer may open, were read by the caller and are not counted). None when the request's ``allowance`` ran out
        before the walk could end: the answer is then unknown, not no."""
        seen, level, used, mine = {root["sk"]}, [root], 0, 0      # used: rows read here, against the allowance; mine: the walk's own count, against LEAD_NODES

        def cap() -> tuple[int, bool]:
            """How many more rows or checks this walk may take, and whether that is its own bound (else the request's)."""
            own, left = LEAD_NODES - mine, allowance - used
            return (own, True) if own <= left else (left, False)
        for depth in range(LEAD_DEPTH):
            groups = sorted((r for r in level if r["kind"] == 2), key=lambda r: r["sk"])
            if tops and groups:
                # each group asked is one of the walk's LEAD_NODES: past them it stops, as at a row past them (the same groups on every run, in key order)
                room, own = cap()
                asked = groups[:max(0, room)]
                used, mine = used + len(asked), mine + len(asked)
                if asked and await tops(asked):
                    return True, used
                if len(asked) < len(groups):
                    return (False if own else None), used
            if depth == 0 and first is not None:
                got, ok = first
                mine += len(got)
            else:
                room, own = cap()
                if room <= 0:
                    return (False if own else None), used
                got = await self._kq(lambda tx, f=sorted(r["sk"] for r in level), b=room: tx.fetch(kgl.children_of_sql(total=True), org, f, LEAD_PER, hidden, b), transaction)
                used, mine = used + len(got), mine + len(got)
                ok = None
            fresh = [r for r in got if r["sk"] not in seen]
            if ok is None:
                ok = await admitted_of(fresh) if fresh else set()
            if any(r["id"] in ok and not r["placeholder"] for r in fresh):
                return True, used
            if (depth > 0 or first is None) and len(got) >= room and not own:      # cut by the request's rows, not its own: what lies past the cut is unknown
                return None, used
            level = []
            for r in fresh:
                if r["id"] in ok and r["placeholder"] and r["sk"] not in seen:
                    seen.add(r["sk"])
                    level.append(r)
            if not level:
                break
        return False, used

    async def _kh_arrows_read(self, tx: Tx, org: str, page: list[Any], hidden: int | None, sets: dict[str, Any] | None, gset: KhGrants, access: dict[str, Any], *,
                              tops: TopGrants | None, bound: int | None = None, cut: set[int] | None = None) -> tuple[set[int], list[Any], set[str], set[int]]:
        """The read behind the arrows of a page's rows, in the caller's unit: the rows a statement over the classes finds a child for (a connector kg serves: exact), and for the
        others a sample of their children with the ones the viewer may open (the classes, then the live check for what they do not decide). Last, with ``tops``, the groups that
        hold a grant that can be a chain-top listed under them (``TopGrants.held``). ``bound``: the sample reads at most that many rows in all, the rows in the order asked;
        the rows whose sample it cut or did not reach go into ``cut`` (their arrow is unknown unless a child read lights it)."""
        asked = [c["sk"] for c in page if not c["hide_children"]]
        lists: set[int] = set()
        if not asked:
            return lists, [], set(), set()
        groups = [c["sk"] for c in page if c["kind"] == 2 and not c["hide_children"]]
        held = await tops.held(tx, org, groups) if tops and groups else set()
        rest = asked
        if sets is not None and sets["known"] is not None:      # a browse decides by the classes it has read: those of these rows' children too
            sets = await cover_children(tx, org, sets, asked, hidden)
        if sets is not None:
            q = kgl.Params([org, asked, hidden])
            admit_c = kgl.class_admit("c", q, {"plain": sorted(sets["plain"]), "own": sorted(sets["own"]), "unvouched": sorted(sets["unvouched"]), "granted": sorted(gset.own),
                                                "by_sk": gset.by_sk, "walked": set()})
            # a child the classes do not decide (no stamp, a placeholder, a class kg cannot vouch for, another connector's): only the rows that have one are sampled
            found = await tx.fetch(kgl.as_sets(kgl.arrows_sql(admit_c, kgl.undecided_child(q, sorted(sets["unvouched"]), sets["app_sk"]), ARROW_CHILDREN), q.values), *q.values)
            lists = {r["sk"] for r in found if r["lists"]}
            rest = [r["sk"] for r in found if not r["lists"] and r["undecided"]]
        # the sample: a row's first children (never a pass over all of them), the classes deciding what they can and the live check the rest
        if bound is None or not rest:
            kids = list(await tx.fetch(kgl.children_of_sql(), org, rest, ARROW_CHILDREN, hidden)) if rest else []
        else:
            kids = list(await tx.fetch(kgl.children_of_sql(total=True), org, rest, ARROW_CHILDREN, hidden, bound)) if bound > 0 else []
            if len(kids) >= bound and cut is not None:      # the last row read may be partial, the ones after it unread
                cut |= set(rest[rest.index(kids[-1]["parent"]) if kids else 0:])
        ok, left = self._kh_class_split(kids, sets, gset)
        # A row's arrow is on once one child it may open is no placeholder (``_kh_lists``): the check is asked first about one such child of each row the classes did not
        # light, then about the rest of the sample of the rows still unlit only. Asked about every child of the sample, it read ARROW_CHILDREN children a row, nearly all of
        # them readable (at 10M records, 10,000 children a page of a connector with more classes than a page evaluates, about 900 ms of the walk).
        lit = lists | {k["parent"] for k in kids if k["id"] in ok and not k["placeholder"]}
        first = list({k["parent"]: k["id"] for k in reversed(left) if k["parent"] not in lit and not k["placeholder"]}.values())
        ok |= await self._kh_check_ids(tx, org, first, access)
        lit |= {k["parent"] for k in left if k["id"] in ok and not k["placeholder"]}
        asked = set(first)
        ok |= await self._kh_check_ids(tx, org, list(dict.fromkeys(k["id"] for k in left if k["parent"] not in lit and k["id"] not in asked)), access)
        return lists, kids, ok, held

    @staticmethod
    async def _kh_check_ids(tx: Tx, org: str, ids: list[str], access: dict[str, Any]) -> set[str]:
        """The ids of ``ids`` the access check admits, ADMIT_CHUNK at a time, in the caller's unit."""
        ok: set[str] = set()
        for i in range(0, len(ids), ADMIT_CHUNK):
            ok |= {r["id"] for r in await access_sql.accessible_rows(tx, org, ids[i:i + ADMIT_CHUNK], [], access)}
        return ok

    async def _kh_lists(self, read: tuple[set[int], list[Any], set[str], set[int]], hidden: int | None, admitted_of: Callable[[list[Any]], Awaitable[set[str]]], org: str,
                        transaction: str | None, tops: Callable[[list[Any]], Awaitable[set[int]]] | None = None, budget: LeadBudget | None = None, *,
                        undecided: set[int] | None = None) -> set[int]:
        """The rows of the page whose opening lists something (from :meth:`_kh_arrows_read`): a child the viewer may open, a placeholder only when it leads somewhere
        (:meth:`_kh_leads`); none for a group that hides its children. ``undecided`` collects the rows whose answer waits on a placeholder the request's budget left undecided."""
        lists, kids, ok, _ = read
        by_stub: dict[int, set[int]] = {}
        stubs: list[Any] = []
        for r in kids:
            if r["id"] not in ok:
                continue
            if not r["placeholder"]:
                lists.add(r["parent"])
            elif r["parent"] not in lists:
                by_stub.setdefault(r["sk"], set()).add(r["parent"])
                stubs.append(r)
        if by_stub:
            # shortcut: a placeholder the request's budget leaves undecided lights no arrow; opening the row resumes before it (a sidebar resumes before the row itself,
            # ``_kh_browse``). Upgrade if rows of many wide placeholders are common.
            led, unsure = await self._kh_leads([r for r in stubs if by_stub[r["sk"]] - lists], hidden, admitted_of, org, transaction, tops=tops, budget=budget)
            for sk in led:
                lists |= by_stub[sk]
            if undecided is not None:
                undecided |= {p for sk in unsure for p in by_stub[sk]} - lists
        return lists

    async def _kh_flat_viewer(self, sets: dict[str, set[int]] | None, where: str, base: kgl.Params, admit: Any, granted: KhGrants, transaction: str | None,  # noqa: ANN401
                              keys: str | None = None) -> dict[str, Any] | None:
        """What the viewer's grants open of a connector kg serves, by class: the classes met with no grant of the row's own (``plain``), the classes that need the row's own grant (``own``), the classes
        kg cannot vouch for (``unvouched``) and the few rows no class decides, with the ones among them the access check admits (``walked``). None when the connector is not served or too many rows are
        left to the check: the rows are then asked of the access check one window at a time."""
        if sets is None:
            return None
        plain, own, unvouched = sorted(sets["plain"]), sorted(sets["own"]), sorted(sets["unvouched"])
        p = kgl.Params(list(base.values))
        p.values[2] = UNDECIDED_MAX + 1
        sql = kgl.undecided_sql(where, p.add(unvouched), keys)
        left = [r["id"] for r in await self._kq(lambda tx, s=sql, v=tuple(p.values): tx.fetch(s, *v), transaction)]
        if len(left) > UNDECIDED_MAX:
            return None
        return {"plain": plain, "own": own, "unvouched": unvouched, "left": left, "walked": await admit(left) if left else set(), "granted": sorted(granted.own),
                "by_sk": granted.by_sk}

    async def _kh_flat_exact(self, org: str, app_sk: int, where: str, base: kgl.Params, viewer: dict[str, Any], transaction: str | None,
                             keys: str | None = None) -> tuple[int, dict[str, int], bool]:
        """The total of a connector kg serves, from the stamped classes: what the viewer's grants open by class are counted where the rows are, up to COUNT_CAP, and the few rows kg does not decide
        are counted from the access check's answer. Rows the counters count are exact and come on top of the capped scan, so a capped total is a lower bound that can pass COUNT_CAP;
        the counts by type always add up to the total."""
        left, walked = viewer["left"], viewer["walked"]
        # With no filter and nothing hidden, the classes met with no grant of the row's own are counted from the counters (every row of them, no cap); the rows that need
        # their own grant are still counted where they are.
        folded = None
        if kg_counts.serving() and not where:
            plain = sorted(set(viewer["plain"]) - set(viewer["unvouched"]))
            folded = await self._kq(lambda tx: kg_counts.class_rows(tx, org, app_sk, plain), transaction)
        q = kgl.Params(list(base.values))
        q.values[2] = COUNT_CAP + 1
        sql = kgl.count_sql(where, q.add([] if folded is not None else viewer["plain"]), q.add(viewer["own"]), q.add(viewer["granted"]), q.add(viewer["unvouched"]), keys,
                            by_sk=viewer["by_sk"])
        counts, capped = capped_counts(await self._kq(lambda tx, s=sql, v=tuple(q.values): tx.fetch(s, *v), transaction))
        for (kind, folder), n in (folded or {}).items():
            counts["recordGroup" if kind == 2 else "folder" if folder else "record"] += n
        if left:       # the rows the check admitted, by type, from their own rows
            by_id = {r["id"]: r for r in await self._kq(lambda tx: tx.fetch("/* pipeshub:kg.listing_walked */ SELECT id, kind, folder FROM kg.records r WHERE org_id = $1 AND app_sk = $2 AND kind IN (2, 3) AND id = ANY($3::text[])", org, app_sk, sorted(walked)), transaction)}
            for i in walked:
                r = by_id.get(i)
                if r:
                    counts["recordGroup" if r["kind"] == 2 else "folder" if r["folder"] else "record"] += 1
        return sum(counts.values()), {k: v for k, v in counts.items() if v}, capped

    async def _kh_flat_count(self, org: str, app_sk: int, where: str, base: kgl.Params, admit: Any, transaction: str | None) -> tuple[int, dict[str, int], bool]:  # noqa: ANN401
        """The rows of the first COUNT_SCAN candidates the check admits, by type, and whether there were more candidates (then the total is a lower bound)."""
        counts = {"record": 0, "folder": 0, "recordGroup": 0}
        last, seen, capped = 0, 0, False
        while True:
            p = kgl.Params(list(base.values))
            p.values[2] = COUNT_SCAN - seen + 1
            sql = kgl.scan_sql(where, p.add(last))
            rows = await self._kq(lambda tx, s=sql, v=tuple(p.values): tx.fetch(s, *v), transaction)
            take = rows[:COUNT_SCAN - seen]
            allowed = await admit([r["id"] for r in take]) if take else set()
            for r in take:
                if r["id"] in allowed:
                    counts["recordGroup" if r["kind"] == 2 else "folder" if r["folder"] else "record"] += 1
            seen += len(take)
            if len(rows) > len(take):
                capped = True
                break
            if len(rows) < p.values[2]:
                break
            last = rows[-1]["sk"]
        return sum(counts.values()), {k: v for k, v in counts.items() if v}, capped

    async def _kh_flat_rows(self, org: str, app_id: str, app_doc: dict, cands: list[Any], sort_field: str, transaction: str | None,
                            also: Callable[[Tx], Awaitable[Any]] | None = None, under: dict[str, Any] | None = None, tx: Tx | None = None) -> tuple[list[dict[str, Any]], Any]:
        """The rows of a page as the listing returns them, from the documents of the page's nodes; ``also`` is read in the same unit and its answer handed back beside them.
        ``under``: the node a browse lists them under, the parent every row names (its other parents are not read). ``tx``: read in the caller's unit."""
        if not cands:
            return [], None
        col, order_col = kgl.SORTS[sort_field]
        sks = [c["sk"] for c in cands]
        sks_all = sorted({*sks, *(c["parent_sk"] for c in cands if c["parent_sk"]), *(c["group_sk"] for c in cands if c["group_sk"])})

        async def read(tx: Tx) -> tuple:
            if under is not None:      # the rows' own keys are on the rows
                links, keys = [], {c["sk"]: (CODE_COLL[c["coll"]], c["id"]) for c in cands}
            else:
                links = await tx.fetch(LINKS, org, sks)
                extra = sorted({*sks_all, *(r["parent_sk"] for r in links)})
                keys = {r["sk"]: (CODE_COLL[r["coll"]], r["id"]) for r in await tx.fetch(KEYS, org, extra)}
            pairs = sorted(set(keys.values()))
            docs = {(r["coll"], r["id"]): _doc(r["doc"]) for r in await tx.fetch(DOCS, org, [c for c, _ in pairs], [i for _, i in pairs])}
            files = {r["from_id"]: r for r in await tx.fetch(FILES, org, [c["id"] for c in cands if c["kind"] == 3])}
            return links, keys, docs, files, (await also(tx) if also else None)
        links, keys, docs, files, more = await (read(tx) if tx is not None else self._kq(read, transaction))
        up: dict[int, list[tuple[int, int]]] = {}
        for lk in links:
            up.setdefault(lk["child_sk"], []).append((lk["parent_sk"], lk["kind"]))

        def option(sk: int, *, own: bool) -> dict[str, Any] | None:
            key = keys.get(sk)
            d = docs.get(key) if key else None
            if not d:
                return None
            o = {"id": d["id"], "name": d.get("name") or d.get("recordName") or d.get("groupName"), "nodeType": _node_type(key[0], d), "isInternal": bool(d.get("isInternal"))}
            return {**o, "ownGroup": True} if own else o
        out = []
        for c in cands:
            coll = CODE_COLL[c["coll"]]
            d = docs.get((coll, c["id"])) or {}
            f = files.get(c["id"])
            hier = [c["parent_sk"], *(p for p, k in up.get(c["sk"], []) if k == 1)]
            grp = [c["group_sk"], *(p for p, k in up.get(c["sk"], []) if k == 2)]
            options = [under] if under is not None else [o for o in (*(option(p, own=False) for p in hier if p), *(option(g, own=True) for g in grp if g)) if o]
            options.append({"id": app_id, "name": app_doc.get("name"), "nodeType": "app", "isInternal": False})
            key = c[col]
            out.append({
                "id": c["id"], "name": d.get("name") or d.get("recordName") or d.get("groupName"), "nodeType": _node_type(coll, d), "parentId": None, "parentType": None,
                "parentName": None, "parentIsInternal": False, "origin": "COLLECTION" if app_doc.get("type") == "KB" else "CONNECTOR", **flat_row_fields(d, app_id, app_doc, f), "recordType": d.get("recordType"), "recordGroupType": d.get("groupType"), "indexingStatus": d.get("indexingStatus"),
                "reason": d.get("reason"), "uploadedBy": d.get("uploadedBy"), "embedDone": d.get("embedDone"), "embedTotal": d.get("embedTotal"), "createdAt": c["created_ms"], "updatedAt": c["updated_ms"],
                "mimeType": d.get("mimeType"), "webUrl": shown_weburl(d), "hideWeburl": d.get("hideWeburl"),
                "isPlaceholder": bool(c["placeholder"]), "hasChildren": False, "userRole": None,
                "sortKey": key, "nullRank": 1 if c[order_col] is None else 0, "parentOptions": options})
        return out, more
