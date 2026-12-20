"""kg: the capture returns at once from an update of graph.nodes that changes no key and no document (a write of a record's resolved values, ``rv``), before it marks the unit
as one that wrote the graph, so such a unit commits with no projection pass and no wake-up of the kg worker"""
import re
from pathlib import Path

from alembic import op
from db.lib.run_sql import run_sql

revision = "kg_0038"
down_revision = "kg_0037"
branch_labels = None
depends_on = None
older_code_compatible = ("the change log gets the same rows for every statement; only the unit's mark (kg.wrote) is left unset for an update that changed no key and no "
                         "document, which logged nothing before either, and older code reads the mark only to decide whether to project")

# kg_0026's capture, which the downgrade puts back.
CAPTURE_0026 = re.search(r"CREATE OR REPLACE FUNCTION kg\.log_graph_change\(\).*?END \$fn\$;", (Path(__file__).parent / "0026_kb_listing.sql").read_text(), re.S).group(0)
EXEMPT = ("SELECT kernel.exempt_trigger('kg.log_graph_change()', 'inserts the keys of the changed nodes into kg.graph_changes as the writer of graph.*, in its transaction; "
          "reads its transition tables and, for a changed file document, the isOfType edges into it and the connector of each record they come from', 'security-review')")


def upgrade():
    run_sql(__file__)


def downgrade():
    op.execute(CAPTURE_0026)
    op.execute(EXEMPT)
