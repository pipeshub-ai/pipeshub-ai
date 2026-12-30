"""The knowledge hub's browse of one node (the App, a record group or a record) on PostgreSQL: its children by a hierarchy edge that the viewer may open, and, for the App or a
group, the viewer's chain-tops placed there (granted rows whose hierarchy parents they may not open: ``GraphDBProvider._kh_v3_chain_tops``, the rule every store shares).

A child is listed when the access decision admits it (the same decision as the flat listing's: the stamped classes for a connector kg serves, the live walk otherwise), it is not hidden by a group
that hides its children, and, when it is a placeholder, a path of nodes the viewer may open leads from it to a node that is no placeholder. A group that hides its children lists none. An arrow is on
exactly when opening the row lists something. So the browse lists every hierarchy child the viewer may open, and nothing they may not. The decision does not depend on where the browse starts, so a
placeholder is listed and shows its arrow exactly when a browse of the placeholder itself lists something.

The children of a node are read whole up to :data:`BROWSE_MEMORY_MAX` (:data:`BROWSE_HOLD` in the case it names), admitted, sorted and cut in memory. A wider node is read in windows of the
children indexes of the name and the updated sorts (as the flat listing reads a connector) and is refused in the other sorts.
"""
from __future__ import annotations

import contextlib
import functools
import json
import logging
import time
from typing import TYPE_CHECKING, Any

from app.core.org_context import current_or_system, current_org_id
from app.exceptions.graph_db_exceptions import KnowledgeHubListingTooLarge
from app.services.graph_db.postgres import access as access_sql
from app.services.graph_db.postgres.base import PgBase, _doc
from app.services.graph_db.postgres.kg import grant_marks, net
from app.services.graph_db.postgres.kg import listing as kgl
from app.services.graph_db.postgres.kg import read as kg_read
from app.services.graph_db.postgres.kg.model import CODE_COLL
from app.services.graph_db.postgres.kg.reader import seeks
from app.services.graph_db.postgres.kh_listing import (
    ADMIT_CHUNK,
    ANY_GROUP,
    APP_DOC,
    BUDGET_S,
    CAP_TOTALS,
    COUNT_CAP,
    COUNT_QUICK_S,
    COUNT_S,
    COUNT_SCAN,
    DOCS,
    EXACT_INLINE,
    EXACT_LEADS,
    EXACT_READ,
    EXACT_S,
    KEYS,
    LINKS,
    MAX_SCANNED,
    UNDECIDED_INLINE,
    UNDECIDED_MAX,
    WINDOW_MAX,
    KhGrants,
    LeadBudget,
    TooLong,
    TopGrants,
    _node_type,
    capped_counts,
    chain_tops_apply,
    class_sets,
    cover_rows,
    ends_in,
    filtered_out,
    head,
    hidden_among,
    indexed_fetch,
    where_of,
)
from app.utils import error_class

# The connector of a node kg holds no row for (not copied yet): from its document.

START_CONNECTOR = """/* pipeshub:kg.browse_start_connector */ SELECT doc->>'connectorId' FROM graph.nodes WHERE org_id = $1 AND coll = ANY('{records,recordGroups}'::text[]) AND id = $2
    LIMIT 1"""

# The App's key with the kg epoch of the same snapshot, which the root's facts are kept under (``grant_marks.root_facts``).
ROOT_APP = f"/* pipeshub:kg.root_app */ SELECT (SELECT sk FROM kg.node_keys WHERE org_id = $1 AND coll = 1 AND id = $2) AS sk, {kg_read.EPOCH_SQL} AS epoch"

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.core.db import Tx

BROWSE_MEMORY_MAX = 5_000     # children of one node a browse holds, sorts and cuts in memory; past it only the name and updated sorts are served (by the children indexes), the others are refused
# The same for a node of a connector that kg serves, in one of those two sorts and with no filter (and for the connector itself, when no more chain-tops are read beside its children). A wider
# one reads the rows of the children the viewer may open when they are this few, else those of its page, and of the other children only what the children index holds, where holding them reads
# a row of the table each (from a disk about 0.5 ms apiece: 1,700 children took 1 s).
BROWSE_HOLD = 500
INDEX_SORTS = ("name", "updatedAt")
NO_COUNTS = {"record": 0, "folder": 0, "recordGroup": 0}
# Children one sidebar request samples for its records' arrows, with BUDGET_S: past it the page ends before the next record undecided and a total is capped. Each listing pass
# also reads its first row's sample whole (ARROW_CHILDREN at most), so that a request always moves on.
SIDEBAR_SCAN_MAX = 5_000


