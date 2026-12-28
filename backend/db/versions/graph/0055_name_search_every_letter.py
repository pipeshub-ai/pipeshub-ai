"""graph: the knowledge hub's name search looks up every letter: graph.records_by_name takes a pattern that holds an i or a k"""
from pathlib import Path

from alembic import op
from db.lib.vetted import run_vetted

revision = "graph_0055"
down_revision = "graph_0054"
branch_labels = None
depends_on = None
older_code_compatible = ("replaces the body of one function with the same signature, grants, owner and settings; it takes every pattern the old one took and "
                         "returns the same rows for it")

# A search's pieces held no i and no k (two capitals of other scripts lowercase to them in Python, which writes the names' keys, and not in every PostgreSQL locale), so a word like
# "ticket", "file" or "risk" left nothing of three characters to look up, and the listing read every name of the connector. The listing now asks the database whether it reads those capitals alike.


def upgrade():
    # The generated file creates the function and its registry row: the old ones go first, in this transaction (so no client ever misses the function the rule guards).
    op.execute("DELETE FROM kernel.function_registry WHERE proc = 'graph.records_by_name(text, text, int)'::regprocedure")
    op.execute("-- squawk-ignore ban-drop-function\nDROP FUNCTION graph.records_by_name(text, text, int)")
    run_vetted(__file__, "records_by_name")


def downgrade():
    op.execute("DELETE FROM kernel.function_registry WHERE proc = 'graph.records_by_name(text, text, int)'::regprocedure")
    op.execute("DROP FUNCTION graph.records_by_name(text, text, int)")
    op.get_bind().connection.cursor().execute((Path(__file__).parent / "previous/records_by_name_graph_0022.sql").read_text(encoding="utf-8"))
