"""kg: a connector's listing rows are found by what lies below a node, or by a type few rows have, in an index alone: records_types (by type), records_groups (which nodes are record groups),
links_more (the parents of a node past its first), records_below (all that lies below a node), records_list_updated_path (the listing's default order with what a page tests of each row beside
it, in place of records_list_updated_desc) and records_children_updated_class (the same of a node's children, in place of records_children_updated_desc). And a viewer's grants in a
connector are read from one index (scope_members_grants, in place of scope_members_viewer and scope_members_tops), and who they are there from another (principal_closure_by_app)"""
import runpy
from pathlib import Path

from alembic import op
from db.lib.ddl import ensure_partitioned_index

revision = "kg_0042"
down_revision = "kg_0041"
branch_labels = None
depends_on = None
older_code_compatible = "replaces four indexes by three of the same keys that keep more columns beside them, and adds five; an index changes no answer, and older code's reads of those orders use the new ones"

LIVE = "kind IN (2, 3) AND NOT deleted AND NOT placeholder AND NOT alien"      # as kg_0009 spells it
CHILD = "parent_sk IS NOT NULL AND kind IN (2, 3) AND NOT deleted AND NOT alien"      # as kg_0011 spells it
# records_types: a listing filtered by type (``kg.listing.narrow_sqls`` gives the kind, the folder flag and the connector). Many rows share a type, so its entries are stored once (8 bytes a row). The
#   connector comes after the type: were it second, this index, the smallest, would look as good as any other to a read of a connector's few rows of another kind, and be read whole for them.
# records_groups: of a viewer's grants, the ones on a record group (``kg.listing.ON_GROUPS``).
# links_more: the links by which a node hangs under more than its primary parent, few among the other links, all of an organisation's in one read (``kg.listing.LINKED_PATHS``).
# records_below: a stored path is the nodes above a row, root first, so all that lies below a node is one range of it, read whatever else the connector holds (``kg.listing.near_below``: 7,000 rows of
#   1.6 million in 1 ms, where the connector's order was read to its end for them). By the key inside a path, so that a count goes on where it stopped (``kg.listing.near_tally_sql``). With placeholders and the
#   rows that have no path: a link can put more below a node through them (``kg.listing.LINKED_BELOW``).
# records_list_updated_path: of a node with much below it a page is met in the listing's order instead (``kg.listing.near_in_order``). Both hold what a page tests of each row: its path, class, type,
#   dates and size. In the table that is a read of a random block for each row passed over.
# records_children_updated_class: how many children a node has (whether a browse can hold them), which of them have children, and how many the viewer's classes open (``kg.listing._own_children``).
# scope_members_grants: a page of a connector reads the viewer's grants in it twice, all of them (``kh_listing.VIEWER_GRANTS``) and those that may be listed at its root, with the group and the parent of each
#   (``grant_marks.CANDIDATES``): a range per principal, thousands for an administrator linked to an account in thousands of groups. From an index each, the ranges were read twice, the second time from
#   the disk again (0.2 s of a first page's 0.7). Its predicate is what both reads state.
# principal_closure_by_app: whom the viewer is in the connector (themself, their groups, roles and teams, and the accounts linked there), without the rows of the others. The primary key has the connector last.
# Of a connector that came after the last ANALYZE the planner expects a row or two whatever a read asks for, finds all indexes alike and takes the newest: one of these, for a read that another index holds in a
# few entries. So their predicates keep three of them to their own reads. links_more and records_below hold a condition that is always true and that only those reads state (a key above 0, something of the path);
# records_list_updated_path does not hold the kind, whose test on each entry makes it the dearer of two otherwise alike (records_depth_updated, of the same order).
ONLINE_INDEXES = [
    {"table": "kg.records", "name": "records_types", "cols": "org_id, kind, folder, app_sk, record_type", "where": LIVE},
    {"table": "kg.records", "name": "records_groups", "cols": "org_id, sk", "where": "kind = 2"},
    {"table": "kg.links", "name": "links_more", "cols": "org_id, parent_sk, child_sk", "where": "kind = 1 AND parent_sk > 0"},
    {"table": "kg.records", "name": "records_below", "cols": "org_id, path, sk", "where": "(path IS NULL OR path IS NOT NULL) AND kind IN (2, 3) AND NOT deleted AND NOT alien",
     "include": "id, app_sk, class_id, kind, folder, record_type, updated_ms, created_ms, size_bytes, placeholder"},
    {"table": "kg.records", "name": "records_list_updated_path", "cols": 'org_id, app_sk, updated_ms DESC NULLS LAST, (id COLLATE "C")', "where": "NOT deleted AND NOT placeholder AND NOT alien",
     "include": "sk, class_id, path, kind, folder, record_type, created_ms, size_bytes"},
    {"table": "kg.records", "name": "records_children_updated_class", "cols": 'org_id, parent_sk, updated_ms DESC NULLS LAST, (id COLLATE "C")', "where": CHILD,
     "include": "sk, class_id, app_sk, kind, folder, leaf"},
    {"table": "kg.scope_members", "name": "scope_members_grants", "cols": "org_id, principal_sk, app_sk, node_sk, gtype", "where": "gtype <> '@uar'", "include": "parent_held, node_group, node_parent"},
    {"table": "kg.principal_closure", "name": "principal_closure_by_app", "cols": "org_id, user_sk, app_sk, principal_sk", "include": "via"},
]
# Dropped by db.migrate after the upgrade commits (as kg_0036's)
ONLINE_DROPS = ["kg.records_list_updated_desc", "kg.records_children_updated_desc", "kg.scope_members_viewer", "kg.scope_members_tops"]


def upgrade():
    # db.migrate builds ONLINE_INDEXES before this transaction without blocking writers; here they are found valid (a new install builds them, empty)
    for ix in ONLINE_INDEXES:
        ensure_partitioned_index(op.get_bind(), **ix, blocking=True)


def downgrade():
    # the own definitions of kg_0009, kg_0011, kg_0027 and kg_0031, so the surface after a downgrade is kg_0041's
    listing, browse, parent, viewer = (runpy.run_path(str(Path(__file__).with_name(f))) for f in ("0009_listing.py", "0011_browse.py", "0027_grant_parent.py", "0031_viewer_grants_index.py"))
    for name, cols, where in (*listing["INDEXES"], *browse["INDEXES"]):
        if f"kg.{name}" in ONLINE_DROPS:
            ensure_partitioned_index(op.get_bind(), "kg.records", name, cols, where=where, blocking=True)
    ensure_partitioned_index(op.get_bind(), "kg.scope_members", parent["INDEX"][0], parent["COLS"], where=parent["INDEX"][1], blocking=True)
    for ix in viewer["ONLINE_INDEXES"]:
        ensure_partitioned_index(op.get_bind(), **ix, blocking=True)
    op.execute("DROP INDEX IF EXISTS kg.records_types, kg.records_groups, kg.links_more, kg.records_below, kg.records_list_updated_path, kg.records_children_updated_class, "
               "kg.scope_members_grants, kg.principal_closure_by_app")
