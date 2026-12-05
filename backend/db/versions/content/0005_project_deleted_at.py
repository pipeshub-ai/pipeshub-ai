"""content: when a project was deleted"""
from alembic import op
from db.lib.run_sql import run_sql

revision = "content_0005"
down_revision = "content_0004"
branch_labels = None
depends_on = None
older_code_compatible = "adds a nullable column without a default; older code neither reads nor writes it"


def upgrade():
    run_sql(__file__)


def downgrade():
    op.execute("ALTER TABLE content.projects DROP COLUMN deleted_at")
