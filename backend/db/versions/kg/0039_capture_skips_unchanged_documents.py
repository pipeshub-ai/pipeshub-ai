"""kg: the capture returns at once from an update of graph.nodes that changes no key and no document (a write of a record's resolved values, ``rv``), before it marks the unit
as one that wrote the graph, so such a unit commits with no projection pass and no wake-up of the kg worker"""
import re
from pathlib import Path

from alembic import op
from db.lib.run_sql import run_sql

revision = "kg_0039"
down_revision = "kg_0038"
branch_labels = None
depends_on = None
older_code_compatible = ("the change log gets the same rows for every statement; only the unit's mark (kg.wrote) is left unset for an update that changed no key and no "
                         "document, which logged nothing before either, and older code reads the mark only to decide whether to project")

# kg_0038's capture and its exemption, which the downgrade puts back
_OLD = (Path(__file__).parent / "0038_capture_skips_empty_statements.sql").read_text(encoding="utf-8")
CAPTURE_0038 = re.search(r"^CREATE OR REPLACE FUNCTION kg\.log_graph_change\(\).*?^END \$fn\$;", _OLD, re.S | re.M).group(0)
EXEMPTION = re.search(r"^SELECT kernel\.exempt_trigger\('kg\.log_graph_change\(\)'.*?'security-review'\);", _OLD, re.S | re.M).group(0)   # holds the body's hash


def _raw(sql: str) -> None:
    # unparsed: a function body may hold text like ':entities', which op.execute reads as a bind parameter
    op.get_bind().exec_driver_sql(sql)


def upgrade():
    run_sql(__file__)


def downgrade():
    _raw(CAPTURE_0038)
    _raw(EXEMPTION)
