"""harness: memory's own reverse index from a cited record to the memories whose citations name it"""
from alembic import op
from db.lib.ddl import ensure_partitioned_index

revision = "harness_0015"
down_revision = "harness_0014"
branch_labels = None
depends_on = None
older_code_compatible = "adds an index only; older code never reads through it"

# A memory's citations are embedded in its row (`doc.citations`); a record's change finds the memories that cite it
# through this index (`MemoryStore.citing`). Only memories that carry citations are indexed.
ONLINE_INDEXES = [
    {"table": "harness.memories", "name": "memories_by_cited_record",
     "cols": "((doc->'citations')) jsonb_path_ops",
     "where": "doc ? 'citations'", "using": "gin"},
]


def upgrade():
    # db.migrate builds ONLINE_INDEXES before this transaction without blocking writers; here it is found valid (a new install builds it, empty)
    for ix in ONLINE_INDEXES:
        ensure_partitioned_index(op.get_bind(), **ix, blocking=True)


def downgrade():
    for ix in ONLINE_INDEXES:
        op.execute(f"DROP INDEX IF EXISTS harness.{ix['name']}")
