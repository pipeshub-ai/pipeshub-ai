"""graph: the partial index of the edges to apps by holder, so the connector gate reads each grantee's few edges to apps and never its grants on records
or every app's grants"""
from alembic import op
from db.lib.ddl import ensure_partitioned_index

revision = "graph_0032"
down_revision = "graph_0031"
branch_labels = None
depends_on = None
older_code_compatible = "adds an index only; older code reads the same rows through the indexes it used"

# The primary key puts to_coll after to_id, so a holder's key range holds its grants on records too (an organization's: every record shared with the whole org);
# this index holds only the edges to apps, a small share of the table, in the order the gate seeks them (edge kind, holder, its collection). ekey comes before
# to_id, so after the holder's equalities its order is one the primary key cannot give: the gate asks for it under kg.reader.seeks (no sorts), so only this
# index serves the read, whatever the statistics say of either.
ONLINE_INDEXES = [
    {"table": "graph.edges", "name": "edges_app_by_holder", "cols": "org_id, coll, from_id, from_coll, ekey, to_id", "where": "to_coll = 'apps'"},
]


def upgrade():
    # db.migrate builds ONLINE_INDEXES before this transaction without blocking writers; here it is found valid (a new install builds it, empty)
    for ix in ONLINE_INDEXES:
        ensure_partitioned_index(op.get_bind(), **ix, blocking=True)


def downgrade():
    for ix in ONLINE_INDEXES:
        op.execute(f"DROP INDEX IF EXISTS graph.{ix['name']}")
