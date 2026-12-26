"""The capture's early exit (kg_0039): an update of graph.nodes that changes no key and no document returns before it marks the unit.

- The change log gets the same rows from the capture with the exit as from kg_0026's capture, over generated updates: a document change, a
  write of ``rv`` alone, both in one statement, a no-op, a change of connector, a change of key, a file's type document.
- A unit that writes ``rv`` and then a document is still marked (kg.wrote), flushed and woken; a unit that writes ``rv`` alone is not.
"""
from __future__ import annotations

import json
import os
import random
import re
from pathlib import Path
from typing import Any

import asyncpg
import pytest

from app.services.graph_db.attr_rev import ResolvedValuesRow
from app.services.graph_db.postgres.kg import flush as kg_flush

from .pg_support import new_org
from .test_kg_derivation import ctx, prov

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]

KG_0026 = Path(__file__).resolve().parents[5] / "db" / "versions" / "kg" / "0026_kb_listing.sql"
CAPTURE_0026 = re.search(r"CREATE OR REPLACE FUNCTION kg\.log_graph_change\(\).*?END \$fn\$;", KG_0026.read_text(), re.S).group(0)
KEYS = [f"r{i}" for i in range(6)]
CASES = 40


def _record(org: str, connector: str = "c1", name: str = "R") -> str:
    return json.dumps({"orgId": org, "recordName": name, "connectorId": connector, "recordType": "FILE", "origin": "CONNECTOR"})


async def _world(con: asyncpg.Connection, org: str) -> None:
    rows = [(org, "apps", c, json.dumps({"orgId": org, "name": c, "type": "DRIVE"})) for c in ("c1", "c2")]
    rows += [(org, "records", k, _record(org)) for k in KEYS]
    rows += [(org, "files", "f1", json.dumps({"isFile": True, "sizeInBytes": 10}))]
    await con.executemany("INSERT INTO graph.nodes (org_id, coll, id, doc) VALUES ($1, $2, $3, $4::jsonb)", rows)
    await con.execute("INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id) VALUES ($1, 'isOfType', 'records', 'r0', 'files', 'f1')", org)
    await con.execute("DELETE FROM kg.graph_changes WHERE org_id = $1", org)


def _statements(seed: int, org: str) -> list[tuple[str, list[Any], bool]]:
    """One generated case: one or two UPDATE statements, each over some records, each record changed one way, and whether the statement
    can change only ``rv`` (then the unit must stay unmarked)."""
    rng = random.Random(seed)
    out = []
    for _ in range(rng.randint(1, 2)):
        picked = rng.sample(KEYS, rng.randint(1, len(KEYS)))
        sets = []
        for key in picked:
            kind = rng.choice(["rv", "rv", "name", "connector", "noop", "key", "rv_and_name"])
            rv = json.dumps({"rvHash": f"h{seed}{key}", "rvFence": 1})
            if kind == "rv":
                sets.append((key, key, None, rv))
            elif kind == "name":
                sets.append((key, key, _record(org, name=f"N{seed}"), None))
            elif kind == "rv_and_name":
                sets.append((key, key, _record(org, name=f"M{seed}"), rv))
            elif kind == "connector":
                sets.append((key, key, _record(org, connector="c2"), None))
            elif kind == "key":
                sets.append((key, f"{key}x{seed}", None, None))
            else:
                sets.append((key, key, None, None))
        rv_only = all(new_id == key and doc is None for key, new_id, doc, _ in sets)
        out.append(("UPDATE graph.nodes n SET id = s.new_id, doc = COALESCE(s.doc::jsonb, n.doc), rv = COALESCE(s.rv::jsonb, n.rv) "
                    "FROM unnest($2::text[], $3::text[], $4::text[], $5::text[]) AS s(id, new_id, doc, rv) "
                    "WHERE n.org_id = $1 AND n.coll = 'records' AND n.id = s.id",
                    [org, [s[0] for s in sets], [s[1] for s in sets], [s[2] for s in sets], [s[3] for s in sets]], rv_only))
    if rng.random() < 0.3:
        out.append(("UPDATE graph.nodes SET doc = doc || $2::jsonb WHERE org_id = $1 AND coll = 'files' AND id = 'f1'",
                    [org, json.dumps({"sizeInBytes": rng.choice([10, 20])})], False))
    return out


async def _run(con: asyncpg.Connection, org: str, statements: list[tuple[str, list[Any], bool]], *, old: bool) -> tuple[list[list], list[str]]:
    """The change log rows of each statement and the unit's mark after it, in a transaction that is rolled back (the old capture with it).
    One statement logs a row per connector in no fixed order, so its rows are sorted; a row logged twice stays twice."""
    tr = con.transaction()
    await tr.start()
    try:
        if old:
            await con.execute(CAPTURE_0026)
        await _world(con, org)
        logged, marks, last = [], [], 0      # the org's log is empty here
        for sql, args, _ in statements:
            await con.execute("SELECT set_config('kg.wrote', '', true)")
            await con.execute(sql, *args)
            rows = await con.fetch("SELECT id, app_id, grant_only, ends FROM kg.graph_changes WHERE org_id = $1 AND id > $2", org, last)
            last = max((r["id"] for r in rows), default=last)
            logged.append(sorted((r["app_id"], r["grant_only"], sorted(r["ends"])) for r in rows))
            marks.append(await con.fetchval("SELECT current_setting('kg.wrote', true)") or "")
        return logged, marks
    finally:
        await tr.rollback()


