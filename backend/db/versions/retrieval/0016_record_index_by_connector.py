"""retrieval: the record index's connector index serves only statements that name a connector (record_index_v2_by_connector replaces retrieval_0015's record_index_v2_connector)

record_index_v2_connector led with org_id, so a statement that looks records up by org and record id could plan on it too. PostgreSQL 17 did for an
organisation its statistics did not know yet: put at one row, the walk of the organisation's entries looked cheaper than a probe of the primary key per
record id, and every page a first load writes read all of the organisation's entries, in each statement. The new index adds ``connector_id >= ''`` to its
predicate (as graph_0033's edges_app_by_grantee). Every row holds it (``connector_id`` is NOT NULL and the empty string sorts first), but the planner
uses a partial index only for a statement whose conditions imply its predicate: ``connector_id = 'x'`` does, a list of record ids never can, whatever
the statistics say."""
from alembic import op
from db.lib.ddl import ensure_partitioned_index

revision = "retrieval_0016"
down_revision = "retrieval_0015"
branch_labels = None
depends_on = None
older_code_compatible = "replaces an index by one of the same columns: older code names a connector's rows by the same condition, which implies the new one's predicate"

ONLINE_INDEXES = [
    {"table": "retrieval.record_index_v2", "name": "record_index_v2_by_connector", "cols": "org_id, connector_id, record_id", "where": "connector_id >= ''"},
]
# Dropped by db.migrate after the upgrade commits, without blocking the table's readers and writers.
ONLINE_DROPS = ["retrieval.record_index_v2_connector"]


def upgrade():
    # db.migrate builds ONLINE_INDEXES before this transaction without blocking writers; here it is found valid (a new install builds it, empty)
    for ix in ONLINE_INDEXES:
        ensure_partitioned_index(op.get_bind(), **ix, blocking=True)


def downgrade():
    op.execute("DROP INDEX IF EXISTS retrieval.record_index_v2_by_connector")
    ensure_partitioned_index(op.get_bind(), "retrieval.record_index_v2", "record_index_v2_connector", "org_id, connector_id, record_id", blocking=True)
