"""graph: the vetted read of a page of a connector's records by external id, one index probe per id (graph.records_by_external_ids), and of a page
of one record group's records in id order (graph.records_page_by_group, index nodes_record_group_page); the record and person lookups of a sync plan
as their unit does, so a generic-plan unit plans them once per connection; the counts' change log returns at once on a statement that changed no row"""
import re
from pathlib import Path

from alembic import op
from db.lib.ddl import ensure_partitioned_index
from db.lib.run_sql import run_sql
from db.lib.vetted import run_vetted

revision = "graph_0044"
down_revision = "graph_0043"
branch_labels = None
depends_on = None
older_code_compatible = ("adds two functions and an index; re-creates two with the same arguments, body and rows; the counts' trigger logs the same changes; "
                         "older code calls them the same way")

ADDED = {"records_by_external_ids": "text, text[]", "records_page_by_group": "text, text, int"}
# A record group's records in id order: a listing of one group pages them instead of walking the org's records (the doc->> indexes are out of
# reach of a plain statement under row-level security; graph.records_page_by_group reads this one).
ONLINE_INDEXES = [
    {"table": "graph.nodes", "name": "nodes_record_group_page", "cols": "org_id, (doc->>'recordGroupId'), id", "where": "coll = 'records'"},
]
REPLACED = {"record_by_external": "text, text", "person_by_source_key": "text"}

_OLD = (Path(__file__).parent / "0021_connector_stats_counts.sql").read_text(encoding="utf-8")
STATS_0021 = re.search(r"^CREATE FUNCTION graph\.stats_log_change\(\).*?^END \$fn\$;", _OLD, re.S | re.M).group(0).replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1)
EXEMPTION = re.search(r"^SELECT kernel\.exempt_trigger\('graph\.stats_log_change\(\)'.*?'security-review'\);", _OLD, re.S | re.M).group(0)   # holds the body's hash


def _raw(sql: str) -> None:
    # unparsed: a function body may hold text like ':entities', which op.execute reads as a bind parameter
    op.get_bind().exec_driver_sql(sql)


def upgrade():
    # db.migrate builds ONLINE_INDEXES before this transaction without blocking writers; here they are found valid (a new install builds them, empty)
    for ix in ONLINE_INDEXES:
        ensure_partitioned_index(op.get_bind(), **ix, blocking=True)
    op.execute("DROP FUNCTION IF EXISTS graph.record_by_external(text, text)")
    op.execute("DROP FUNCTION IF EXISTS graph.person_by_source_key(text)")
    op.execute("DELETE FROM kernel.function_registry WHERE proc::oid NOT IN (SELECT oid FROM pg_proc)")
    run_vetted(__file__, *REPLACED, *ADDED)
    # graph.stats_log_change returns at once on a statement that changed no row: an upsert fires both its INSERT and its UPDATE statement
    # triggers whatever rows it wrote, so one of them always has an empty transition table
    run_sql(__file__)


def downgrade():
    op.execute("DROP INDEX IF EXISTS graph.nodes_record_group_page")
    # the lookups keep this revision's plan setting: graph_0004 and graph_0006 own them and drop them on their own downgrades
    op.execute("DROP FUNCTION IF EXISTS graph.records_by_external_ids(text, text[])")
    op.execute("DROP FUNCTION IF EXISTS graph.records_page_by_group(text, text, int)")
    op.execute("DELETE FROM kernel.function_registry WHERE proc::oid NOT IN (SELECT oid FROM pg_proc)")
    _raw(STATS_0021)
    _raw(EXEMPTION)
