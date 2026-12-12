"""graph: the unheld-revisions read of the stage sweep reads the stage states first and probes the records per stage state, instead of sorting every record of the org"""
from pathlib import Path

from alembic import op
from db.lib.vetted import run_vetted

revision = "graph_0036"
down_revision = "graph_0035"
branch_labels = None
depends_on = None
older_code_compatible = ("replaces the body of one function with the same signature, grants, owner and settings; it returns the same rows, so older code "
                         "calls it and reads it alike")

SIG = "graph.stage_states_unheld(text[])"


def upgrade():
    # The generated file creates the function and its registry row: the old ones go first, in this transaction.
    op.execute(f"DELETE FROM kernel.function_registry WHERE proc = '{SIG}'::regprocedure")
    op.execute(f"DROP FUNCTION {SIG}")
    run_vetted(__file__, "stage_states_unheld")


def downgrade():
    op.execute(f"DELETE FROM kernel.function_registry WHERE proc = '{SIG}'::regprocedure")
    op.execute(f"DROP FUNCTION {SIG}")
    op.get_bind().connection.cursor().execute((Path(__file__).parent / "previous/stage_states_unheld_graph_0016.sql").read_text(encoding="utf-8"))
