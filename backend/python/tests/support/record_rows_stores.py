"""Record rows on a real graph store: the oracle's documents and the hidden-crowd twins, through the store's own
listing and ``check_access``.

Worlds are the shared generator's, loaded with ``tests.permissions.layers`` (one id prefix per world) and the content
fields of ``record_rows_world.enrich_record``. ``org_app_links`` also writes the org→app link a real install has
(``ORG_APP_RELATION``), which a connector gate may read. A twin is the world plus records the viewer cannot
open under containers the viewer is granted; its answers must equal the world's, with ids read without their prefix.
"""

from __future__ import annotations

import base64
import json
import random
import time
from typing import TYPE_CHECKING, Any

from app.models.entities import record_page
from app.modules.record_rows.engine import RowsRequest, compute_rows, encode_cursor
from app.modules.record_rows.ext import NO_ROWS_EXT
from tests.permissions.gen.proptest import random_world
from tests.permissions.graph import Namespace, compile_world
from tests.permissions.layers import world_org
from tests.support.record_rows_checks import expected_rows, group_counts, oracle_docs_in
from tests.support.record_rows_world import (
    BASE_MS,
    DAY_MS,
    enrich,
    enrich_record,
    with_crowd,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from tests.permissions.layers import GraphCheckLayer
    from tests.permissions.model import World


def prepare_layer(layer: GraphCheckLayer, *, org_app_links: bool) -> None:
    """Store each world with the rows' content fields (and the org→app links when asked)."""
    load = layer._load

    async def loading(nodes: list[dict], edges: list[dict]) -> None:
        nodes = [{**n, "props": enrich_record(n["props"])} if n["kind"] == "Record" else n for n in nodes]
        if org_app_links:
            orgs = {n["id"] for n in nodes if n["kind"] == "Organization"}
            edges = [*edges, *({"type": "ORG_APP_RELATION", "from": n["props"]["orgId"], "to": n["id"], "props": {"createdAtTimestamp": 1}}
                               for n in nodes if n["kind"] == "App" and n["props"].get("orgId") in orgs)]
        await load(nodes, edges)

    layer._load = loading


async def store_ask(provider: Any, ns: Namespace, user: str, body: dict[str, Any]) -> list[dict[str, Any]]:  # noqa: ANN401
    """Every page of ``body`` for ``user``, as the route computes it."""
    pages: list[dict[str, Any]] = []
    cursor = None
    with world_org(ns):
        while True:
            req = RowsRequest.parse({**body, **({"cursor": cursor} if cursor else {})}, NO_ROWS_EXT)
            pages.append(await compute_rows(provider, NO_ROWS_EXT, req, org_id=ns.org, user_id=ns.id(user),
                                            config_service=None, deadline=time.monotonic() + 120))
            cursor = pages[-1]["nextCursor"]
            if not cursor:
                return pages
            assert len(pages) < 500


OWN_PAGE = record_page("")

# The viewer of a seed with the most hidden records has at least this many of the 60 asked for. ``with_crowd`` leaves out
# those the viewer could open: over 1,620 seeds the most was 60 nearly always and never below 7; single viewers have none.
HIDDEN_FLOOR = 5


def differing(a: list[dict[str, Any]], b: list[dict[str, Any]]) -> list[str]:
    """Where two localized answers differ: page, key and both values (row by row)."""
    out = [] if len(a) == len(b) else [f"{len(a)} pages != {len(b)} pages"]
    for i, (x, y) in enumerate(zip(a, b, strict=False)):
        for key in sorted({*x, *y}):
            left, right = x.get(key), y.get(key)
            if left == right:
                continue
            if key == "rows" and len(left) == len(right):
                out += [f"page {i} row {n} {k}: {r.get(k)!r} != {s.get(k)!r}"
                        for n, (r, s) in enumerate(zip(left, right, strict=True)) for k in sorted({*r, *s}) if r.get(k) != s.get(k)]
            else:
                out.append(f"page {i} {key}: {left!r} != {right!r}")
    return out


def _local(ns: Namespace, value: Any) -> Any:  # noqa: ANN401
    if isinstance(value, str):
        # A row's link may be the record's own page, which holds the id behind this head.
        head = OWN_PAGE if value.startswith(OWN_PAGE) else ""
        return head + ns.local(value[len(head):])
    if isinstance(value, list):
        return [_local(ns, v) for v in value]
    if isinstance(value, dict):
        return {k: _local(ns, v) for k, v in value.items()}
    return value


def localized(ns: Namespace, pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Pages without their clock and with every id read without the world's prefix (the cursor's too)."""
    out = []
    for page in pages:
        view = {k: v for k, v in page.items() if k != "asOf"}
        if view.get("nextCursor"):
            raw = view["nextCursor"]
            data = json.loads(base64.b64decode(raw + "=" * (-len(raw) % 4), altchars=b"-_"))
            view["nextCursor"] = encode_cursor(data["s"], data["k"], ns.local(data["id"]), desc=data["o"] == "desc")
        out.append(_local(ns, view))
    return out


def store_bodies(ns: Namespace) -> list[dict[str, Any]]:
    return [
        {"columns": ["recordName", "connector", "updatedAt", "mimeType"], "groupBy": ["connector", "mimeType"], "limit": 6},
        {"filters": {"apps": [ns.id("A")]}, "groupBy": ["month(updatedAt)"], "sort": {"column": "recordName", "order": "asc"},
         "limit": 4},
        # a date window and mime types: the filters read the fields the store returns for the cited copy
        {"filters": {"mimeTypes": ["application/pdf", "text/plain"], "updatedAfterMs": BASE_MS + 30 * DAY_MS},
         "columns": ["recordName", "mimeType", "updatedAt", "connector"], "groupBy": ["connector"], "limit": 5},
    ]


def seeded_world(seed: int) -> World:
    return random_world(random.Random(seed))


async def store_conformance(provider: Any, layer: Any, seeds: list[int], *, crowd: int = 60, ask: Any = store_ask,  # noqa: ANN401
                            draw: Callable[[int], World] = seeded_world) -> dict[str, int]:
    """For each seed and viewer: the rows equal the oracle's documents (each the oracle's cited copy), never one more and
    never one fewer, and a twin with a hidden crowd answers the same, page by page. A twin without a hidden record
    proves nothing and is not counted; every seed needs a viewer with ``HIDDEN_FLOOR`` of them. Returns how many documents
    were checked, and how many answers were held to a twin (``twins``; ``twins_with_rows``: those that had a row)."""
    stats = {"checked": 0, "twins": 0, "twins_with_rows": 0}
    for seed in seeds:
        world = draw(seed)
        twins = {u: with_crowd(world, u, crowd) for u in world.users()}
        hidden = {u: len(t.nodes) - len(world.nodes) for u, t in twins.items()}
        assert max(hidden.values()) >= HIDDEN_FLOOR, f"seed {seed}: too few hidden records to prove anything: {hidden}"
        await layer.preload([world, *twins.values()])
        try:
            ns = await layer._ns(world)
            graph = layer.shape(enrich(compile_world(world, ns.prefix)))
            for user in world.users():
                tns = await layer._ns(twins[user])
                for body in store_bodies(ns):
                    pages = await ask(provider, ns, user, body)
                    rows = [r for p in pages for r in p["rows"]]
                    records = {n["id"]: n["props"] for n in graph["nodes"] if n["kind"] == "Record"}
                    got = {records[r["recordId"]]["virtualRecordId"]: r["recordId"] for r in rows}
                    docs = oracle_docs_in(graph, ns.id(user), ns.org, body)
                    want = {v: d["_key"] for v, d in docs.items()}
                    over = sorted(set(got) - set(want))
                    under = sorted(set(want) - set(got))
                    other = sorted(v for v in got if v in want and got[v] != want[v])
                    assert not over and not under and not other, (
                        f"{layer.name} seed {seed} {user} {body}: over {over}, under {under}, other copy {other}")
                    # values, order, groups and the filtered total, against the oracle's documents (not only twin against twin)
                    assert rows == expected_rows(graph, docs, body), f"{layer.name} seed {seed} {user} {body}: row values or order"
                    group_by = body.get("groupBy") or []
                    assert {tuple(g["key"][k] for k in group_by): g["count"] for g in pages[0]["groups"]} == dict(
                        group_counts(docs, group_by)), f"{layer.name} seed {seed} {user} {body}: groups"
                    assert pages[0]["total"] == len(docs)
                    stats["checked"] += len(docs)
                    if not hidden[user]:
                        continue
                    stats["twins"] += 1
                    stats["twins_with_rows"] += bool(rows)
                    twin_body = json.loads(json.dumps(body).replace(f'"{ns.prefix}-', f'"{tns.prefix}-'))
                    twin_pages = await ask(provider, tns, user, twin_body)
                    a, b = localized(ns, pages), localized(tns, twin_pages)
                    assert b == a, (
                        f"{layer.name} seed {seed} {user} {body}: the answer moved with records the viewer cannot open: "
                        f"{differing(a, b)}")
        finally:
            await layer.release([world, *twins.values()])
    assert stats["checked"] and stats["twins_with_rows"], stats
    print(layer.name, stats)
    return stats
