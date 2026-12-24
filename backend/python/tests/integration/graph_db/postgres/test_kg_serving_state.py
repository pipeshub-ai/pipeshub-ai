"""Whether kg serves a connector, read in one statement: the same answer as the reads it replaced, for every state the answer depends on."""
from __future__ import annotations

import pytest

from app.services.graph_db.postgres.kg import drainer
from app.services.graph_db.postgres.kg.model import CODE_EPOCH
from tests.support import plan_gate

from .pg_support import new_org, statements
from .test_kg_derivation import ctx, edge
from .test_kg_read import _admin, flip
from .test_kh_listing_flat import prov

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


async def _reference_current(tx, org: str, app_ids: list[str]) -> set[str]:
    """``drainer.current_apps`` as it was read before, one statement per question: the reference the single statement must agree with."""
    states = {r["id"]: r["cross_app"] for r in await tx.fetch("""SELECT k.id, s.mode, s.cross_app FROM kg.projection_state s
        JOIN kg.node_keys k ON k.org_id = s.org_id AND k.sk = s.app_sk WHERE s.org_id = $1 AND k.coll = 1 AND k.id = ANY($2::text[])""", org, sorted(set(app_ids)))
        if r["mode"] in ("shadow", "enforce")}
    if not states:
        return set()
    hidden = {r["id"] for r in await tx.fetch("""SELECT DISTINCT k.id FROM kg.restamp_queue q JOIN kg.node_keys k ON k.org_id = q.org_id AND k.sk = q.app_sk
        WHERE q.org_id = $1 AND k.coll = 1 AND k.id = ANY($2::text[]) AND q.kind = 'app' AND q.fenced""", org, sorted(states))}
    states = {a: x for a, x in states.items() if a not in hidden}
    if not states:
        return set()
    if await tx.fetchval(r"SELECT EXISTS (SELECT 1 FROM kg.graph_changes WHERE org_id = $1 AND EXISTS (SELECT 1 FROM unnest(ends) AS e WHERE e IS NULL OR e !~ '^[1-8]:[\s\S]+$' OR length(e) > 258))", org):
        return set()
    pending = [r["app_id"] for r in await tx.fetch("SELECT DISTINCT app_id FROM kg.graph_changes WHERE org_id = $1", org)]
    if "" in pending:
        return set()
    states = {a: x for a, x in states.items() if a not in pending}
    if not pending or not states:
        return set(states)
    linked = {r["id"] for r in await tx.fetch("""SELECT k.id FROM kg.projection_state s JOIN kg.node_keys k ON k.org_id = s.org_id AND k.sk = s.app_sk
        WHERE s.org_id = $1 AND k.coll = 1 AND s.cross_app AND k.id = ANY($2::text[])""", org, pending)}
    known = {r["id"] for r in await tx.fetch("""SELECT k.id FROM kg.projection_state s JOIN kg.node_keys k ON k.org_id = s.org_id AND k.sk = s.app_sk
        WHERE s.org_id = $1 AND k.coll = 1 AND k.id = ANY($2::text[])""", org, pending)}
    if linked or not known >= set(pending):
        return set()
    return {a for a, cross in states.items() if not cross}


async def _reference_serving(tx, org: str, app_ids: list[str]) -> set[str]:
    current = await _reference_current(tx, org, app_ids)
    if not current:
        return set()
    rows = await tx.fetch("""SELECT k.id, s.mode, s.code_epoch, s.verified_at, (SELECT p.backfill_cursor FROM kg.projection_state p WHERE p.org_id = s.org_id AND p.app_sk = 0) AS principals
        FROM kg.projection_state s JOIN kg.node_keys k ON k.org_id = s.org_id AND k.sk = s.app_sk WHERE s.org_id = $1 AND k.coll = 1 AND k.id = ANY($2::text[])""", org, sorted(current))
    return {r["id"] for r in rows if r["mode"] == "enforce" and r["code_epoch"] == CODE_EPOCH and r["verified_at"] is not None and r["principals"] == "done"}


