"""kg: an index of kg.scope_members by principal, then connector, so a viewer's grants in the connectors they may see are read from the index alone"""
from alembic import op
from db.lib.ddl import ensure_partitioned_index

revision = "kg_0031"
down_revision = "kg_0030"
branch_labels = None
depends_on = None
older_code_compatible = "adds an index only; an index changes no answer"

# kg.viewer_grants (kh_listing.VIEWER_GRANTS) reads each principal of the viewer's closure, keeps the gated connectors' grants and tests gtype. By the primary key
# (org, principal, node, gtype) it read every grant of the principal in every connector and fetched each heap row for its app_sk. Here the gated connectors are
# ranges of the principal and every column the read tests is in the index, so it reads no heap row; the @uar rows (one per user and connector) are never read.
ONLINE_INDEXES = [
    {"table": "kg.scope_members", "name": "scope_members_viewer", "cols": "org_id, principal_sk, app_sk, node_sk, gtype", "where": "gtype <> '@uar'"},
]


def upgrade():
    # db.migrate builds ONLINE_INDEXES before this transaction without blocking writers; here they are found valid (a new install builds them, empty)
    for ix in ONLINE_INDEXES:
        ensure_partitioned_index(op.get_bind(), **ix, blocking=True)


def downgrade():
    for ix in ONLINE_INDEXES:
        op.execute(f"DROP INDEX IF EXISTS kg.{ix['name']}")
