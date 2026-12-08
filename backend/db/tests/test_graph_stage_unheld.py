"""graph_0036: the unheld-revisions read probes the records once per stage state instead of sorting every record of the org.

The world is shaped as the one where the old body spilled: the records carry wide documents, and the planner overestimates the stage states of
200 virtual records many times over (it has no statistics for the partial index's expression), so a merge anti join over every record looked
as cheap as the probes. work_mem is lowered, as the sort of a larger org's records outgrows the default, and JIT is on, as a server ships it.
"""
import json
import re
from pathlib import Path

from .conftest import run_migrate
from .test_graph import NODE, as_role
from .test_integration import connect

ORG = "a" * 24
N = 5400
IDS = [f"v{i:07d}" for i in range(27, N + 1, 27)]      # 200, spread over the org: a merge walks every record
PREVIOUS = Path(__file__).resolve().parents[1] / "versions/graph/previous/stage_states_unheld_graph_0016.sql"
CALL = "SELECT virtual_record_id, revision, updated_at_ms FROM graph.stage_states_unheld(%s::text[]) ORDER BY 1, 2, 3"


def _old_body():
    """The previous body's statement, run as the administrator with the org and the ids as parameters: the answer the new body must keep."""
    q = re.search(r"RETURN QUERY (.*?);", PREVIOUS.read_text(encoding="utf-8"), re.S).group(1)
    return q.replace("v_org", "%(org)s").replace("p_virtual_record_ids", "%(ids)s::text[]")


def _seed(c):
    """N records with ~600-byte documents and three revisions staged each. Records hold revision 3; every 7th holds 2, every 11th is being
    re-indexed with a searchable copy (holds them all), every 13th is a placeholder doing so (holds nothing extra), every 17th has no record."""
    c.execute("INSERT INTO graph.nodes SELECT %s, 'records', 'r' || i, jsonb_build_object('virtualRecordId', 'v' || lpad(i::text, 7, '0'), "
              "'contentRev', CASE WHEN i %% 7 = 0 THEN '2' ELSE '3' END, 'hasIndexedCopy', true, "
              "'indexingStatus', CASE WHEN i %% 11 = 0 OR i %% 13 = 0 THEN 'QUEUED' ELSE 'COMPLETED' END, 'isPlaceholder', i %% 13 = 0, 'pad', repeat('x', 600)) "
              "FROM generate_series(1, %s) i WHERE i %% 17 <> 0", (ORG, N))
    c.execute("INSERT INTO graph.nodes SELECT %s, 'stageStates', 's' || i || '-' || k, jsonb_build_object('virtualRecordId', 'v' || lpad(i::text, 7, '0'), "
              "'rev', k::text, 'updatedAtMs', 1000 + i, 'status', 'DONE') FROM generate_series(1, %s) i, generate_series(1, 3) k", (ORG, N))
    c.execute("INSERT INTO graph.nodes VALUES (%s, 'stageStates', 'no-rev', %s::jsonb)", (ORG, json.dumps({"virtualRecordId": IDS[0], "status": "DONE"})))
    c.execute("ANALYZE graph.nodes")


def _plans(c):
    """The analysed plans of the statements one call runs, in a rolled-back transaction."""
    notes = []
    c.add_notice_handler(lambda d: notes.append(d.message_primary or ""))
    with c.transaction():
        c.execute("LOAD 'auto_explain'")
        for s in ("auto_explain.log_min_duration = 0", "auto_explain.log_nested_statements = on", "auto_explain.log_level = notice",
                  "auto_explain.log_analyze = on", "auto_explain.log_buffers = on", "work_mem = '1MB'", "jit = on"):
            c.execute(f"SET LOCAL {s}")
        as_role(c, "pipeshub_indexing", ORG)
        rows = c.execute(CALL, (IDS,)).fetchall()
        c.execute("RESET ROLE")
    return rows, "\n".join(notes)


def test_the_unheld_read_probes_the_records_per_stage_state_and_answers_as_the_old_body(rdb):
    cluster, name = rdb
    with connect(cluster, name) as c:
        _seed(c)
        want = sorted(c.execute(_old_body(), {"org": ORG, "ids": IDS}).fetchall())
        rows, plans = _plans(c)
        assert sorted(rows) == want and 0 < len(want) < 3 * len(IDS), (len(rows), len(want))
        assert "nodes_stage_revision" in plans and "nodes_record_virtual_rev" in plans and "Seq Scan on" not in plans, plans
        assert not re.search(r"Merge (Anti )?Join|Hash (Right )?Anti Join|Sort Key: .*(contentRev|r\.doc)", plans), plans      # no join over every record
        assert "temp read" not in plans and "temp written" not in plans and "Disk:" not in plans, plans
        assert "JIT:" not in plans, plans      # the stage states are counted exactly, so the probes' cost stays below the JIT threshold


def test_a_record_held_state_does_not_hide_that_the_answer_reached_its_bound(rdb):
    """One virtual record with 100,001 stage states, the first of them held: the old body tested every state and answered its bound of 100,000,
    which tells the caller the answer may be partial. A cap before the record tests would answer 99,999 and the caller would take it as whole."""
    cluster, name = rdb
    with connect(cluster, name) as c:
        c.execute("INSERT INTO graph.nodes SELECT %s, 'stageStates', 's' || i, jsonb_build_object('virtualRecordId', 'v1', 'rev', lpad(i::text, 6, '0'), "
                  "'updatedAtMs', 1) FROM generate_series(0, 100000) i", (ORG,))
        c.execute(NODE, (ORG, "records", "r1", json.dumps({"virtualRecordId": "v1", "contentRev": "000000"})))
        c.execute("ANALYZE graph.nodes")
        assert len(c.execute(_old_body(), {"org": ORG, "ids": ["v1"]}).fetchall()) == 100000
        as_role(c, "pipeshub_indexing", ORG)
        assert c.execute("SELECT count(*) FROM graph.stage_states_unheld(%s::text[])", (["v1"],)).fetchone()[0] == 100000


def test_a_development_downgrade_restores_the_previous_body_and_an_upgrade_brings_the_new_one_back(rdb):
    cluster, name = rdb
    url = cluster.url(name, "pipeshub_migrate")
    src = "SELECT prosrc FROM pg_proc WHERE oid = 'graph.stage_states_unheld(text[])'::regprocedure"
    with connect(cluster, name) as c:
        new = c.execute(src).fetchone()[0]
    assert run_migrate(url, "downgrade", "graph_0035", PG_MIGRATE_ALLOW_DOWNGRADE="1").returncode == 0
    with connect(cluster, name) as c:
        old = c.execute(src).fetchone()[0]
        assert old != new and old.strip() in PREVIOUS.read_text(encoding="utf-8"), old
        assert c.execute("SELECT count(*) FROM kernel.function_registry WHERE proc = 'graph.stage_states_unheld(text[])'::regprocedure").fetchone()[0] == 1
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert c.execute(src).fetchone()[0] == new
