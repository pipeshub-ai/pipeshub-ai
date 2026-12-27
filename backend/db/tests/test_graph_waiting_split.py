"""graph_0035: the partial indexes of the three kinds of waiting record the stranded-record sweep reads apart."""
import json

from .conftest import run_migrate
from .test_integration import connect

ORG = "a" + "0" * 23
NODE = "INSERT INTO graph.nodes (org_id, coll, id, doc) VALUES (%s, 'records', %s, %s::jsonb)"
INDEXES = ("nodes_record_waiting_due", "nodes_record_waiting_deferral", "nodes_record_waiting_upload")


def _in_index(c, name, key):
    """Whether the partial index would hold the row: the row satisfies the index's predicate (read from its own definition)."""
    where = c.execute("SELECT pg_get_expr(indpred, indrelid) FROM pg_index WHERE indexrelid = %s::regclass", (f"graph.{name}",)).fetchone()[0]
    return c.execute(f"SELECT count(*) FROM graph.nodes WHERE org_id = %s AND id = %s AND ({where})", (ORG, key)).fetchone()[0] == 1


def test_each_index_holds_only_the_rows_of_its_kind_and_a_text_clock_is_in_none_of_the_first(db):
    cluster, name = db
    assert run_migrate(cluster.url(name, "pipeshub_migrate")).returncode == 0
    with connect(cluster, name) as c:
        for ix in INDEXES:
            assert c.execute("SELECT indisvalid FROM pg_index WHERE indexrelid = %s::regclass", (f"graph.{ix}",)).fetchone()[0]
        rows = {
            "due": {"connectorId": "c", "indexingStatus": "QUEUED", "queuedAtTimestamp": 5},
            "text-clock": {"connectorId": "c", "indexingStatus": "QUEUED", "queuedAtTimestamp": "123"},     # a legacy row: the build and the insert must not fail on it
            "no-clock": {"connectorId": "c", "indexingStatus": "NOT_STARTED"},
            "done": {"connectorId": "c", "indexingStatus": "COMPLETED", "queuedAtTimestamp": 5, "deferralPending": True, "retryNotBefore": 1, "strandRepublish": True},
            "deferred": {"connectorId": "c", "indexingStatus": "QUEUED", "queuedAtTimestamp": 5, "deferralPending": True, "retryNotBefore": 9},
            "spent": {"connectorId": "c", "indexingStatus": "QUEUED", "queuedAtTimestamp": 5, "retryNotBefore": 9},        # its wait was acted on: no flag
            "upload": {"connectorId": "kb", "indexingStatus": "NOT_STARTED", "queuedAtTimestamp": 5, "strandRepublish": True},
        }
        for key, doc in rows.items():
            c.execute(NODE, (ORG, key, json.dumps(doc)))
        held = {ix: {k for k in rows if _in_index(c, ix, k)} for ix in INDEXES}
        assert held["nodes_record_waiting_due"] == {"due", "deferred", "spent", "upload"}
        assert held["nodes_record_waiting_deferral"] == {"deferred"}
        assert held["nodes_record_waiting_upload"] == {"upload"}


def test_a_development_downgrade_takes_the_indexes_away_and_an_upgrade_brings_them_back(db):
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")
    assert run_migrate(url).returncode == 0
    assert run_migrate(url, "downgrade", "graph_0034", PG_MIGRATE_ALLOW_DOWNGRADE="1").returncode == 0
    with connect(cluster, name) as c:
        assert all(c.execute("SELECT to_regclass(%s) IS NULL", (f"graph.{ix}",)).fetchone()[0] for ix in INDEXES)
    assert run_migrate(url).returncode == 0
    with connect(cluster, name) as c:
        assert all(c.execute("SELECT to_regclass(%s) IS NOT NULL", (f"graph.{ix}",)).fetchone()[0] for ix in INDEXES)