async def _two_connectors(pg_db) -> str:
    p, org = prov(pg_db), new_org()
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": a, "name": a, "type": "DRIVE", "orgId": org} for a in ("app1", "app2")], "apps")
        await p.batch_upsert_nodes([{"_key": f"r{a}", "recordName": "R", "connectorId": a, "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"} for a in ("app1", "app2")], "records")
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u@example.com"}], "users")
        await p.batch_create_edges([edge("u1", "users", a, "apps") for a in ("app1", "app2")], "userAppRelation")
    await flip(pg_db, org)
    return org


def _sk(app: str) -> str:
    return f"(SELECT sk FROM kg.node_keys WHERE org_id = $1 AND coll = 1 AND id = '{app}')"


STATES = {
    "served": [],
    "app1_shadow": [f"UPDATE kg.projection_state SET mode = 'shadow' WHERE org_id = $1 AND app_sk = {_sk('app1')}"],
    "app1_legacy": [f"UPDATE kg.projection_state SET mode = 'legacy' WHERE org_id = $1 AND app_sk = {_sk('app1')}"],
    "app1_fenced_app": [f"INSERT INTO kg.restamp_queue (org_id, id, app_sk, kind, reason, fenced, enqueued_ms) VALUES ($1, 1, {_sk('app1')}, 'app', 't', true, 0)"],
    "app1_rows_job": [f"INSERT INTO kg.restamp_queue (org_id, id, app_sk, kind, reason, fenced, enqueued_ms) VALUES ($1, 1, {_sk('app1')}, 'rows', 't', true, 0)"],
    "app1_unfenced_app": [f"INSERT INTO kg.restamp_queue (org_id, id, app_sk, kind, reason, fenced, enqueued_ms) VALUES ($1, 1, {_sk('app1')}, 'app', 't', false, 0)"],
    "poison": ["INSERT INTO kg.graph_changes (org_id, ends) VALUES ($1, ARRAY['nope'])"],
    "pending_org_wide": ["INSERT INTO kg.graph_changes (org_id, ends) VALUES ($1, ARRAY['3:x'])"],
    "pending_app1": ["INSERT INTO kg.graph_changes (org_id, app_id, ends) VALUES ($1, 'app1', ARRAY['3:x'])"],
    "pending_app1_cross": ["INSERT INTO kg.graph_changes (org_id, app_id, ends) VALUES ($1, 'app1', ARRAY['3:x'])",
                           f"UPDATE kg.projection_state SET cross_app = true WHERE org_id = $1 AND app_sk = {_sk('app1')}"],
    "app2_cross_pending_app1": ["INSERT INTO kg.graph_changes (org_id, app_id, ends) VALUES ($1, 'app1', ARRAY['3:x'])",
                                f"UPDATE kg.projection_state SET cross_app = true WHERE org_id = $1 AND app_sk = {_sk('app2')}"],
    "pending_both": ["INSERT INTO kg.graph_changes (org_id, app_id, ends) VALUES ($1, 'app2', ARRAY['3:x']), ($1, 'app1', ARRAY['3:x']), ($1, 'app1', ARRAY['3:y'])"],
    "pending_known_then_unknown": ["INSERT INTO kg.graph_changes (org_id, app_id, ends) VALUES ($1, 'app1', ARRAY['3:x']), ($1, 'appX', ARRAY['3:x'])"],
    "poison_of_app1": ["INSERT INTO kg.graph_changes (org_id, app_id, ends) VALUES ($1, 'app1', ARRAY['nope'])"],
    "pending_unknown": ["INSERT INTO kg.graph_changes (org_id, app_id, ends) VALUES ($1, 'appX', ARRAY['3:x'])"],
    "principals_not_done": ["UPDATE kg.projection_state SET backfill_cursor = 'u5' WHERE org_id = $1 AND app_sk = 0"],
    "app1_old_epoch": [f"UPDATE kg.projection_state SET code_epoch = code_epoch - 1 WHERE org_id = $1 AND app_sk = {_sk('app1')}"],
    "app1_unverified": [f"UPDATE kg.projection_state SET verified_at = NULL WHERE org_id = $1 AND app_sk = {_sk('app1')}"],
}