class KhBrowseMixin(PgBase):
    async def _kh_browse(self, *, org: str, org_id: str, app_id: str, start_id: str, grantee_ids: list[str], gated_app_ids: list[str], granted_ids: list[str] | None,
                         grants_by_connector: dict[str, list[str]] | None, user_key: str | None, grants_out: dict[str, list[str]] | None, limit: int, sort_field: str, order: str,
                         after: dict[str, Any] | None, direction: str, filters: dict[str, Any], include_total: bool, include_scope: bool, via_parent_id: str | None,
                         transaction: str, name_parents: bool, by_class: bool, exact_total: bool) -> dict[str, Any]:
        """The browse of ``start_id``, in the page's transaction: the page's snapshot (``by_class``: the classes may admit), or a caller's own transaction (every row is asked of the check)."""
        cap = COUNT_CAP if CAP_TOTALS.get() else None if exact_total else EXACT_INLINE // EXACT_READ      # the most children its total counts
        def refused() -> dict[str, Any]:
            return self._kh_v3_empty_page(start_id, include_scope=include_scope, include_total=include_total, admitted=False)
        if org_id != org:
            return refused()
        at_app = start_id == app_id      # the connector itself: kg keeps it as the hierarchy parent of its top nodes, so it is browsed by its own key
        gated = set(gated_app_ids)
        side = bool(filters.get("only_containers"))      # the sidebar: the rows the browse lists that are groups or folders, or records whose arrow is on

        async def resolve(tx: Tx) -> tuple[Any, str] | str:
            """The start and its connector."""
            start, aid = None, app_id
            if not at_app:      # a browse of a node names no connector: it is the one the node belongs to (from the graph when kg has not copied the node)
                found = await tx.fetch(kgl.BROWSE_START, org, start_id)
                start = found[0] if len(found) == 1 else None
                aid = (start["app_id"] if start else None) or (await tx.fetchval(START_CONNECTOR, org, start_id) if not found else None) or ""
            return "refused" if aid not in gated else (start, aid)

        resolved = await self._q(resolve, transaction)
        if resolved == "refused":
            return refused()
        start, aid = resolved
        # The connector's grants, as the flat listing reads them (``_kh_grants``): the seeds, the chain-tops and the class verdicts. The access check reads the grants of the nodes
        # it meets itself, of any gated connector.
        gs = await self._kh_grants(aid, org_id, grantee_ids, gated_app_ids, granted_ids, grants_by_connector, user_key, transaction, by_class=by_class)
        access, held = gs.access, gs
        tops: list[int] = []
        reach: dict[str, Any] | None = None      # where the root's chain-top walk stopped (None: it decided every grant past the page's boundary)
        partial = False      # the root's chain-top walk left grants out (before the boundary, or past ``reach``): its total counts only those it decided
        top = await self._kh_top_grants(org, aid, user_key, gs, transaction) if gs else None
        if top is not None and top.granted.stale is not None:      # changes of the connector's own wait: kg decides every row but those they can have outdated
            gs = held = top.granted
        if top is not None and (at_app or (start is not None and start["kind"] == 2)):
            # The viewer's chain-tops placed here (granted rows whose hierarchy parents they may not open), by the rule every store shares: read beside the node's linked children.
            # Of the grants that can be one, the walk is given those of the groups that can place one here: under the App, a chain-top of a group the viewer may open is
            # listed under that group instead; under a group, only one of that group.
            opened, again = await self._kh_open_groups(org, org_id, aid, top, access, transaction) if at_app else (set(), None)
            groups = top.groups - opened if at_app else {start["sk"]}
            if at_app and top.by_group is not None and not top.waits:      # kg's grants: the walk's rule over kg's rows in one read
                tops = await self._kh_root_tops(org, org_id, aid, top, groups, access, transaction, opened=opened, again=again)
            else:
                mine = await top.ids(groups, root=at_app)
                if at_app and direction == "next" and mine and by_class:      # in one snapshot: the grants' order is the one the children are read in
                    tops, reach, partial = await self._kh_root_tops_walked(org, org_id, aid, mine, access, transaction, sort_field, order, after, limit, exact=exact_total)
                else:
                    by_groups = await self._kh_v3_chain_top_groups(aid, org, mine, None if at_app else start_id, transaction) if mine else []
                    placed = await self._kh_v3_chain_tops(aid, org, access, transaction, only_group=None if at_app else start_id, by_groups=by_groups) if by_groups else {}
                    tops = [c["sk"] for c in placed.get(aid if at_app else start_id, [])]

        async def unit(tx: Tx) -> dict[str, Any] | str:
            """Everything up to the page, in one read: the listing state, the breadcrumbs' trail, the children of a node held whole, and the access check's answer for the start,
            its ancestors and the children the classes do not decide."""
            app_sk, app_doc, hidden, served, _ = await head(tx, org, aid, held, by_class=False)
            if app_sk is None:      # a connector the viewer may browse that holds nodes kg has not finished copying: not ready, as the flat listing says
                return "not_ready"
            # a start of this connector that kg holds and no group above hides (else the browse's 404)
            if not at_app and (start is None or start["app_sk"] != app_sk or start["deleted"] or start["alien"] or await hidden_among(tx, org, hidden, [start["sk"]])):
                return "refused"
            key = app_sk if at_app else start["sk"]
            links = [r["child_sk"] for r in await tx.fetch(kgl.LINKED_CHILDREN, org, key, kgl.LINKS_MAX + 1, hidden)]      # read once: every statement below is handed them
            linked = set(links)
            by_key = [*links, *(sk for sk in tops if sk not in linked)]      # the chain-tops are read by their keys, as the linked children are
            base, where = where_of(org, app_sk, app_doc, filters, hidden, browse=True, stamped=served)
            where += "" if self._kh_lists_placeholders(flatten=False, filters=filters) else " AND NOT r.placeholder"
            bare = where_of(org, app_sk, app_doc, {}, hidden, browse=True)[1] + ("" if self._kh_lists_placeholders(flatten=False, filters={}) else " AND NOT r.placeholder")
            # (of the App only when few chain-tops are read beside its children: each statement of a page read in windows reads them again)
            arrowed, tree = side, side and not any(v for k, v in filters.items() if k != "only_containers")      # a sidebar lists a record by its arrow; one with no other filter
            plain = served and by_class and (tree or where == bare) and sort_field in INDEX_SORTS and (not at_app or len(by_key) <= BROWSE_HOLD)
            most = min(BROWSE_HOLD, BROWSE_MEMORY_MAX) if plain else BROWSE_MEMORY_MAX
            p = kgl.Params(list(base.values))
            p.values[1], p.values[2] = key, most + 1
            links_param = p.add(by_key) if by_key else None
            trail = await self._kh_browse_trail(tx, org, start) if include_scope and not at_app else None
            if at_app:      # the node every row names as its parent
                under = {"id": aid, "name": app_doc.get("name"), "nodeType": "app", "isInternal": False}
            else:
                ck = (CODE_COLL[start["coll"]], start_id)
                d = trail[3].get(ck) if trail else next((_doc(r["doc"]) for r in await tx.fetch(DOCS, org, [ck[0]], [start_id])), None)
                d = d or {}
                under = {"id": start_id, "name": d.get("name") or d.get("recordName") or d.get("groupName"), "nodeType": _node_type(ck[0], d), "isInternal": bool(d.get("isInternal"))}
            rows: list[Any] | None = []
            if at_app and len(tops) > BROWSE_MEMORY_MAX and where == bare:
                rows = None      # with no filter every chain-top (live, listed, not hidden, not the App's own child) is a child the browse reads: more than it holds
            elif len(links) <= kgl.LINKS_MAX and (at_app or not start["hide_children"]):
                got = await indexed_fetch(tx, kgl.children_held_sql(where, links_param), *p.values)
                if tree and plain and got[0]["n"] > most:
                    if not await indexed_fetch(tx, kgl.browse_record_among_sql(bare, links_param), *p.values):      # groups and folders alone: the sidebar lists what the page does
                        arrowed, where = False, bare
                    elif not await indexed_fetch(tx, kgl.browse_dense_sql(bare), org, key, COUNT_CAP + 1, *p.values[3:len(base.values)]):      # few of many hold something: held (a window would pass all the others)
                        plain, most = False, BROWSE_MEMORY_MAX
                        p.values[2] = most + 1
                        got = await indexed_fetch(tx, kgl.children_held_sql(where, links_param), *p.values)
                rows = None if got[0]["n"] > most else [r for r in got if r["sk"] is not None]
            ancestors = [r for sk, r in (trail[4] if trail else {}).items() if sk != start["sk"] and r["kind"] != 1]
            above = {r["class_id"] for r in [*([] if at_app else [start]), *ancestors]} - {None}

            async def by_kids(*, whole: bool) -> dict[str, Any] | None:
                """The classes of the node's children, as the children index holds them, up to the count's cap (``covers``: every one of them is decided). ``whole``: or None."""
                c = kgl.Params(list(p.values))
                c.values[2] = COUNT_CAP + 1
                kids, n = (await indexed_fetch(tx, kgl.browse_classes_sql(where, links_param), *c.values))[0]
                if whole and n > COUNT_CAP:
                    return None
                got = await class_sets(tx, org, app_sk, held, sorted({*kids, *above}), app_id=aid)
                return got and {**got, "covers": n <= COUNT_CAP and got["known"].issuperset(kids)}
            sets = None
            if served and by_class and rows is not None:      # held whole: decided by the classes of the rows it reads (its arrows add their children's: ``cover_children``)
                sets = await class_sets(tx, org, app_sk, held, sorted({r["class_id"] for r in rows} - {None} | above), app_id=aid)
            elif served and by_class:
                # a wider one by every class of the connector when this process keeps them (they are read again after any write of kg: 0.3 s for 5,000), else by its children's when the
                # index can give them all. A connector with more classes than a page evaluates: by those of the children it reads (any other child is undecided, ``_browse_undecided``)
                if not await kg_read.classes_at_hand(tx, org, app_sk):
                    sets = await by_kids(whole=True)
                sets = sets or await class_sets(tx, org, app_sk, held, None, app_id=aid) or await by_kids(whole=False)
                if sets and plain and len(by_key) <= most:      # of its children only those the classes can open and those they do not decide, held when they are few
                    h = kgl.Params(list(p.values))
                    opened = f"r.class_id = ANY({h.add(sorted(sets['plain'] | sets['unvouched']))}::bigint[]) OR r.app_sk IS DISTINCT FROM {h.add(app_sk)}::bigint"
                    if sets["own"]:
                        opened += f" OR (r.class_id = ANY({h.add(sorted(sets['own']))}::bigint[]) AND {kgl.own_grant('r', h.add(sorted(gs.own)), by_sk=gs.by_sk)})"
                    if gs.stale:
                        opened += f" OR r.sk = ANY({h.add(sorted(gs.stale))}::bigint[])"
                    if sets["known"] is not None and not sets.get("covers"):
                        opened += f" OR NOT r.class_id = ANY({h.add(sorted(sets['known']))}::bigint[])"
                    got = await indexed_fetch(tx, kgl.as_sets(kgl.children_held_sql(where, links_param, opened), h.values), *h.values)
                    rows = None if got[0]["n"] > most else [r for r in got if r["sk"] is not None]
            ok, left = self._kh_class_split(rows or [], sets, gs)
            # the children the classes do not decide are asked here only when they are few; otherwise (kg does not serve the connector, or it is mid-sync) they are asked a page at a time
            windowed = rows is not None and (sets is None or len(left) > UNDECIDED_MAX)
            # one question to the check: the start, its ancestors (which the breadcrumbs name) and those children
            ok2, left2 = self._kh_class_split([*([] if at_app else [start]), *ancestors], sets, gs)
            ok |= ok2
            ids = [r["id"] for r in [*left2, *([] if windowed else left)]]
            for k in range(0, len(ids), ADMIT_CHUNK):
                ok |= {r["id"] for r in await access_sql.accessible_rows(tx, org, ids[k:k + ADMIT_CHUNK], [], access)}
            if not at_app and start_id not in ok:
                return "refused"
            if len(links) > kgl.LINKS_MAX:
                raise KnowledgeHubListingTooLarge
            u = {"start_sk": start["sk"] if start else None, "app_id": aid, "app_sk": app_sk, "app_doc": app_doc, "hidden": hidden, "served": served,
                 "sets": sets, "filtered": filtered_out(aid, app_doc, filters), "under": under, "where": where, "links": links_param, "p": p, "trail": trail, "rows": rows,
                 "opened": ok, "windowed": windowed, "access": access, "side": arrowed, "done": None}
            if not u["filtered"] and rows is not None and not windowed and not arrowed and not any(r["placeholder"] and r["id"] in ok for r in rows):
                # held whole with no placeholder to follow: the page and its rows in this read too
                listed = [r for r in rows if r["id"] in ok]
                page = self._kh_order(listed, sort_field, order, after, direction)[:limit + 1]
                shown_tops = top if chain_tops_apply(app_doc) else None
                out, read = await self._kh_flat_rows(org, aid, app_doc, page, sort_field, transaction, also=lambda t: self._kh_arrows_read(t, org, page, hidden, sets, gs, access, tops=shown_tops),
                                                     under=under, tx=tx)
                u["done"] = (page, len(listed), self._kh_counts(listed), out, read)
            return u

        u = await self._q(unit, transaction)
        if u == "refused":
            return refused()
        if u == "not_ready":
            return await self._kh_not_ready(org, start_id, at_app=at_app, access=access, transaction=transaction, include_scope=include_scope, include_total=include_total)
        app_id, app_sk, app_doc, hidden, served, sets, side = (u[k] for k in ("app_id", "app_sk", "app_doc", "hidden", "served", "sets", "side"))
        if grants_out is not None and not gs.by_sk and gs.later is None:
            grants_out[app_id] = sorted(gs.own)
        if u["filtered"]:      # the start is admitted; the filters leave its connector out
            return self._kh_v3_empty_page(start_id, include_scope=include_scope, include_total=include_total, admitted=True)
        where, links, p, trail, rows, opened = u["where"], u["links"], u["p"], u["trail"], u["rows"], u["opened"]
        gset = gs
        admitted_of = self._kh_admitted_of(sets, gset, self._kh_admitter(org, access, transaction, served=served and gs.stale is None))
        shown_tops = top if chain_tops_apply(app_doc) else None      # the grants whose chain-tops the arrows read
        tops = self._kh_tops_under(org, app_id, access, top, transaction, apply=True) if shown_tops else None
        lead = LeadBudget(most=EXACT_LEADS, seconds=EXACT_S) if cap is None else LeadBudget()      # the request's placeholder walks: its page, its total and its arrows share one budget
        arrows = (hidden, admitted_of, org, transaction, tops, lead)      # what deciding a placeholder and an arrow reads
        on: dict[int, bool] = {}      # a record's arrow, once decided (never while a placeholder below it is undecided)
        # The first row a call looks at may not end it (a request must move on). Its undecided placeholders are walked on one more budget, the request's second and last
        # (so a request's walks read at most twice LEAD_NODES rows); a head still undecided when that runs out is listed (``shown``): the viewer may open it, so listing it
        # cannot over-share, and leaving it out would hide it. Its arrow is off while undecided, as on any page, and the total is capped.
        head_lead = LeadBudget(decided=lead.decided, peeked=lead.peeked)
        shown: set[int] = set()

        def record(r: Any) -> bool:  # noqa: ANN401
            return r["kind"] == 3 and not r["folder"]

        def settled(r: Any) -> bool:  # noqa: ANN401
            return not record(r) or r["sk"] in on or r["sk"] in shown

        scan = {"rows": 0, "t0": time.monotonic()}      # the children the request's sidebar arrows sampled, against SIDEBAR_SCAN_MAX and BUDGET_S

        def spent() -> bool:
            return scan["rows"] >= SIDEBAR_SCAN_MAX or time.monotonic() - scan["t0"] > BUDGET_S

        async def decide(ask: list[Any], head: int | None, bound: int | None) -> None:
            """The arrows of the records ``ask``, into ``on`` (or ``shown`` for ``head``), their children sampled ``bound`` rows at most in all (a record the bound cut and
            no child lights stays undecided; ``head`` is then read whole)."""
            cut: set[int] = set()
            read = await self._kq(lambda tx: self._kh_arrows_read(tx, org, ask, hidden, sets, gset, access, tops=shown_tops, bound=bound, cut=cut), transaction)
            scan["rows"] += len(read[1])
            unsure: set[int] = set()
            lit = await self._kh_arrows(read, ask, *arrows, undecided=unsure)
            unsure |= cut - lit
            on.update((r["sk"], r["sk"] in lit) for r in ask if r["sk"] not in unsure)
            if head in cut - lit:
                await decide([r for r in ask if r["sk"] == head], head, None)
                return
            one = (read[0], [k for k in read[1] if k["parent"] == head], read[2], read[3])
            while head in unsure:      # each pass decides one more of its placeholders, until head_lead runs out
                unsure, known = set(), len(lead.decided)
                lit = await self._kh_arrows(one, [r for r in ask if r["sk"] == head], *arrows[:5], head_lead, undecided=unsure)
                if head not in unsure:
                    on[head] = head in lit
                elif len(lead.decided) == known:
                    shown.add(head)
                    break

        async def keep(rows: list[Any], head: int | None, want: int | None) -> tuple[list[Any], int | None]:
            """The sidebar's rows (``only_containers``): the groups and the folders, and a record only where its arrow is on, as the page's arrows decide it, in the rows'
            order, until ``want`` are kept. The records' arrows are read a window at a time, so a page reads about as many as it lists. The rows end, and the sk where they
            ended is handed back (the caller resumes before it), at a record whose arrow waits on a placeholder the request's budget left undecided, or when the request's
            sampling (``spent``) runs out; ``head``, the first row the caller looked at, is decided anyway (alone once sampling is spent, and on ``head_lead`` past the
            placeholder budget, listed when that cannot decide it either), so a request always moves on."""
            out: list[Any] = []
            size = max(1, want or 50)
            for i, r in enumerate(rows):
                if want is not None and len(out) >= want:
                    return out, r["sk"]
                if not settled(r):
                    if spent() and r["sk"] != head:
                        return out, r["sk"]
                    if spent():
                        await decide([r], head, None)
                    else:
                        await decide([x for x in rows[i:] if not settled(x)][:size], head, max(0, SIDEBAR_SCAN_MAX - scan["rows"]))
                    size = min(WINDOW_MAX, size * 8)
                    if not settled(r):
                        return out, r["sk"]
                if not record(r) or on.get(r["sk"]) or r["sk"] in shown:
                    out.append(r)
            return out, None
        walk = (*arrows, keep if side else None)      # what listing a child reads (``_kh_listed``)

        async def total_of(pre: tuple[list[Any], list[dict[str, Any]]] | None = None) -> tuple[int, dict[str, int], bool]:
            told: tuple[int, dict[str, int], bool] = (0, dict(NO_COUNTS), True)
            with contextlib.suppress(TooLong), ends_in(None if exact_total else COUNT_S if CAP_TOTALS.get() else 2 * COUNT_QUICK_S):
                told = await self._kh_browse_total(p, where, links, sets, gset, walk, cap, pre=pre)
            return (len(page), self._kh_counts(page), True) if told[2] and told[0] < len(page) else told      # at least the rows in hand
        resume, capped, out, read = None, False, None, None
        if u["done"] is not None:
            page, total, counts, out, read = u["done"]
        elif rows is not None and not u["windowed"]:
            ordered = self._kh_order(rows, sort_field, order, after, direction)
            listed, n = await self._kh_listed(ordered, *walk, ok=opened, want=limit + 1)
            page = listed[:limit + 1]
            if len(page) <= limit and n < len(ordered):      # the walks stopped before a placeholder: the page ends there, and the next starts there
                resume = _edge(ordered[n - 1], sort_field)
            if include_total or not side:      # a sidebar's total reads every record's arrow: only when it is asked for
                every, m = await self._kh_listed(self._kh_order(rows, sort_field, order, None, "next"), *walk, ok=opened)
                total, counts, capped = len(every), self._kh_counts(every), m < len(rows)
            else:
                total, counts = 0, dict(NO_COUNTS)
        elif rows is not None:      # held, its rows asked of the check a window at a time in the page's order; the total as for a wide node
            page, resume = await self._kh_held_page(rows, limit, sort_field, order, after, direction, walk)
            total, counts, capped = (await total_of()) if include_total else (0, dict(NO_COUNTS), False)
        elif sort_field not in INDEX_SORTS:      # the children of a wide node are read in index order for these two sorts only
            raise KnowledgeHubListingTooLarge
        else:
            # the first window, the undecided children and the count in one read of the children, where the classes count them (``_kh_browse_total``)
            # the one read of every child is for classes that can leave a child undecided in ways no index finds; otherwise the undecided are probed by index
            # (``_kh_browse_total``) and the window read from the children index of the sort, and neither reads every child
            first, pre = (await self._kh_browse_once(p, where, links, limit, sort_field, order, after, direction, sets, gset, walk, cap)
                          if include_total and sets is not None and not side and not _probed(sets) and not gs.stale else (None, None))
            page, resume = await self._kh_browse_wide(p, where, links, limit, sort_field, order, after, direction, walk, first=first)
            total, counts, capped = (await total_of(pre)) if include_total else (0, dict(NO_COUNTS), False)
        capped = capped or bool(shown)      # a record listed with its arrow undecided: the total is no more exact than the arrow
        if reach is not None:      # the chain-tops past ``reach`` are undecided: the page ends there
            page, out, resume = self._kh_cut(page, out, reach, resume, sort_field, order, limit)
        capped = capped or partial
        # A sidebar's records were settled by ``keep``: their arrows are reused, not sampled again; what the rows still read counts against the request's bound
        known = {c["sk"]: bool(on.get(c["sk"])) for c in page if side and record(c) and settled(c)}
        fresh = [c for c in page if c["sk"] not in known]
        bound, cut = (max(0, SIDEBAR_SCAN_MAX - scan["rows"]) if side else None), set()
        if out is None:      # the rows and their arrows in one read
            out, read = await self._kh_flat_rows(org, app_id, app_doc, page, sort_field, transaction, also=lambda tx: self._kh_arrows_read(tx, org, fresh, hidden, sets, gset, access,
                                                                                                                  tops=shown_tops, bound=bound, cut=cut),
                                                 under=u["under"])
            scan["rows"] += len(read[1]) if read else 0
        lists = await self._kh_arrows(read, fresh, *arrows) | {sk for sk, lit in known.items() if lit}
        for row, c in zip(out, page, strict=True):
            row["hasChildren"] = c["sk"] in lists
        payload: dict[str, Any] = {"rows": out, "total": total if include_total else None, "nRecord": counts["record"], "nFolder": counts["folder"], "nGroup": counts["recordGroup"]}
        if at_app:      # the App's own breadcrumb, from the document already read
            payload["crumbNodes"], payload["crumbEdges"] = [self._kh_app_crumb(app_id, app_doc)], []
        elif trail:
            payload["crumbNodes"], payload["crumbEdges"] = self._kh_browse_scope(app_id, app_doc, u["start_sk"], trail, opened, gated)
        result = await self._kh_v3_page_result(
            payload, limit=limit, direction=direction, include_total=include_total, include_scope=include_scope, scoped_start=True, start_id=start_id, app_id=app_id,
            via_parent_id=via_parent_id, transaction=transaction, org_id=org_id, access=access, listed_under=start_id, name_parents=name_parents)
        if capped:
            result["totalCapped"] = True
        if resume is not None:      # a wide node's scan stopped at a bound before it had a page: the next page starts there
            result["hasMore"] = True
            result["resume"] = resume
        return result

    @staticmethod
    def _kh_app_crumb(app_id: str, app_doc: dict) -> dict[str, Any]:
        """The App's breadcrumb node, as ``_kh_v3_app_scope`` builds it."""
        return {"id": app_id, "name": app_doc.get("name") or "", "nodeType": "app", "subType": app_doc.get("type"), "admitted": True, "isInternal": False, "ownGroups": []}

    @staticmethod
    def _kh_counts(rows: list[Any]) -> dict[str, int]:
        counts = dict(NO_COUNTS)
        for r in rows:
            counts["recordGroup" if r["kind"] == 2 else "folder" if r["folder"] else "record"] += 1
        return counts

    async def _kh_listed(self, rows: list[Any], hidden: int | None, admitted_of: Callable[[list[Any]], Awaitable[set[str]]], org: str, transaction: str | None,
                         tops: Callable[[list[Any]], Awaitable[set[int]]] | None, budget: LeadBudget,
                         keep: Callable[[list[Any], int | None, int | None], Awaitable[tuple[list[Any], int | None]]] | None = None, ok: set[str] | None = None,
                         want: int | None = None) -> tuple[list[Any], int]:
        """Of children in the caller's order, those a browse lists: the ones the viewer may open (``ok`` when already asked), a placeholder only when it leads somewhere
        (:meth:`_kh_leads`), and of those the ones ``keep`` keeps (the sidebar's, ``want`` of them at most); and how many of ``rows`` are decided, a prefix that ends before the
        first placeholder the request's budget left undecided, or where the sidebar stopped (the caller resumes there)."""
        ok = await admitted_of(rows) if ok is None else ok
        stubs = [r for r in rows if r["placeholder"] and r["id"] in ok]
        led, undecided = await self._kh_leads(stubs, hidden, admitted_of, org, transaction, tops=tops, budget=budget) if stubs else (set(), set())
        n = next((i for i, r in enumerate(rows) if r["sk"] in undecided and r["placeholder"] and r["id"] in ok), len(rows))
        listed = [r for r in rows[:n] if r["id"] in ok and (not r["placeholder"] or r["sk"] in led)]
        if keep:
            listed, stop = await keep(listed, rows[0]["sk"] if rows else None, want)
            if stop is not None:
                n = next(i for i, r in enumerate(rows) if r["sk"] == stop)
        return listed, n

    async def _kh_arrows(self, read: tuple | None, rows: list[Any], hidden: int | None, admitted_of: Callable[[list[Any]], Awaitable[set[str]]], org: str, transaction: str | None,
                         tops: Callable[[list[Any]], Awaitable[set[int]]] | None, budget: LeadBudget, *, undecided: set[int] | None = None) -> set[int]:
        """Of ``rows``, the sks whose arrow is on (opening the row lists something), from their :meth:`_kh_arrows_read`: the one rule for a page's arrows and its sidebar.
        ``undecided`` collects the rows left off only because the request's budget left a placeholder below them undecided."""
        lists = await self._kh_lists(read, hidden, admitted_of, org, transaction, tops, budget, undecided=undecided) if read else set()
        return lists | await self._kh_held_lists(rows, read, lists, tops)

    @staticmethod
    def _kh_order(listed: list[Any], sort_field: str, order: str, after: dict[str, Any] | None, direction: str) -> list[Any]:
        """Children held whole, in the listing's order (``kgl.order``) past the keyset boundary, nearest the boundary first."""
        _, order_col = kgl.SORTS[sort_field]

        def cmp(a: Any, b: Any) -> int:  # noqa: ANN401
            va, vb = a[order_col], b[order_col]
            if (va is None) != (vb is None):
                return 1 if va is None else -1
            if va != vb:
                return (-1 if va < vb else 1) * (-1 if order == "DESC" else 1)
            ia, ib = a["id"].encode(), b["id"].encode()      # COLLATE "C": by the bytes of the id
            return (ia > ib) - (ia < ib)
        rows = sorted(listed, key=functools.cmp_to_key(cmp))
        if after is not None:
            edge = _edge_row(after, sort_field)
            rows = [r for r in rows if (cmp(r, edge) > 0 if direction == "next" else cmp(r, edge) < 0)]
        return rows if direction == "next" else list(reversed(rows))

    def _kh_cut(self, page: list[Any], out: list[Any] | None, reach: dict[str, Any], resume: dict[str, Any] | None, sort_field: str, order: str,
                limit: int) -> tuple[list[Any], list[Any] | None, dict[str, Any] | None]:
        """A next page whose chain-tops are decided up to ``reach`` only: its rows past ``reach`` are dropped, and unless it is full of rows before it, it resumes at
        ``reach`` (or where it already resumes, when that is earlier). So a row past ``reach`` is listed by a later page, after its chain-tops are decided."""
        past = {c["sk"] for c in self._kh_order(page, sort_field, order, reach, "next")}
        keep = [i for i, c in enumerate(page) if c["sk"] not in past]
        if past or (resume is None and len(page) <= limit) or (resume is not None and self._kh_order([_edge_row(resume, sort_field)], sort_field, order, reach, "next")):
            resume = reach
        return [page[i] for i in keep], None if out is None else [out[i] for i in keep], resume

    async def _kh_root_tops_walked(self, org: str, org_id: str, app_id: str, granted_ids: list[str], access: dict[str, Any], transaction: str | None, sort_field: str,
                                   order: str, after: dict[str, Any] | None, limit: int, *, exact: bool = False) -> tuple[list[int], dict[str, Any] | None, bool]:
        """The chain-tops a browse of the App lists from its boundary on, by the walk (``_kh_v3_chain_tops``, which decides each grant on its own), and where it stopped. The
        grants are decided in the page's order a window at a time, until more than a page of chain-tops is found or BUDGET_S has passed: then the position of the last grant
        decided is handed back (None when every grant past the boundary is decided), and whether any grant was left out (before the boundary or past that position), when
        the page's total counts only the chain-tops it decided. The first window is always decided, so a request moves on. ``exact``: for an exact total every grant is decided, those
        before the boundary last, unless that takes longer than EXACT_S."""
        async def read(tx: Tx) -> list[Any]:
            app = await tx.fetchval(APP_DOC, org, app_id)      # an App that places no chain-top (``_kh_v3_chain_top_groups``): no grant to order
            return [] if app is None or not chain_tops_apply(_doc(app)) else list(await tx.fetch(kgl.CHAIN_ORDER, org, sorted(set(granted_ids)), app_id))
        rows = await self._kq(read, transaction)
        ordered = self._kh_order(rows, sort_field, order, after, "next")
        ahead, most, seconds = len(ordered), limit, BUDGET_S
        if exact:
            past = {r["sk"] for r in ordered}
            ordered += [r for r in rows if r["sk"] not in past]
            most, seconds = len(ordered), EXACT_S
        found: list[int] = []
        at, window, t0 = 0, _first_window(limit), time.monotonic()
        while at < len(ordered):
            part = ordered[at:at + window]
            at += len(part)
            by_groups = await self._kh_v3_chain_top_groups(app_id, org, list(dict.fromkeys(r["id"] for r in part)), None, transaction)
            placed = await self._kh_v3_chain_tops(app_id, org_id, access, transaction, by_groups=by_groups) if by_groups else {}
            found += [c["sk"] for c in placed.get(app_id, [])]
            if at < len(ordered) and (len(found) > most or time.monotonic() - t0 > seconds):
                return list(dict.fromkeys(found)), _edge(part[-1], sort_field) if at < ahead else None, True
            window = min(WINDOW_MAX, window * 8)
        return list(dict.fromkeys(found)), None, len(ordered) < len(rows)

    async def _kh_held_page(self, rows: list[Any], limit: int, sort_field: str, order: str, after: dict[str, Any] | None, direction: str, walk: tuple) -> tuple[list[Any], dict[str, Any] | None]:
        """The page of children held whole that the check has to be asked about: in the page's order, a window at a time, as the flat listing reads a connector kg does not serve."""
        ordered = self._kh_order(rows, sort_field, order, after, direction)
        need, kept, at, before = limit + 1, [], 0, after
        window, t0 = min(WINDOW_MAX, max(need * 4, 100)), time.monotonic()
        while at < len(ordered) and len(kept) < need:
            got = ordered[at:at + window]
            at += len(got)
            listed, n = await self._kh_listed(got, *walk, want=need - len(kept))
            kept += listed[:need - len(kept)]
            if len(kept) < need and n < len(got):      # the walks stopped before a placeholder: resume there (where the window began, if they decided none of it)
                return kept, _edge(got[n - 1], sort_field) if n else before
            before = _edge(got[-1], sort_field)
            if len(kept) < need and at < len(ordered) and time.monotonic() - t0 > BUDGET_S:
                return kept, _edge(got[-1], sort_field)
            window = min(WINDOW_MAX, window * 8)
        return kept, None

    async def _kh_browse_once(self, p: kgl.Params, where: str, links: str | None, limit: int, sort_field: str, order: str, after: dict[str, Any] | None, direction: str,
                              sets: dict[str, Any], gset: KhGrants, walk: tuple, cap: int | None) -> tuple[list[Any] | None, tuple[list[Any], list[dict[str, Any]]]]:
        """A wide node's first window (as :meth:`_kh_browse_wide` reads it) and what :meth:`_kh_browse_total` reads by the classes (its undecided children and its count), in
        one read of the children (``kgl.browse_once_sql``) instead of three: each child is read once, by its own range or key."""
        org, transaction = walk[2], walk[3]
        q = kgl.Params(list(p.values))
        q.values[2] = _first_window(limit)
        branches = kgl.after(sort_field, order, direction, after, q) if after is not None else None
        unv = sorted(sets["unvouched"])
        sql = kgl.browse_once_sql(sort_field, order, direction, where, branches, links, (q.add(unv), q.add(sets["app_sk"]), q.add(UNDECIDED_MAX + 1)),
                                  (q.add(sorted(sets["plain"])), q.add(sorted(sets["own"])), q.add(sorted(gset.own)), q.add(unv), q.add(sets["app_sk"]), q.add(cap and cap + 1)),
                                  known=None if sets["known"] is None else q.add(sorted(sets["known"])), by_sk=gset.by_sk)

        got = list(await self._kq(lambda tx, s=sql, v=tuple(q.values): tx.fetch(s, *v), transaction))
        und = list(got[0]["undecided"])
        if len(und) > UNDECIDED_MAX:      # too many for the classes to count (mid-sync): the bounded paths, the window by the index and the total of a sample; only their number counts
            return None, (und, [])
        left = list(await self._kq(lambda tx: tx.fetch(kgl.BROWSE_UP, org, und), transaction)) if und else []
        counts = [{"kind": k, "folder": f, "n": n} for k, f, n in json.loads(got[0]["counts"])]
        return [r for r in got if r["sk"] is not None], (left, counts)

    async def _kh_browse_wide(self, p: kgl.Params, where: str, links: str | None, limit: int, sort_field: str, order: str, after: dict[str, Any] | None, direction: str,
                              walk: tuple, *, first: list[Any] | None = None) -> tuple[list[Any], dict[str, Any] | None]:
        """The page of a node too wide to hold: its children read in windows of the children index of the sort, as the flat listing reads a connector. ``first``: the first
        window, already read (``_kh_browse_once``)."""
        need, kept, boundary, scanned = limit + 1, [], after, 0
        window, t0 = _first_window(limit), time.monotonic()
        transaction = walk[3]
        while True:
            q = kgl.Params(list(p.values))
            q.values[2] = window
            if first is not None:
                got, first = first, None
            else:
                branches = kgl.after(sort_field, order, direction, boundary, q) if boundary is not None else None
                sql = kgl.page_sql(sort_field, order, direction, where, branches, None, kgl.browse_scopes(links))
                got = await self._kq_page(sql, tuple(q.values), transaction)
            listed, n = await self._kh_listed(got, *walk, want=need - len(kept))
            kept += listed[:need - len(kept)]
            if len(kept) < need and n < len(got):      # the walks stopped before a placeholder: resume there (where the window began, if they decided none of it)
                return kept, _edge(got[n - 1], sort_field) if n else boundary
            if len(got) < window or len(kept) >= need:
                return kept, None
            scanned += len(got)
            boundary = _edge(got[-1], sort_field)
            if scanned >= MAX_SCANNED or time.monotonic() - t0 > BUDGET_S:
                return kept, boundary
            window = min(WINDOW_MAX, window * 8)

    async def _kh_browse_total(self, p: kgl.Params, where: str, links: str | None, sets: dict[str, Any] | None, gset: KhGrants, walk: tuple, cap: int | None,
                               pre: tuple[list[Any], list[dict[str, Any]]] | None = None) -> tuple[int, dict[str, int], bool]:
        """The total of a node too wide to hold, as the flat listing's: for a connector kg serves, the children its classes admit counted where they are (up to ``cap``) and the few it does
        not decide asked of the check; otherwise (or with too many undecided) the listed ones among the first COUNT_SCAN children, a lower bound when there were more (or when the
        request's budget left a placeholder undecided). A sidebar's records are counted by the classes of their children, and those that leave one open by its arrow (UNDECIDED_MAX of them).
        An exact total (no ``cap``) asks the check about COUNT_CAP children instead of either."""
        transaction, side = walk[3], walk[6] is not None
        few, scan = (COUNT_CAP, COUNT_CAP) if cap is None else (UNDECIDED_MAX if CAP_TOTALS.get() else UNDECIDED_INLINE, COUNT_SCAN)
        if side and sets is not None and sets["known"] is not None:
            sets = await self._kq(lambda tx: cover_rows(tx, walk[2], sets, None), transaction)
        if sets is not None and not (side and walk[0] is not None):      # (a group that hides its children: each record's arrow is read)
            if pre is None or UNDECIDED_MAX < len(pre[0]) <= few:      # (one read of every child stops at UNDECIDED_MAX of them: ``_kh_browse_once``)
                pre = None
                u = kgl.Params(list(p.values))
                u.values[2] = few + 1
                sql = (kgl.browse_undecided_probe_sql(where, u.add(sets["app_sk"]), links, u.add(sorted(sets["unvouched"])) if links else None) if _probed(sets) else
                       kgl.browse_undecided_sql(where, u.add(sorted(sets["unvouched"])), u.add(sets["app_sk"]), links,
                                                None if sets["known"] is None else u.add(sorted(sets["known"]))))
                left = await self._kq_page(sql, tuple(u.values), transaction)
            else:
                left = pre[0]
            if gset.stale:      # nor do the classes decide the children whose changes wait
                w = kgl.Params(list(p.values))
                w.values[2] = few + 1
                more = await self._kq_page(kgl.browse_among_sql(where, links, w.add(sorted(gset.stale))), tuple(w.values), transaction)
                left = list({r["sk"]: r for r in (*left, *more)}.values())
            if len(left) <= few:
                c = kgl.Params(list(p.values))
                c.values[2] = cap and cap + 1
                by = (c.add(sorted(sets["plain"])), c.add(sorted(sets["own"])), c.add(sorted(gset.own)), c.add(sorted(sets["unvouched"])), c.add(sets["app_sk"]), links)
                asked = c.add(sorted(r["sk"] for r in left))
                sql = kgl.as_sets(kgl.browse_count_sql(where + (kgl.CONTAINER if side else ""), *by, by_sk=gset.by_sk, left=asked), c.values)
                more = False
                try:
                    with ends_in(COUNT_QUICK_S) if cap and cap > COUNT_CAP else contextlib.nullcontext():
                        rows = pre[1] if pre is not None else await self._kh_counted(sql, c, transaction)
                except TooLong:      # the page's rows do not wait for it
                    cap, c.values[2] = COUNT_CAP, COUNT_CAP + 1
                    rows = await self._kq_page(sql, tuple(c.values), transaction)
                if side:
                    sql = kgl.browse_lit_sql(where, *by, by_sk=gset.by_sk, left=asked, stale=c.add(sorted(gset.stale or ())), most=c.add(UNDECIDED_MAX + 1))
                    met, lit, rest = (await self._kq_page(kgl.as_sets(sql, c.values), tuple(c.values), transaction))[0]
                    rows, more = [*rows, {"kind": 3, "folder": False, "n": lit}], len(rest) > UNDECIDED_MAX or bool(cap and met > cap)      # (records past the cap were not looked at)
                    left = [*left, *await self._kq(lambda tx: tx.fetch(kgl.BROWSE_UP, walk[2], rest[:UNDECIDED_MAX]), transaction)]
                counts, capped = capped_counts(rows, cap)
                if cap and len(left) > COUNT_SCAN and not CAP_TOTALS.get():      # the page's rows do not wait for the check of so many either: at least what the classes admit
                    return sum(counts.values()), counts, True
                listed, n = await self._kh_listed(left, *walk)
                for k, v in self._kh_counts(listed).items():
                    counts[k] += v
                return sum(counts.values()), counts, capped or more or n < len(left)
        c = kgl.Params(list(p.values))
        c.values[2] = scan + 1
        first = await self._kq_page(kgl.children_sql(where, links), tuple(c.values), transaction)
        counted, n = await self._kh_listed(first[:scan], *walk)
        return len(counted), self._kh_counts(counted), len(first) > scan or n < len(first[:scan])


    @staticmethod
    async def _kh_browse_trail(tx: Tx, org: str, start: Any) -> tuple[dict[int, tuple[str, str]], list[tuple[int, int]], dict[int, list[int]], dict[tuple[str, str], dict], dict[int, Any]]:  # noqa: ANN401
        """What the breadcrumbs are made of: the start, its ancestors by the hierarchy and its own groups (and theirs), as their keys, hierarchy edges, own groups, documents and
        kg rows (for the access check)."""
        rows: dict[int, Any] = {}
        edges: list[tuple[int, int]] = []
        groups: dict[int, list[int]] = {}
        frontier = {start["sk"]}
        seen = set(frontier)
        for level in range(50):
            if not frontier:
                break
            nxt: set[int] = set()
            for r in [start] if level == 0 else await tx.fetch(kgl.BROWSE_UP, org, sorted(frontier)):      # the start's row is in hand
                rows[r["sk"]] = r
                if r["parent_sk"]:
                    edges.append((r["parent_sk"], r["sk"]))
                    nxt.add(r["parent_sk"])
                if r["group_sk"]:
                    groups.setdefault(r["sk"], []).append(r["group_sk"])
                    nxt.add(r["group_sk"])
            for r in await tx.fetch(LINKS, org, sorted(frontier)):
                if r["kind"] == 1:
                    edges.append((r["parent_sk"], r["child_sk"]))
                else:
                    groups.setdefault(r["child_sk"], []).append(r["parent_sk"])
                nxt.add(r["parent_sk"])
            frontier = nxt - seen
            seen |= frontier
        known = {r["sk"]: (CODE_COLL[r["coll"]], r["id"]) for r in await tx.fetch(KEYS, org, sorted(seen))}
        pairs = sorted(set(known.values()))
        docs = {(r["coll"], r["id"]): _doc(r["doc"]) for r in await tx.fetch(DOCS, org, [c for c, _ in pairs], [i for _, i in pairs])}
        return known, edges, groups, docs, rows

    @staticmethod
    def _kh_browse_scope(app_id: str, app_doc: dict, start_sk: int, trail: tuple, opened: set[str], gated: set[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """The breadcrumb nodes and edges of the trail; an ancestor is admitted when the access check opened it, an App when it is the browsed connector or one the viewer is gated
        to (another App the trail reaches is never named)."""
        known, sk_edges, groups, docs, _ = trail
        ids = {sk: i for sk, (_, i) in known.items()}
        nodes = []
        for sk, (coll, node_id) in known.items():
            d = docs.get((coll, node_id)) or {}
            nodes.append({"id": node_id, "name": d.get("name") or d.get("recordName") or d.get("groupName"), "nodeType": _node_type(coll, d),
                          "subType": d.get("type") if coll == "apps" else d.get("groupType") if coll == "recordGroups" else d.get("recordType"), "isInternal": bool(d.get("isInternal")),
                          "admitted": sk == start_sk or (node_id in opened if coll != "apps" else node_id == app_id or node_id in gated), "ownGroups": [ids[g] for g in groups.get(sk, []) if g in ids]})
        if not any(n["id"] == app_id for n in nodes):
            nodes.append({"id": app_id, "name": app_doc.get("name"), "nodeType": "app", "subType": app_doc.get("type"), "isInternal": False, "admitted": True, "ownGroups": []})
        edges = [{"parentId": ids[a], "childId": ids[b], "lists": True} for a, b in sorted(set(sk_edges)) if a in ids and b in ids]
        return nodes, edges

    def _kh_judged_by_class(self, access: dict[str, Any], transaction: str | None) -> bool:
        """Whether kg's classes may decide the nodes the root of an App asks about, read by their keys: where the page's own check would decide them so."""
        return (bool(getattr(self._txns.get(transaction), "snapshot", False)) and kg_read.enabled() and current_or_system().kind != "system"
                and not access.get("probe"))

    async def _kh_open_groups(self, org: str, org_id: str, app_id: str, top: TopGrants, access: dict[str, Any], transaction: str | None) -> tuple[set[int], bool | None]:
        """Of the record groups the grants ``top`` are in, the ones the viewer may open: a chain-top in one is listed there, not under the App; and what :func:`grant_marks.seen`
        said of this browse (None: not asked). kg's classes decide the groups they can, by their keys (as :meth:`_kh_root_tops` judges the other parents), and what kg holds of a
        group is what the check reads of its document (deleted, at the source too; of the organisation), but for one with the ``alien`` mark, which is also that of a group
        that carries access only: that one and the undecided ones are asked of the check by id, as the chain-top walk asks of every one. An open group only takes rows off
        the App's list."""
        got = None
        again: bool | None = None

        async def read(tx: Tx) -> tuple[grant_marks.RootFacts, grant_marks.Judged] | None:
            nonlocal again
            head_row = await tx.fetchrow(ROOT_APP, org, app_id)
            if head_row["sk"] is None:
                return None
            again = grant_marks.seen(org, head_row["epoch"])

            async def by_facts(t: Tx) -> tuple[grant_marks.RootFacts, grant_marks.Judged]:
                facts, _ = await grant_marks.root_facts(t, org, head_row["sk"], head_row["epoch"], [], top.groups, again=again)
                return facts, await grant_marks.decide_sks(t, org, facts.judges, sorted(top.groups), access, classes=facts.classes, held=top.granted, app_id=app_id)
            answer = None
            try:
                answer = await kg_read.in_savepoint(tx, by_facts)
            except Exception as e:      # as the check's own kg read: a slow or failed read leaves every group to the check
                error_class.log_failure(self.logger, "graph.provider.step_failed", e, include_error_text=False, level=logging.WARNING, op="_kh_open_groups", step="root_groups")
            return answer
        if top.groups and not top.waits and self._kh_judged_by_class(access, transaction):
            got = await self._kq(read, transaction)
        opened: set[int] = set()
        if got is None:
            asked = {r["sk"]: r["id"] for r in await self._kq(lambda tx: tx.fetch(KEYS, org, sorted(top.groups)), transaction)} if top.groups else {}
        else:
            facts, judged = got
            known = {s: f for s in top.groups if (f := facts.judges.get(s)) is not None}
            opened = {s for s in judged.admit if not known[s].alien}
            asked = {s: f.id for s, f in known.items() if s not in opened and s not in judged.deny}
            if decided := {known[s].id for s in opened | judged.deny}:      # a share of kg's answers is repeated by the walk (kg.net)
                net.maybe_sample(lambda fn: self._db.run(fn, isolation="repeatable_read"), self._db, org, decided, access)
        admitted = (await self.check_access("", org_id, node_ids=set(asked.values()), access=access, transaction=transaction)).node_ids if asked else frozenset()
        return opened | {s for s, i in asked.items() if i in admitted}, again

    async def _kh_root_tops(self, org: str, org_id: str, app_id: str, top: TopGrants, groups: set[int], access: dict[str, Any], transaction: str | None, *,
                            opened: set[int] = frozenset(), again: bool | None = None) -> list[int]:
        """The sks of the viewer's chain-tops placed under the App, for a connector kg serves: what ``GraphDBProvider._kh_v3_chain_tops`` places there from the grants ``top``
        of the record groups ``groups`` (and of no known group), by its rule (``kh_chain_tops.place_chain_tops``) and the same access check of the same parents and own groups
        (``judges``). The walk reads each grant's row, links and keys in Python, twice; here a grant whose node_parent mark is set has its judges on the grant (that parent and
        its group), and the others' come from one statement over their rows (``grant_marks.ROOT_CHAIN``). So a root whose viewer holds 20,000 files shared alone reads their grants,
        the few parents and groups they share, and asks the check about those, then the keys of the marked grants it lists (only when the grants are ids: kg-key grants are
        matched by their keys). The record groups of ``top`` were asked already
        (``_kh_open_groups``, in the same snapshot): ``opened`` are the ones the viewer may open, and they are not asked again; ``again``: what it was told of this browse."""
        parent_of = top.parents
        # a grant of a group with its node_parent mark is judged by that parent and its group (``fast``); every other one, and those of no group, by its row (``slow``)
        fast = [(g, gs) for g, gs in (top.by_group or {}).items() if g is not None and g in groups]
        slow = sorted([*(top.by_group or {}).get(None, ()), *(sk for _, gs in fast for sk in gs if sk not in parent_of)])
        parents = {parent_of[sk] for _, gs in fast for sk in gs if sk in parent_of}
        fast_groups = {g for g, gs in fast if any(sk in parent_of for sk in gs)}
        if not slow and not fast_groups:
            return []

        # the judges are decided where the page's own check would decide them, by kg's classes, read by their sks; any other answer is the check's, by id, as before
        by_class = self._kh_judged_by_class(access, transaction)
        fast_refs = parents | fast_groups

        async def by_facts(tx: Tx, app_sk: int, epoch: int) -> tuple:
            """The judging from the connector's root facts at the unit's epoch (``grant_marks.root_facts``: kept by this process, or read) and the per-request reads over them."""
            facts, refs = await grant_marks.root_facts(tx, org, app_sk, epoch, slow, fast_refs, again=again)
            by_judges: dict[tuple[int, ...], tuple[list[int], list[str]]] = {}
            for sk in slow:
                if (c := facts.chains[sk]) is not None:
                    got = by_judges.setdefault(c[0], ([], []))
                    got[0].append(sk)
                    got[1].append(c[1])
            # the judges' classes from their kept index, as the page's listing judges its rows: only the clauses the viewer's grants meet are tested
            judged = await grant_marks.decide_sks(tx, org, facts.judges, sorted(refs - top.groups - {app_sk}), access, classes=facts.classes, held=top.granted, app_id=app_id)
            known = {s: f for s in refs if (f := facts.judges.get(s)) is not None}
            aliens = {s for s, f in known.items() if f.coll == 2 and f.alien}
            return [(list(j), sks, ids) for j, (sks, ids) in by_judges.items()], {s: f.id for s, f in known.items()}, {s: f.coll for s, f in known.items()}, aliens, judged

        async def by_keys(tx: Tx, app_sk: int | None) -> tuple:
            """Every judge's key, for the access check to decide them all by id."""
            async with seeks(tx):
                rows = [(r["judges"], r["sks"], r["ids"]) for r in await tx.fetch(grant_marks.ROOT_CHAIN, org, slow, app_sk)] if slow else []
            refs = {s for r in rows for s in r[0]} | fast_refs
            k = {"sks": [], "colls": [], "ids": []}
            if refs:
                async with seeks(tx):
                    k = await tx.fetchrow(kgl.KEYS_OF, org, sorted(refs))
            keys, colls = dict(zip(k["sks"], k["ids"], strict=True)), dict(zip(k["sks"], k["colls"], strict=True))
            held = [s for s in refs if colls.get(s) == 2]      # a group that carries access only is no parent
            aliens = {r["sk"] for r in await tx.fetch(kgl.CHAIN_BY_SK, org, held) if r["alien"]} if held else set()
            return rows, keys, colls, aliens, None

        async def read(tx: Tx) -> tuple[int, list[Any], dict[int, str], dict[int, int], set[int], set[int], grant_marks.Judged | None]:
            got = None
            if by_class:
                head_row = await tx.fetchrow(ROOT_APP, org, app_id)
                app_sk = head_row["sk"]
                if app_sk is not None:
                    try:
                        got = await kg_read.in_savepoint(tx, lambda t: by_facts(t, app_sk, head_row["epoch"]))
                    except Exception as e:      # as the check's own kg read: a slow or failed read leaves every judge to the check
                        error_class.log_failure(self.logger, "graph.provider.step_failed", e, include_error_text=False, level=logging.WARNING, op="_kh_root_tops", step="root_judges")
            else:
                app_sk = await tx.fetchval(kgl.APP_KEY, org, app_id)
            rows, keys, colls, aliens, judged = got or await by_keys(tx, app_sk)
            # a row a group hides is not listed: each grant that could be listed is decided by its own ancestors, never from a set of the connector's hidden rows
            hider = app_sk if app_sk is not None and await tx.fetchval(kgl.HIDES, org, app_sk) else None
            hidden = await hidden_among(tx, org, hider, [*slow, *(sk for _, gs in fast for sk in gs)])
            return app_sk, rows, keys, colls, aliens, hidden, judged
        app_sk, rows, keys, colls, aliens, hidden, judged = await self._kq(read, transaction)
        # a marked grant's judges, as ``_chain_nodes`` gives them: its parent unless that is a group that carries access only, and its group; decided once per parent and group
        by_parent = {p for p in parents if p in keys and p not in aliens}
        by_group = {g for g in fast_groups if colls.get(g) == 2}
        asked = {s: keys[s] for s in ({s for judges, _, _ in rows for s in judges} | by_parent | by_group) - top.groups - {app_sk} if s in keys}
        by_kg: set[int] = set()
        if judged is not None:
            # what kg admitted is read from the documents as the check reads them (access.admitted_rows), and a share of kg's answers is repeated by the walk (kg.net)
            mine = {s: i for s, i in asked.items() if s in judged.admit}
            if mine:
                shaped = await self._kq(lambda tx: access_sql.admitted_rows(tx, org, sorted(mine.values())), transaction)
                by_kg = {s for s, i in mine.items() if i in {r["id"] for r in shaped}}
            decided = {i for s, i in asked.items() if s in judged.admit or s in judged.deny}
            if decided:
                net.maybe_sample(lambda fn: self._db.run(fn, isolation="repeatable_read"), self._db, org, decided, access)
            asked = {s: i for s, i in asked.items() if s not in judged.admit and s not in judged.deny}
        admitted = (await self.check_access("", org_id, node_ids=set(asked.values()), access=access, transaction=transaction)).node_ids if asked else frozenset()
        opens = by_kg | {s for s, i in asked.items() if i in admitted} | (top.groups & opened) | {app_sk}      # a direct child of the App is listed by the walk from it
        # rows with a parent or an own group the viewer may open are listed there; the rest of the granted ones under the App (``TopGrants.has``: kg keys, or ids)
        own, by_sk = top.granted.own, top.granted.by_sk
        out = [sk for judges, sks, ids in rows if opens.isdisjoint(judges) for sk, i in zip(sks, ids, strict=True) if (sk if by_sk else i) in own and sk not in hidden]
        shut_parents, shut_groups = by_parent & opens, by_group & opens
        listed = [sk for g, gs in fast if g not in shut_groups for sk in gs if sk in parent_of and parent_of[sk] not in shut_parents and sk not in hidden]
        if by_sk:
            out += [sk for sk in listed if sk in own]
        elif listed:      # the grants are ids: the keys of the marked grants left to list, in the page's snapshot (a key's id never changes)
            async def ids_of(tx: Tx) -> Any:  # noqa: ANN401
                async with seeks(tx):
                    return await tx.fetchrow(kgl.KEYS_OF, org, sorted(listed))
            k = await self._kq(ids_of, transaction)
            out += [sk for sk, i in zip(k["sks"], k["ids"], strict=True) if i in own]
        return sorted(out)

    # The chain-top walk (``GraphDBProvider._kh_v3_chain_tops``) reads these three; the rule that places what they return is the one every store shares.
    async def _kh_v3_chain_top_groups(self, app_id: str, org_id: str, granted_ids: list[str], only_group: str | None, transaction: str | None) -> list[dict[str, Any]]:
        org = current_org_id()
        if org_id != org or not granted_ids:
            return []

        async def read(tx: Tx) -> list[dict[str, Any]]:
            app = await tx.fetchval(APP_DOC, org, app_id)
            if app is None or not chain_tops_apply(_doc(app)):
                return []
            rows = await tx.fetch(grant_marks.CHAIN_GRANTED if kg_read.enabled() and await kg_read.serves(tx, org, app_id) else kgl.CHAIN_GRANTED, org, sorted(set(granted_ids)), app_id)
            nodes = await _chain_nodes(tx, org, rows)
            by: dict[tuple[str, ...], list[str]] = {}
            for n in nodes.values():
                own = tuple(g for g, _ in n["own"])
                if only_group is None or (n["kind"] == 3 and (only_group in own if only_group != ANY_GROUP else bool(own))):
                    by.setdefault(own, []).append(n["id"])
            return [{"ownGroups": list(g), "ids": ids} for g, ids in by.items()]
        return await self._kq(read, transaction)

    async def _kh_v3_chain_top_candidates(self, app_id: str, node_ids: list[str], transaction: str | None) -> list[dict[str, Any]]:
        org = current_org_id()

        async def read(tx: Tx) -> list[dict[str, Any]]:
            nodes = await _chain_nodes(tx, org, await tx.fetch(kgl.CHAIN_ROWS, org, sorted(set(node_ids))))
            return [{"id": n["id"], "handle": n["id"], "sk": n["sk"], "parents": n["parents"], "ownGroups": [{"id": g, "deleted": d} for g, d in n["own"]]} for n in nodes.values()]
        return await self._kq(read, transaction) if node_ids else []

    async def _kh_v3_chain_top_hidden(self, app_id: str, node_ids: list[str], transaction: str | None) -> set[str]:
        org = current_org_id()

        async def read(tx: Tx) -> set[str]:
            app_sk = await tx.fetchval(kgl.APP_KEY, org, app_id)
            if app_sk is None:
                return set(node_ids)
            if not await tx.fetchval(kgl.HIDES, org, app_sk):
                return set()
            rows = await tx.fetch(kgl.CHAIN_ROWS, org, sorted(set(node_ids)))
            hidden = await hidden_among(tx, org, app_sk, [r["sk"] for r in rows])      # each by its own ancestors
            return {r["id"] for r in rows if r["sk"] in hidden}
        return await self._kq(read, transaction)


async def _chain_nodes(tx: Tx, org: str, rows: list[Any]) -> dict[int, dict[str, Any]]:
    """Rows of kg.records (``sk, id, kind, parent_sk, group_sk``) with their hierarchy parents (ids, the App included) and their own groups (``(id, deleted)``): a record's
    groups (its group and its group links), a group's parent groups."""
    if not rows:
        return {}
    links = await tx.fetch(LINKS, org, [r["sk"] for r in rows])
    hier = {r["sk"]: [s for s in [r["parent_sk"]] if s is not None] for r in rows}
    groups = {r["sk"]: [s for s in [r["group_sk"]] if s is not None] for r in rows}
    for lk in links:
        (hier if lk["kind"] == 1 else groups)[lk["child_sk"]].append(lk["parent_sk"])
    refs = sorted({s for d in (hier, groups) for v in d.values() for s in v})
    keys = {r["sk"]: (r["coll"], r["id"]) for r in await tx.fetch(KEYS, org, refs)} if refs else {}
    group_rows = await tx.fetch(kgl.CHAIN_BY_SK, org, [s for s in refs if keys.get(s, (0,))[0] == 2]) if refs else []
    deleted = {r["sk"]: r["deleted"] for r in group_rows}
    unlisted = {r["sk"] for r in group_rows if r["alien"]}      # a group that carries access only is no parent a browse opens
    out = {}
    for r in rows:
        own = hier[r["sk"]] if r["kind"] == 2 else groups[r["sk"]]
        out[r["sk"]] = {"sk": r["sk"], "id": r["id"], "kind": r["kind"], "parents": [keys[s][1] for s in hier[r["sk"]] if s in keys and s not in unlisted],
                        "own": [(keys[s][1], bool(deleted.get(s))) for s in dict.fromkeys(own) if s in keys and keys[s][0] == 2 and s != r["sk"]]}
    return out


def _probed(sets: dict[str, Any]) -> bool:
    """Whether a wide node's undecided children can be found by index (``kgl.browse_undecided_probe_sql``): no class is unvouched and every class of the connector was read, or
    every one of its children's."""
    return not sets["unvouched"] and (sets["known"] is None or sets.get("covers", False))


def _first_window(limit: int) -> int:
    """The rows a wide node's first window reads: four pages' worth, at least 100."""
    return min(WINDOW_MAX, max((limit + 1) * 4, 100))


def _edge_row(edge: dict[str, Any], sort_field: str) -> dict[str, Any]:
    """A keyset position (``_edge``) as a row :meth:`KhBrowseMixin._kh_order` compares: the sort column as kg orders it, and the id."""
    _, order_col = kgl.SORTS[sort_field]
    bk = edge.get("sortKey")
    return {order_col: None if int(edge["nullRank"]) == 1 else (bk.encode("utf-16-be", "surrogatepass") if sort_field == "name" and isinstance(bk, str) else bk), "id": str(edge["id"])}


def _edge(row: Any, sort_field: str) -> dict[str, Any]:  # noqa: ANN401
    """The keyset position of a row: where a page that stops after it resumes."""
    value_col, order_col = kgl.SORTS[sort_field]
    return {"nullRank": 1 if row[order_col] is None else 0, "sortKey": row[value_col], "id": row["id"]}
