"""graph: how many different ids graph.nodes and graph.edges hold, which a sample of their rows cannot tell"""
from alembic import op
from db.lib.ddl import set_distinct

revision = "graph_0054"
down_revision = "graph_0053"
branch_labels = None
depends_on = None
older_code_compatible = "changes the planner's estimates only; no read answers differently"

# ANALYZE samples 30,000 rows and counted a hundredth of the ids of a large graph (82,000 of the 9.5 million in edges.to_id). PostgreSQL 18 prices a condition on a key column after
# to_id (to_coll, ekey) as one descent of the primary key per id it believes in, so it read a whole collection in place of one node's edges, or started parallel workers for 51 rows.
# The share of different ids does not follow the size of the graph: a node has about five edges each way, and a record and its file share an id (measured: 0.20, 0.17 and 0.51).
EDGES, NODES = -0.2, -0.5
# The option is read by the next ANALYZE only. By db.migrate after the commit: until then graph_0053's triggers keep the writers of graph.nodes waiting.
ANALYZE_AFTER = ["graph.edges (from_id, to_id)", "graph.nodes (id)"]


def _set(edges: float | None, nodes: float | None) -> None:
    set_distinct(op.get_bind(), "graph.edges", {"from_id": edges, "to_id": edges})
    set_distinct(op.get_bind(), "graph.nodes", {"id": nodes})


def upgrade():
    _set(EDGES, NODES)


def downgrade():
    _set(None, None)
    op.execute("ANALYZE graph.edges (from_id, to_id)")
    op.execute("ANALYZE graph.nodes (id)")
