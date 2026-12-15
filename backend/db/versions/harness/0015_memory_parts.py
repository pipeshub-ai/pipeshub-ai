"""harness: the parts layer's registry, contents and the messages that hold them (MEM-V2 V1.1)"""
from alembic import op
from db.lib.run_sql import run_sql

revision = "harness_0015"
down_revision = "harness_0014"
branch_labels = None
depends_on = None
older_code_compatible = "adds two tables that older code neither reads nor writes"


def upgrade():
    run_sql(__file__)


def downgrade():
    op.execute("DELETE FROM kernel.rls_registry WHERE rel IN ('harness.memory_part_holders'::regclass, 'harness.memory_parts'::regclass)")
    op.execute("DROP TABLE harness.memory_part_holders")
    op.execute("DROP TABLE harness.memory_parts")
