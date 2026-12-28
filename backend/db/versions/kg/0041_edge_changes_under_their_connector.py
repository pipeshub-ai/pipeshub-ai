"""kg: a change of an edge is logged under the connector of the node it names, instead of as a change of the whole organisation"""
import re
from pathlib import Path

from alembic import op
from db.lib.run_sql import run_sql

revision = "kg_0041"
down_revision = "kg_0040"
branch_labels = None
depends_on = None
older_code_compatible = "replaces the capture trigger's body with one that logs the same nodes; an older drain takes the rows of every connector, and a row marked grant_only of a node it knows no such rows for as a full change"

_OLD = (Path(__file__).parent / "0040_capture_file_lookup_by_key.sql").read_text(encoding="utf-8")
CAPTURE_0040 = re.search(r"^CREATE OR REPLACE FUNCTION kg\.log_graph_change\(\).*?^END \$fn\$;", _OLD, re.S | re.M).group(0)
EXEMPTION = re.search(r"^SELECT kernel\.exempt_trigger\('kg\.log_graph_change\(\)'.*?'security-review'\);", _OLD, re.S | re.M).group(0)   # holds the body's hash


def _raw(sql: str) -> None:
    # unparsed: a function body may hold text like ':entities', which op.execute reads as a bind parameter
    op.get_bind().exec_driver_sql(sql)


def upgrade():
    run_sql(__file__)


def downgrade():
    _raw(CAPTURE_0040)
    _raw(EXEMPTION)
