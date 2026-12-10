"""graph: partial indexes of the records that owe a stage's enrichment (by due time, for the owed-copy sweep's keyset pages) and the stage states whose followers are
unfinished, and the vetted read of the owed copies due (graph.records_owed_due), which row-level security cannot serve from the index of a plain statement"""
from alembic import op
from db.lib.ddl import ensure_partitioned_index
from db.lib.vetted import run_vetted

revision = "graph_0039"
down_revision = "graph_0038"
branch_labels = None
depends_on = None
older_code_compatible = "adds five indexes and a function only; older code never reads or writes the fields they cover and does not call the function"

FUNCTIONS = {"records_owed_due": "text, bigint, int, bigint, text"}
# Only owed rows carry the due time (a cleared marker removes it), so each index holds the few copies still owing.
# db.migrate builds ONLINE_INDEXES before the upgrade's transaction without blocking writers; here they are found valid.
ONLINE_INDEXES = [
    # Keyed by the jsonb value, not a cast to bigint: numbers order numerically in jsonb, and a vetted function's body may not cast row data.
    {"table": "graph.nodes", "name": "nodes_record_classify_owed_due", "cols": "org_id, (doc->'classifyOwedDueAt'), id",
     "where": "coll = 'records' AND doc->>'classifyOwedDueAt' IS NOT NULL"},
    {"table": "graph.nodes", "name": "nodes_record_entities_owed_due", "cols": "org_id, (doc->'entitiesOwedDueAt'), id",
     "where": "coll = 'records' AND doc->>'entitiesOwedDueAt' IS NOT NULL"},
    # Indexed records whose classification has not run, by key: the stranded sweep's lost-hand-off walk reads each set by keyset. The
    # queued set is small (a classification backlog); the deferred one holds only the rows that wait for first use.
    {"table": "graph.nodes", "name": "nodes_record_extraction_queued", "cols": "org_id, id",
     "where": "coll = 'records' AND doc->>'indexingStatus' = 'COMPLETED' AND doc->>'extractionStatus' = 'QUEUED'"},
    {"table": "graph.nodes", "name": "nodes_record_extraction_deferred", "cols": "org_id, id",
     "where": "coll = 'records' AND doc->>'indexingStatus' = 'COMPLETED' AND doc->>'extractionStatus' = 'NOT_STARTED' AND doc->>'extractionDeferred' = 'true'"},
    # The terminal stage states whose followers have not finished, oldest first: the coordinator sweep's republish read.
    {"table": "graph.nodes", "name": "nodes_stage_followers_due", "cols": "org_id, ((doc->>'updatedAtMs')::bigint), id",
     "where": "coll = 'stageStates' AND doc->>'followersDue' = 'true'"},
]


def upgrade():
    for ix in ONLINE_INDEXES:
        ensure_partitioned_index(op.get_bind(), **ix, blocking=True)
    run_vetted(__file__, *FUNCTIONS)


def downgrade():
    for name, args in FUNCTIONS.items():
        op.execute(f"DROP FUNCTION IF EXISTS graph.{name}({args})")
    op.execute("DELETE FROM kernel.function_registry WHERE proc::oid NOT IN (SELECT oid FROM pg_proc)")
    op.execute("DROP INDEX IF EXISTS graph.nodes_record_classify_owed_due, graph.nodes_record_entities_owed_due, graph.nodes_stage_followers_due, graph.nodes_record_extraction_queued, graph.nodes_record_extraction_deferred")
