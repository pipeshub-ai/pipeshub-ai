"""retrieval: the connectors service may read and delete an org's points, for the orphan-point sweep and the org purge"""
from alembic import op
from db.lib.run_sql import run_sql

revision = "retrieval_0010"
down_revision = "retrieval_0009"
branch_labels = None
depends_on = None
older_code_compatible = "only grants: older code reaches no table it did not before"


def upgrade():
    run_sql(__file__)


def downgrade():
    op.execute("REVOKE INSERT ON retrieval.lexical_df_delta, retrieval.lexical_term_delta FROM pipeshub_connectors")
    op.execute("REVOKE SELECT, INSERT ON retrieval.point_tombstones FROM pipeshub_connectors")
    op.execute("REVOKE SELECT ON retrieval.point_groups, retrieval.group_members FROM pipeshub_connectors")
    op.execute("REVOKE UPDATE ON retrieval.points FROM pipeshub_connectors")
    op.execute("REVOKE SELECT, DELETE ON retrieval.points, retrieval.point_text, retrieval.postings FROM pipeshub_connectors")
