"""content: projects whose file access has to be checked"""
from alembic import op
from db.lib.ddl import ensure_partitioned_index
from db.lib.run_sql import run_sql

revision = "content_0006"
down_revision = "content_0005"
branch_labels = None
depends_on = None
older_code_compatible = "adds a nullable column without a default and an index on it; older code neither reads nor writes it"

# nullable, no default: db.migrate adds it before the upgrade's transaction, so that the index below is built online too
ONLINE_COLUMNS = [{"table": "content.projects", "name": "access_mark", "type": "text"}]
# Few rows once every project was checked: those whose access was given lately. By project id within the two kinds the task asks for.
ONLINE_INDEXES = [{"table": "content.projects", "name": "projects_access_mark", "cols": "org_id, (access_mark IS NULL), id",
                   "where": "linked_knowledge_base_id IS NOT NULL AND NOT is_deleted AND access_mark IS DISTINCT FROM ''"}]


def upgrade():
    run_sql(__file__)
    # db.migrate builds ONLINE_INDEXES before this transaction without blocking writers; here it is found valid (a new install builds it, empty)
    for ix in ONLINE_INDEXES:
        ensure_partitioned_index(op.get_bind(), **ix, blocking=True)


def downgrade():
    op.execute("DROP INDEX IF EXISTS content.projects_access_mark")
    op.execute("ALTER TABLE content.projects DROP COLUMN access_mark")
