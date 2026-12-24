"""graph: a code-file path prefix is read within its connector and record group: two prefix indexes and their vetted read"""
from alembic import op
from db.lib.ddl import ensure_partitioned_index
from db.lib.vetted import run_vetted

revision = "graph_0046"
down_revision = "graph_0045"
branch_labels = None
depends_on = None
older_code_compatible = "adds two indexes and one read function; older code calls none of them"

# The scope's keys, then the path in byte order, so a prefix is a range inside the connector's (or the group's) entries; nodes_codefile_path
# (org_id, path) holds the organisation's files under the prefix, the scope checked on each. The path is stored whole, as nodes_codefile_path
# stores it (a key past about 2,700 bytes fails there already); the connector and group ids add a few dozen bytes.
ONLINE_INDEXES = [
    {"table": "graph.nodes", "name": "nodes_codefile_scope_prefix", "cols": "org_id, (doc->>'connectorId'), (doc->>'filePath') text_pattern_ops",
     "where": "coll = 'codeFiles'"},
    {"table": "graph.nodes", "name": "nodes_codefile_repo_prefix",
     "cols": "org_id, (doc->>'connectorId'), (doc->>'recordGroupId'), (doc->>'filePath') text_pattern_ops", "where": "coll = 'codeFiles'"},
]


def upgrade():
    # db.migrate builds ONLINE_INDEXES before this transaction without blocking writers; here they are found valid (a new install builds them, empty)
    for ix in ONLINE_INDEXES:
        ensure_partitioned_index(op.get_bind(), **ix, blocking=True)
    run_vetted(__file__, "code_files_by_prefix")


def downgrade():
    op.execute("DROP FUNCTION IF EXISTS graph.code_files_by_prefix(text, text, text, int)")
    op.execute("DELETE FROM kernel.function_registry WHERE proc::oid NOT IN (SELECT oid FROM pg_proc)")
    op.execute("DROP INDEX IF EXISTS graph.nodes_codefile_scope_prefix, graph.nodes_codefile_repo_prefix")
