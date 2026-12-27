"""kg: an index of kg.scope_classes by connector, so a listing counts and reads one connector's classes without scanning the organisation's"""
from alembic import op
from db.lib.ddl import ensure_partitioned_index

revision = "kg_0032"
down_revision = "kg_0031"
branch_labels = None
depends_on = None
older_code_compatible = "adds an index only; an index changes no answer"

# kg.listing_classes (kg.listing.CLASSES) reads a connector's classes on every page of it. With only the primary key (org, id) and the group's index it scanned every class of
# the organisation for the connector's: about 50 ms at 260,000 classes even for a collection with one, and the whole read of a connector with more than a page evaluates.
# In id order, the count up to the cap is a range of this index.
ONLINE_INDEXES = [
    {"table": "kg.scope_classes", "name": "scope_classes_app", "cols": "org_id, app_sk, id"},
]


def upgrade():
    # db.migrate builds ONLINE_INDEXES before this transaction without blocking writers; here they are found valid (a new install builds them, empty)
    for ix in ONLINE_INDEXES:
        ensure_partitioned_index(op.get_bind(), **ix, blocking=True)


def downgrade():
    for ix in ONLINE_INDEXES:
        op.execute(f"DROP INDEX IF EXISTS kg.{ix['name']}")
