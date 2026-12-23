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
    from tests.permissions.layers import GraphCheckLayer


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


def _local(ns: Namespace, value: Any) -> Any:  # noqa: ANN401
    if isinstance(value, str):
        return ns.local(value)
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


def listing_gap(graph: dict[str, Any], record_id: str) -> bool:
    """A document the search listing does not enumerate on these harness worlds although ``check_access`` admits it: one
    whose cited copy is in a generated Collection app (the listing walks a Collection through the product's collection
    permission edges, which the generator does not write) or in no app at all (an upload attached to nothing). Rows never
    admit what the listing does not name; such a document is missing from search the same way (declared, not hidden)."""
    nodes = {n["id"]: n for n in graph["nodes"]}
    app = nodes.get(nodes[record_id]["props"].get("connectorId"))
    return app is None or app["kind"] != "App" or app["props"].get("type") == "KB"


async def store_conformance(provider: Any, layer: GraphCheckLayer, seeds: list[int], *, crowd: int = 60) -> dict[str, int]:  # noqa: ANN401
    """For each seed and viewer: the rows equal the oracle's documents (each the oracle's cited copy) apart from the
    declared listing gaps, never one more, and a twin with a hidden crowd answers the same, page by page. Returns how many
    documents were checked and how many were declared gaps."""
    stats = {"checked": 0, "gaps": 0}
    for seed in seeds:
        world = random_world(random.Random(seed))
        twins = {u: with_crowd(world, u, crowd) for u in world.users()}
        await layer.preload([world, *twins.values()])
        try:
            ns = await layer._ns(world)
            graph = layer.shape(enrich(compile_world(world, ns.prefix)))
            for user in world.users():
                tns = await layer._ns(twins[user])
                for body in store_bodies(ns):
                    pages = await store_ask(provider, ns, user, body)
                    rows = [r for p in pages for r in p["rows"]]
                    records = {n["id"]: n["props"] for n in graph["nodes"] if n["kind"] == "Record"}
                    got = {records[r["recordId"]]["virtualRecordId"]: r["recordId"] for r in rows}
                    docs = oracle_docs_in(graph, ns.id(user), ns.org, body)
                    want = {v: d["_key"] for v, d in docs.items()}
                    over = sorted(set(got) - set(want))
                    under = sorted(set(want) - set(got))
                    other = sorted(v for v in got if v in want and got[v] != want[v])
                    gaps = [v for v in under if listing_gap(graph, want[v])]
                    assert not over and not other and under == gaps, (
                        f"{layer.name} seed {seed} {user} {body}: over {over}, under {under} (declared gaps {gaps}), other copy {other}")
                    stats["gaps"] += len(gaps)
                    docs = {v: d for v, d in docs.items() if v not in gaps}
                    # values, order, groups and the filtered total, against the oracle's documents (not only twin against twin)
                    assert rows == expected_rows(graph, docs, body), f"{layer.name} seed {seed} {user} {body}: row values or order"
                    group_by = body.get("groupBy") or []
                    assert {tuple(g["key"][k] for k in group_by): g["count"] for g in pages[0]["groups"]} == dict(
                        group_counts(docs, group_by)), f"{layer.name} seed {seed} {user} {body}: groups"
                    assert pages[0]["total"] == len(docs)
                    stats["checked"] += len(docs)
                    twin_body = json.loads(json.dumps(body).replace(f'"{ns.prefix}-', f'"{tns.prefix}-'))
                    twin_pages = await store_ask(provider, tns, user, twin_body)
                    a, b = localized(ns, pages), localized(tns, twin_pages)
                    assert b == a, (
                        f"{layer.name} seed {seed} {user} {body}: the answer moved with records the viewer cannot open: "
                        f"{[(p.get('total'), p.get('groups'), [r['recordId'] for r in p['rows']]) for p in a]} != "
                        f"{[(p.get('total'), p.get('groups'), [r['recordId'] for r in p['rows']]) for p in b]}")
        finally:
            await layer.release([world, *twins.values()])
    return stats
