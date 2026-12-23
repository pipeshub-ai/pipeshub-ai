"""graph: the vetted reads, with their partial indexes, of the records of a checksum and of a connector's record by revision id, and the partial index of the
record-group parent edges, which a sync step reads on every record it writes or finishes indexing"""
from alembic import op
from db.lib.ddl import ensure_partitioned_index
from db.lib.vetted import run_vetted

revision = "graph_0043"
down_revision = "graph_0042"
branch_labels = None
depends_on = None
older_code_compatible = "adds indexes and functions only; older code does not call the functions and reads the same rows"

FUNCTIONS = {"records_by_md5": "text, int", "record_by_external_revision": "text, text"}


ONLINE_INDEXES = [
    {"table": "graph.nodes", "name": "nodes_record_md5", "cols": "org_id, (doc->>'md5Checksum')",
     "where": "coll = 'records' AND (doc->>'md5Checksum') IS NOT NULL"},
    {"table": "graph.nodes", "name": "nodes_record_ext_revision", "cols": "org_id, (doc->>'connectorId'), (doc->>'externalRevisionId')",
     "where": "coll = 'records' AND (doc->>'externalRevisionId') IS NOT NULL"},
    # A record group's parent: the recursive step of record_group_path reads one edge per level by its holder; without this index the planner
    # hashes every recordGroup-to-recordGroup edge of the org per call. Plain columns, so a policy-bound statement plans on it.
    {"table": "graph.edges", "name": "edges_group_parent", "cols": "org_id, from_id",
     "where": "coll = 'belongsTo' AND from_coll = 'recordGroups' AND to_coll = 'recordGroups'"},
]


def upgrade():
    # db.migrate builds ONLINE_INDEXES before this transaction without blocking writers; here they are found valid (a new install builds them, empty)
    for ix in ONLINE_INDEXES:
        ensure_partitioned_index(op.get_bind(), **ix, blocking=True)
    run_vetted(__file__, *FUNCTIONS)


def downgrade():
    for name, args in FUNCTIONS.items():
        op.execute(f"DROP FUNCTION IF EXISTS graph.{name}({args})")
    op.execute("DELETE FROM kernel.function_registry WHERE proc::oid NOT IN (SELECT oid FROM pg_proc)")
    for ix in ONLINE_INDEXES:
        op.execute(f"DROP INDEX IF EXISTS graph.{ix['name']}")
