"""harness: memory's own reverse index from a cited record to the memories whose citations name it"""
from alembic import op
from db.lib.run_sql import run_sql

revision = "harness_0017"
down_revision = "harness_0016"
branch_labels = None
depends_on = None
older_code_compatible = "adds a table older code neither reads nor writes; a memory older code deletes takes its rows with it (ON DELETE CASCADE)"


def upgrade():
    run_sql(__file__)


def downgrade():
    op.execute("DELETE FROM kernel.rls_registry WHERE rel = 'harness.memory_cited_records'::regclass")
    op.execute("DROP TABLE harness.memory_cited_records")
