"""kg: a depth-bounded listing reads its stored depths in the default order (records_depth_updated: updated, newest first) in place of the name order (records_depth_name),
which no caller sends with a depth bound"""
import runpy
from pathlib import Path

from alembic import op
from db.lib.ddl import ensure_partitioned_index

revision = "kg_0036"
down_revision = "kg_0035"
branch_labels = None
depends_on = None
older_code_compatible = ("replaces an index: older code reads records_depth_name only for a depth-bounded listing sorted by name, which no caller sends; "
                         "without it such a read still answers the same rows, by the name order's index")

# A connector's live listing rows by depth, then in the listing's updated-desc order (as records_list_updated_desc, kg_0009): one range per depth of a bound, merged in
# that order (kg.listing.depth_scopes).
LIVE = "kind IN (2, 3) AND NOT deleted AND NOT placeholder AND NOT alien"
ONLINE_INDEXES = [{"table": "kg.records", "name": "records_depth_updated", "cols": 'org_id, app_sk, hdepth, updated_ms DESC NULLS LAST, (id COLLATE "C")', "where": LIVE}]
# Dropped by db.migrate after the upgrade commits: a partitioned index cannot be dropped CONCURRENTLY, and a DROP inside the upgrade would keep every reader of kg.records
# out until the commit.
ONLINE_DROPS = ["kg.records_depth_name"]


def upgrade():
    # db.migrate builds ONLINE_INDEXES before this transaction without blocking writers; here it is found valid (a new install builds it, empty)
    for ix in ONLINE_INDEXES:
        ensure_partitioned_index(op.get_bind(), **ix, blocking=True)


def downgrade():
    op.execute("DROP INDEX IF EXISTS kg.records_depth_updated")
    # kg_0035's own definition, so the surface after a downgrade is kg_0035's
    for ix in runpy.run_path(str(Path(__file__).with_name("0035_depths.py")))["ONLINE_INDEXES"]:
        if f"kg.{ix['name']}" in ONLINE_DROPS:
            ensure_partitioned_index(op.get_bind(), **ix, blocking=True)
