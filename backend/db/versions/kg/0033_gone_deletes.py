"""kg: the vetted deletes of what kg keeps of a node or a connector once it is gone from the graph and nothing in kg names it: its surrogate key (kg.node_keys), and a
connector's projection state and classes (kg.projection_state, kg.scope_classes, kg.class_literals). The kg worker's sweep (kg.gone) calls them."""
from pathlib import Path

from alembic import op
from db.lib.vetted import load, run_vetted

revision = "kg_0033"
down_revision = "kg_0032"
branch_labels = None
depends_on = None
older_code_compatible = "adds functions only; older code never calls them, and keeps every row they would delete"

WRITERS = ("w_node_keys_delete", "w_projection_delete", "w_classes_delete", "w_class_literals_delete")
_DIR = Path(__file__).parent


def upgrade():
    run_vetted(__file__, *WRITERS)


def downgrade():
    # The function, its registry row and its pin go together, in this transaction, so the vetted role's grants never lack a pin (as kg_0028 does).
    for fn in (f for f in load(_DIR / "vetted" / "manifest.yaml") if f.name in WRITERS):
        op.execute(f"DELETE FROM kernel.vetted_write_pins WHERE proc = to_regprocedure('{fn.signature}')")
        op.execute(f"DELETE FROM kernel.function_registry WHERE proc = to_regprocedure('{fn.signature}')")
        op.execute(f"DROP FUNCTION IF EXISTS {fn.signature}")
    for rel in ("kg.node_keys", "kg.projection_state", "kg.scope_classes", "kg.class_literals"):
        op.execute(f"SELECT kernel._sync_vetted_privs('{rel}'::regclass)")
