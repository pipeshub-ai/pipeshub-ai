"""What a fresh projection of an organisation's graph holds, for comparing with what the incremental projection (flush, drain) left.

The graph of ``org`` is copied into a new organisation through the provider (every id and document naming the organisation is renamed), projected whole there, and read back with
``held``; ``same`` then compares the two with the organisation's own node called the same.
"""
from __future__ import annotations

import json
import re

from app.services.graph_db.postgres.kg import drainer
from app.services.graph_db.postgres.kg.locks import lock_apps
from app.services.graph_db.postgres.kg.model import CODE_COLL
from app.services.graph_db.postgres.kg.verify import verify_app, verify_principals

from .pg_support import new_org
from .test_kg_derivation import ctx, held
from .test_kg_projection import run, same


async def graph_rows(p, org: str) -> tuple[list, list]:
    async def go(tx) -> tuple[list, list]:
        ns = await tx.fetch("SELECT coll, id, doc FROM graph.nodes WHERE org_id = $1 ORDER BY coll, id", org)
        es = await tx.fetch("SELECT coll, from_coll, from_id, to_coll, to_id, doc FROM graph.edges WHERE org_id = $1 ORDER BY coll, from_id, to_id", org)
        return list(ns), list(es)
    with ctx(org):
        return await p._q(go, None)


def _doc(raw: object) -> dict:
    return json.loads(raw) if isinstance(raw, str) else dict(raw)  # type: ignore[arg-type]


async def fresh(p, org: str) -> tuple[dict, str]:
    """(what a whole projection of the graph holds, the organisation it was projected in)."""
    nodes, edges = await graph_rows(p, org)
    other = new_org()

    def ren(text: str) -> str:
        return text.replace(org, other)
    by_coll: dict[str, list[dict]] = {}
    for r in nodes:
        doc = json.loads(ren(json.dumps(_doc(r["doc"]))))
        by_coll.setdefault(r["coll"], []).append({**doc, "_key": ren(r["id"])})
    with ctx(other):
        for coll, docs in by_coll.items():
            await p.batch_upsert_nodes(docs, coll)
        by_edge: dict[str, list[dict]] = {}
        for e in edges:
            by_edge.setdefault(e["coll"], []).append({**json.loads(ren(json.dumps(_doc(e["doc"])))), "from_id": ren(e["from_id"]), "from_collection": e["from_coll"],
                                                     "to_id": ren(e["to_id"]), "to_collection": e["to_coll"]})
        for coll, docs in by_edge.items():
            await p.batch_create_edges(docs, coll)
    keys = {(r["coll"], ren(r["id"])) for r in nodes}
    await run(p, other, keys)
    return await held(p, other), other


async def differences(p, org: str) -> bool:
    """True when what is held for ``org`` is not what a whole projection of its graph holds."""
    want, other = await fresh(p, org)
    return not same(await held(p, org), org, want, other)


async def fresh_with_stamps(p, org: str) -> tuple[str, dict]:
    """(the organisation a whole projection of the graph was made in, its stamps by node id)."""
    from .test_kg_stamps import held_stamps
    _, other = await fresh(p, org)
    return other, await held_stamps(p, other)


async def difference_lines(p, org: str) -> list[str]:
    """Each row in which kg and a whole projection of the graph differ: its kind, the ids it names and both values (the organisation's own node is called ORG)."""
    want, other = await fresh(p, org)
    got = await held(p, org)

    def rows(h: dict, own: str) -> dict:
        def ren(k: object) -> object:
            return tuple("ORG" if x == own else x for x in k) if isinstance(k, tuple) else "ORG" if k == own else k
        return {(kind, ren(k)): h[kind][k] if isinstance(h[kind], dict) else "a link" for kind in ("records", "links", "grants", "closure") for k in h[kind]}
    w, g = rows(want, other), rows(got, org)
    return [f"{kind} {k}: the graph gives {w.get((kind, k), 'no row')}, kg holds {g.get((kind, k), 'no row')}"
            for kind, k in sorted(w.keys() | g.keys(), key=repr) if w.get((kind, k)) != g.get((kind, k))]


async def verify_as_read(db, org: str, app_id: str) -> list[str]:
    """What a verify of the connector finds, and whether readers answered from kg for it at that moment (``drainer.serves``, what every access answer asks). The state is read in the
    verify's unit, under the lock every projection and every change of that state takes, so the two belong together."""
    async def go(tx) -> tuple:
        await lock_apps(tx, org, {app_id}, org_wide=False)
        res = await verify_app(tx, org, app_id) + await verify_principals(tx, org)
        state = await tx.fetchrow("""SELECT s.mode, s.code_epoch FROM kg.projection_state s JOIN kg.node_keys k ON k.org_id = s.org_id AND k.sk = s.app_sk
            WHERE s.org_id = $1 AND k.coll = 1 AND k.id = $2""", org, app_id)
        on = await drainer.serves(tx, org, app_id)
        names = {r["sk"]: f"{CODE_COLL[r['coll']]}/{r['id']}" for r in await tx.fetch("SELECT sk, coll, id FROM kg.node_keys WHERE org_id = $1", org)}
        return res, state, on, names
    with ctx(org):
        res, state, on, names = await db.run(go, write=True)      # as the backfill's own verify: the lock is taken in a write unit
    if res.ok:
        return []
    mode = f"mode {state['mode']}, epoch {state['code_epoch']}" if state else "no state"
    head = (f"{app_id}: a row can be read with a wrong value while its connector is ON the readers ({mode})" if on
            else f"{app_id}: kg differs from the graph while its connector is off the readers ({mode})")

    def line(kind: str, text: str) -> str:
        keys = {int(n) for n in re.findall(r"\d+", text)} & names.keys()
        return f"  {kind} {text} [{', '.join(f'{k} = {names[k]}' for k in sorted(keys))}]"
    return [f"{head}: {res.summary()}", *(line(kind, t) for kind in ("missing", "extra", "changed") for t in getattr(res, kind)[:10])]