@pytest.mark.parametrize("name", list(STATES))
async def test_one_statement_answers_what_the_separate_reads_answered(pg_db, monkeypatch, name) -> None:
    org = await _two_connectors(pg_db)
    for sql in STATES[name]:
        await _admin(sql, org)
    asked = ["app1", "app2", "appX"]

    async def both(tx) -> tuple:
        return (await drainer.current_apps(tx, org, asked), await drainer._serving(tx, org, asked),
                await _reference_current(tx, org, asked), await _reference_serving(tx, org, asked))
    with ctx(org):
        current, serving, ref_current, ref_serving = await pg_db.run(both)
    assert (current, serving) == (ref_current, ref_serving), name
    if name == "served":
        assert serving == {"app1", "app2"}


async def test_kg_does_not_serve_a_connector_limited_to_its_creator_with_an_app_level_model_stored(pg_db) -> None:
    """Its stamps may have been compiled when that model opened every record; the live walk, which ignores it, answers instead."""
    org = await _two_connectors(pg_db)
    for fields in ('{"permissionModel": "APP_LEVEL", "accessLimit": "CREATOR"}', '{"permissionModel": "RECORD_LEVEL", "accessLimit": "CREATOR"}'):
        await _admin(f"UPDATE graph.nodes SET doc = (doc::jsonb || '{fields}')::json WHERE org_id = $1 AND coll = 'apps' AND id = 'app1'", org)
        await _admin("DELETE FROM kg.graph_changes WHERE org_id = $1", org)      # the change itself hides the connector until it is drained
        with ctx(org):
            serving = await pg_db.run(lambda tx: drainer.serving_apps(tx, org, ["app1", "app2"]))
        assert serving == ({"app2"} if "APP_LEVEL" in fields else {"app1", "app2"}), fields


@pytest.mark.parametrize("app", ["", "app1"])
async def test_a_long_log_is_not_read_row_by_row(pg_db, app) -> None:
    """Behind a large import the log holds millions of rows, and every page of the Knowledge Hub asks whether kg serves its connectors: the connectors the log waits on are
    found by index, and while a change of the whole org waits, nothing reads the rows themselves."""
    org = await _two_connectors(pg_db)
    await _admin("INSERT INTO kg.graph_changes (org_id, app_id, ends) SELECT $1, v.app, ARRAY['3:x' || i] FROM generate_series(1, 20000) i, (VALUES ('app1'), ('app2')) v(app)", org)
    if not app:
        await _admin("INSERT INTO kg.graph_changes (org_id, ends) VALUES ($1, ARRAY['3:x'])", org)

    async def explain(tx) -> str:
        return await tx.fetchval("EXPLAIN (ANALYZE, FORMAT JSON) " + drainer.STATE, org, ["app1", "app2"])
    with ctx(org):
        plan = await pg_db.run(explain)
        assert await pg_db.run(lambda tx: drainer.current_apps(tx, org, ["app1", "app2"])) == set()
    reads = [(n["Actual Rows"] + n.get("Rows Removed by Filter", 0)) * n["Actual Loops"] for n in plan_gate.scans(plan, "graph_changes")]
    whole = [r for r in reads if r > 10]
    assert reads and len(whole) == (1 if app else 0), reads      # one read of every row, for the unreadable ones, only when no change of the whole org waits


async def test_whether_kg_serves_the_connectors_is_one_statement(pg_db, monkeypatch) -> None:
    org = await _two_connectors(pg_db)

    async def ask(tx) -> set[str]:
        return await drainer.serving_apps(tx, org, ["app1", "app2"])
    with statements(monkeypatch) as seen, ctx(org):
        assert await pg_db.run(ask) == {"app1", "app2"}
    kg = {k: v for k, v in seen.items() if k.startswith("kg.")}
    assert kg == {"kg.serving_state": 1}, seen
