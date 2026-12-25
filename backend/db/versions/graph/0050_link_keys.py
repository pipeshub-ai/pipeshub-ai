"""graph: the link reconciler's cross-org reads of owed link work (a holder's link state with work still owed, a link key with a
token still set) and the partial indexes they seek, ordered by the time the mark was set"""
from alembic import op
from db.lib.ddl import ensure_partitioned_index
from db.lib.vetted import run_vetted

revision = "graph_0050"
down_revision = "graph_0049"
branch_labels = None
depends_on = None
older_code_compatible = "adds indexes and two functions; older code writes no link state or link key"
FUNCTIONS = ("system_owed_link_states", "system_owed_link_keys")
# A database migrated by a pre-release build of this change (where it was graph_0043, graph_0046 or graph_0049, revisions main now uses for other
# steps) is not repaired by migrate, which never runs an applied revision again: with that build run `PG_MIGRATE_ALLOW_DOWNGRADE=1 python -m
# db.migrate downgrade` to the revision before that build's (graph_0042, graph_0045 or graph_0048), then `python -m db.migrate` with this one, or
# reset the database.

ONLINE_INDEXES = [
    {"table": "graph.nodes", "name": "nodes_link_state_owed", "cols": "(doc->'workAt'), id",
     "where": "coll = 'linkStates' AND doc ? 'work'"},
    {"table": "graph.nodes", "name": "nodes_link_key_owed", "cols": "(doc->'tokenAt'), id",
     "where": "coll = 'linkKeys' AND doc ? 'token'"},
]


def upgrade():
    # db.migrate builds ONLINE_INDEXES before this transaction without blocking writers; here they are found valid (a new install builds them, empty)
    for ix in ONLINE_INDEXES:
        ensure_partitioned_index(op.get_bind(), **ix, blocking=True)
    run_vetted(__file__, *FUNCTIONS)


def downgrade():
    # Literal statements: every name is this file's own (``FUNCTIONS``, ``ONLINE_INDEXES``; a unit test pins that each is dropped).
    op.execute("DROP FUNCTION IF EXISTS graph.system_owed_link_states(jsonb, int)")
    op.execute("DROP FUNCTION IF EXISTS graph.system_owed_link_keys(jsonb, int)")
    op.execute("DELETE FROM kernel.function_registry WHERE proc::oid NOT IN (SELECT oid FROM pg_proc)")
    op.execute("DROP INDEX IF EXISTS graph.nodes_link_state_owed")
    op.execute("DROP INDEX IF EXISTS graph.nodes_link_key_owed")
