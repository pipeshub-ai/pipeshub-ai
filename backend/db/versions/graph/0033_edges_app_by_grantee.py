"""graph: the connector gate's index of the edges to apps serves only reads that bound the holder (edges_app_by_grantee replaces graph_0032's edges_app_by_holder)

edges_app_by_holder led with (org_id, coll), so any read of the edges to apps bounded by the org and the edge kind could plan on it: the reads by app
(a connector's stats, a collection's members, the user-app links of a connector) then walked every edge to apps of that kind in the org instead of
seeking the app's own by edges_by_target. The new index adds ``from_id >= ''`` to its predicate. Every row holds it (``from_id`` is NOT NULL and the
empty string sorts first in every collation), but the planner uses a partial index only for a statement whose conditions imply its predicate: the gate
states it (``permissions._GATE_SQL``), and a read whose holder ids are given (``from_id = ANY(...)``) implies it, so those seeks by holder may use it,
while a read that leaves the holder open (by app) never can, whatever the statistics say."""
from alembic import op
from db.lib.ddl import ensure_partitioned_index

revision = "graph_0033"
down_revision = "graph_0032"
branch_labels = None
depends_on = None
older_code_compatible = ("replaces an index: graph_0032's gate seeks edges_app_by_holder, and without it reads the same rows by the primary key; "
                         "every other read reads the same rows through the indexes it used before graph_0032")

ONLINE_INDEXES = [
    {"table": "graph.edges", "name": "edges_app_by_grantee", "cols": "org_id, coll, from_id, from_coll, ekey, to_id", "where": "to_coll = 'apps' AND from_id >= ''"},
]
# Dropped by db.migrate after the upgrade commits: a partitioned index cannot be dropped CONCURRENTLY, and a DROP inside the upgrade would keep every
# reader of graph.edges out until the commit.
ONLINE_DROPS = ["graph.edges_app_by_holder"]


def upgrade():
    # db.migrate builds ONLINE_INDEXES before this transaction without blocking writers; here it is found valid (a new install builds it, empty)
    for ix in ONLINE_INDEXES:
        ensure_partitioned_index(op.get_bind(), **ix, blocking=True)


def downgrade():
    op.execute("DROP INDEX IF EXISTS graph.edges_app_by_grantee")
    ensure_partitioned_index(op.get_bind(), "graph.edges", "edges_app_by_holder", "org_id, coll, from_id, from_coll, ekey, to_id", where="to_coll = 'apps'",
                             blocking=True)
