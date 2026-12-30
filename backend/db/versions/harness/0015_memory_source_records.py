"""harness: the memories whose label names a record, so a deleted record's memories are found by an index"""
from alembic import op
from db.lib.ddl import ensure_partitioned_index

revision = "harness_0015"
down_revision = "harness_0014"
branch_labels = None
depends_on = None
older_code_compatible = "adds an index only; older code never reads through it"

# A deleted record's memories go (`RunHistoryRecordRedaction`): the ones whose label's sources name it are matched by this
# index (`?|` on the sources' record ids), not by reading every memory of the org.
ONLINE_INDEXES = [
    {"table": "harness.memories", "name": "memories_by_source_record",
     "cols": "(jsonb_path_query_array(doc, '$.label.sources[*].recordId'))", "using": "gin"},
]


def upgrade():
    # db.migrate builds ONLINE_INDEXES before this transaction without blocking writers; here it is found valid (a new install builds it, empty)
    for ix in ONLINE_INDEXES:
        ensure_partitioned_index(op.get_bind(), **ix, blocking=True)


def downgrade():
    for ix in ONLINE_INDEXES:
        op.execute(f"DROP INDEX IF EXISTS harness.{ix['name']}")