@pytest.fixture
async def admin() -> Any:  # noqa: ANN401
    if not os.environ.get("PG_ADMIN_URL"):
        pytest.skip("PG_ADMIN_URL is not set")
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        yield con
    finally:
        await con.close()


async def test_the_capture_with_the_early_exit_logs_what_kg_0026_logs(admin: asyncpg.Connection) -> None:
    installed = await admin.fetchval("SELECT prosrc FROM pg_proc WHERE oid = 'kg.log_graph_change()'::regprocedure")
    assert "o.doc IS DISTINCT FROM n.doc" in installed, "kg_0039 is applied"
    unmarked = 0
    for seed in range(CASES):
        org = new_org()
        statements = _statements(seed, org)
        new_rows, new_marks = await _run(admin, org, statements, old=False)
        old_rows, old_marks = await _run(admin, org, statements, old=True)
        assert sorted(new_rows) == sorted(old_rows), f"case {seed}"      # one statement logs a row per connector, in no order it promises
        assert old_marks == ["1"] * len(statements)
        for (_, _, rv_only), mark, logged in zip(statements, new_marks, new_rows, strict=True):
            assert mark == "1" or not logged, f"case {seed}: a statement that logged a change marks the unit"
            if rv_only:
                assert mark == "", f"case {seed}: a statement that changed no key and no document leaves the unit unmarked"
            unmarked += mark == ""
    assert unmarked, "the generated cases hold a statement that changes neither key nor document"


def _rv_row(key: str, rev: int) -> ResolvedValuesRow:
    return ResolvedValuesRow(key=key, connector_id="c1", attr_rev=rev, fence=(1 << 32) | rev, rv_hash=f"h{rev}", values={"rv_kw": ["a=b"]})


@pytest.fixture
def commits(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """What each unit's commit hook did: ``flush`` and ``wake`` (the NOTIFY) as they are called."""
    seen: list[str] = []
    monkeypatch.setenv("PG_KG_PROJECT", "1")
    monkeypatch.setenv("PG_KG_FLUSH", "inline")          # the writer projects its own changes before COMMIT, so a flush is seen
    real_flush, real_wake = kg_flush.flush, kg_flush.wake

    async def flush(tx: Any) -> None:  # noqa: ANN401
        seen.append("flush")
        await real_flush(tx)

    async def wake(tx: Any) -> None:  # noqa: ANN401
        seen.append("wake")
        await real_wake(tx)

    monkeypatch.setattr(kg_flush, "flush", flush)
    monkeypatch.setattr(kg_flush, "wake", wake)
    return seen


async def _a_record(p: Any, org: str) -> int:  # noqa: ANN401
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "c1", "orgId": org, "name": "Drive", "type": "DRIVE"}], "apps")
        await p.batch_upsert_nodes([{"_key": "r1", "orgId": org, "recordName": "R", "connectorId": "c1", "recordType": "FILE", "origin": "CONNECTOR"}], "records")
        return int((await p.get_document("r1", "records")).get("attrRev") or 0)


async def test_a_unit_that_writes_only_resolved_values_is_not_flushed_or_woken(pg_db, commits: list[str]) -> None:
    p, org = prov(pg_db), new_org()
    rev = await _a_record(p, org)
    commits.clear()
    with ctx(org):
        assert await p.write_resolved_values(org, [_rv_row("r1", rev)]) == ["r1"]
    assert commits == []


async def test_a_unit_that_writes_resolved_values_and_then_a_document_is_marked_flushed_and_woken(pg_db, commits: list[str]) -> None:
    p, org = prov(pg_db), new_org()
    await _a_record(p, org)
    commits.clear()
    marks: list[str | None] = []

    async def both(tx: Any) -> None:  # noqa: ANN401
        await tx.execute("/* pipeshub:test.rv */ UPDATE graph.nodes SET rv = '{\"rvHash\": \"h\"}'::jsonb WHERE org_id = $1 AND coll = 'records' AND id = 'r1'", org)
        marks.append(await tx.fetchval("SELECT current_setting('kg.wrote', true)"))
        await tx.execute("/* pipeshub:test.doc */ UPDATE graph.nodes SET doc = doc || '{\"recordName\": \"Renamed\"}'::jsonb "
                         "WHERE org_id = $1 AND coll = 'records' AND id = 'r1'", org)
        marks.append(await tx.fetchval("SELECT current_setting('kg.wrote', true)"))

    with ctx(org):
        await p._q(both, None, write=True)
    assert [m or "" for m in marks] == ["", "1"]
    assert commits[:2] == ["flush", "wake"]
