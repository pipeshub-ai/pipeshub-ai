"""CIT-2: conversation_0015 (citation verifications) and harness_0015 (memory's reverse index of cited records) go down
and up again cleanly, a rerun at head is a no-op, and the reverse index is dropped with its memory."""
from .conftest import run_migrate
from .test_integration import BUILT_HEADS, MIGRATE, connect, epochs


def test_both_revisions_downgrade_upgrade_and_rerun(db):
    cluster, name = db
    url = cluster.url(name, MIGRATE)
    assert run_migrate(url).returncode == 0
    for target in ("conversation_0014", "harness_0014"):
        r = run_migrate(url, "downgrade", target, PG_MIGRATE_ALLOW_DOWNGRADE="1")
        assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert c.execute("SELECT to_regclass('conversation.citation_verifications')").fetchone()[0] is None
        assert c.execute("SELECT to_regclass('harness.memory_cited_records')").fetchone()[0] is None
        assert c.execute("SELECT count(*) FROM kernel.rls_registry WHERE rel::oid NOT IN (SELECT oid FROM pg_class)").fetchone()[0] == 0
        assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []
    assert run_migrate(url).returncode == 0
    assert run_migrate(url).returncode == 0          # a rerun at head changes nothing
    assert epochs(cluster, name) == BUILT_HEADS


def test_the_reverse_index_goes_with_its_memory(db):
    cluster, name = db
    assert run_migrate(cluster.url(name, MIGRATE)).returncode == 0
    org = "0123456789abcdef01234567"
    with connect(cluster, name) as c:
        c.execute("INSERT INTO harness.memories (org_id, memory_id, doc, region) VALUES (%s, 'm1', '{}'::jsonb, 'r')", (org,))
        c.execute("INSERT INTO harness.memory_cited_records (org_id, record_id, memory_id, region) VALUES (%s, 'rec', 'm1', 'r')", (org,))
        c.execute("DELETE FROM harness.memories WHERE org_id = %s AND memory_id = 'm1'", (org,))
        assert c.execute("SELECT count(*) FROM harness.memory_cited_records WHERE org_id = %s", (org,)).fetchone()[0] == 0
