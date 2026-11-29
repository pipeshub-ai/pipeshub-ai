"""kg: an index of kg.scope_members by principal, then connector, so a viewer's grants in the connectors they may see are read from the index alone, and the statistics
that let the planner choose it"""
from alembic import op
from db.lib.ddl import ensure_partitioned_index

revision = "kg_0031"
down_revision = "kg_0030"
branch_labels = None
depends_on = None
older_code_compatible = "adds an index and a statistics object only; neither changes an answer"

# kg.viewer_grants (kh_listing.VIEWER_GRANTS) reads each principal of the viewer's closure, keeps the gated connectors' grants and tests gtype. By the primary key
# (org, principal, node, gtype) it read every grant of the principal in every connector and fetched each heap row for its app_sk. Here the gated connectors are
# ranges of the principal and every column the read tests is in the index, so it reads no heap row; the @uar rows (one per user and connector) are never read.
# ``node_sk <> app_sk`` is in the read's text and in no other read of the table, so the chain-top read (grant_marks.CANDIDATES, which needs NOT parent_held) cannot take
# this index in place of scope_members_tops: with no statistics the two looked alike.
ONLINE_INDEXES = [
    {"table": "kg.scope_members", "name": "scope_members_viewer", "cols": "org_id, principal_sk, app_sk, node_sk, gtype", "where": "gtype <> '@uar' AND node_sk <> app_sk"},
]
# A principal and a connector each belong to one organisation. Taken as independent, org_id = $1 AND principal_sk = x is estimated at about one row on a database of
# many organisations, so the primary key's range of a principal looks as cheap as the index above and wins (its heap fetches look free), or the connector's range
# (scope_members_by_app) does. The dependencies let the planner see a principal's real share of rows. A statistics object holds nothing until the table is
# analysed, and a loaded install may not analyse it for days (no queued request, little churn), so upgrade() analyses it: a sample, not blocking the writers.
STATISTICS = "CREATE STATISTICS IF NOT EXISTS kg.scope_members_keys (dependencies) ON org_id, principal_sk, app_sk FROM kg.scope_members"


def upgrade():
    # db.migrate builds ONLINE_INDEXES before this transaction without blocking writers; here they are found valid (a new install builds them, empty)
    for ix in ONLINE_INDEXES:
        ensure_partitioned_index(op.get_bind(), **ix, blocking=True)
    op.execute(STATISTICS)
    op.execute("ANALYZE kg.scope_members")


def downgrade():
    op.execute("DROP STATISTICS IF EXISTS kg.scope_members_keys")
    for ix in ONLINE_INDEXES:
        op.execute(f"DROP INDEX IF EXISTS kg.{ix['name']}")
