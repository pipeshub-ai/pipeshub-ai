"""kg: the change capture returns at once on a statement that changed no row (the INSERT or the UPDATE trigger of an upsert, one of which always
sees an empty transition table), instead of running every insert of its branch over nothing"""
import re
from pathlib import Path

from alembic import op
from db.lib.run_sql import run_sql

revision = "kg_0038"
down_revision = "kg_0037"
branch_labels = None
depends_on = None
older_code_compatible = "replaces the capture trigger's body with one that logs the same changes; older writers fire the same triggers"

_OLD = (Path(__file__).parent / "0026_kb_listing.sql").read_text(encoding="utf-8")
CAPTURE_0026 = re.search(r"^CREATE OR REPLACE FUNCTION kg\.log_graph_change\(\).*?^END \$fn\$;", _OLD, re.S | re.M).group(0)
EXEMPTION = re.search(r"^SELECT kernel\.exempt_trigger\('kg\.log_graph_change\(\)'.*?'security-review'\);", _OLD, re.S | re.M).group(0)   # holds the body's hash



def _raw(sql: str) -> None:
    # unparsed: a function body may hold text like ':entities', which op.execute reads as a bind parameter
    op.get_bind().exec_driver_sql(sql)


def upgrade():
    # the capture returns before kg.wrote is set: a statement that wrote nothing has written nothing to project
    run_sql(__file__)


def downgrade():
    _raw(CAPTURE_0026)
    _raw(EXEMPTION)
