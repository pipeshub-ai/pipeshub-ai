"""harness: the journal's record index, and which streams were begun before it"""
from alembic import op
from db.lib.ddl import ensure_partitioned_index
from db.lib.run_sql import run_sql

revision = "harness_0014"
down_revision = "harness_0013"
branch_labels = None
depends_on = None
older_code_compatible = "adds a table, a nullable column and an index that older code neither reads nor writes"

# nullable, no default: db.migrate adds it before the upgrade's transaction, so that the index below is built online too
ONLINE_COLUMNS = [
    {"table": "harness.stream_counters", "name": "refs_indexed", "type": "boolean"},
    {"table": "harness.stream_counters", "name": "rev", "type": "bigint"},
]
# The deleted-record sweep's backfill reads an org's streams begun before the index: few once it has run.
ONLINE_INDEXES = [
    {"table": "harness.stream_counters", "name": "stream_counters_unindexed", "cols": "org_id, stream_id",
     "where": "refs_indexed IS NOT TRUE"},
]


def upgrade():
    run_sql(__file__)
    # db.migrate builds ONLINE_INDEXES before this transaction without blocking writers; here it is found valid (a new install builds it, empty)
    for ix in ONLINE_INDEXES:
        ensure_partitioned_index(op.get_bind(), **ix, blocking=True)


def downgrade():
    for ix in ONLINE_INDEXES:
        op.execute(f"DROP INDEX IF EXISTS harness.{ix['name']}")
    op.execute("ALTER TABLE harness.stream_counters DROP COLUMN IF EXISTS rev")
    op.execute("ALTER TABLE harness.stream_counters DROP COLUMN IF EXISTS refs_indexed")
    op.execute("DELETE FROM kernel.rls_registry WHERE rel = 'harness.journal_record_refs'::regclass")
    op.execute("DROP TABLE harness.journal_record_refs")
