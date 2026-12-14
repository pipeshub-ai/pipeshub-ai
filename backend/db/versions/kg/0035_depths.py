"""kg: the stored hierarchy depth of a row (kg.records.hdepth), whether a connector's depths may be read (kg.projection_state.depth_ready), the trigger that marks them
stale in the writer's transaction, their vetted writers and the index a depth-bounded listing reads by name"""
from pathlib import Path

from alembic import op
from db.lib.ddl import ensure_partitioned_index
from db.lib.run_sql import run_sql
from db.lib.vetted import load, run_vetted

revision = "kg_0035"
down_revision = "kg_0034"
branch_labels = None
depends_on = None
older_code_compatible = ("adds nullable columns, an index, writers no release calls and triggers on kg.records and kg.links that only set hdepth and clear "
                         "depth_ready, columns no release reads; older code writes the rows as before and the triggers keep every depth it could change right or stale")

WRITERS = ("w_depth_set", "w_depth_pending", "w_depth_ready")
# nullable, no default: db.migrate adds it before the upgrade's transaction, so that the index below is built online too
ONLINE_COLUMNS = [{"table": "kg.records", "name": "hdepth", "type": "smallint"}]
# A connector's live listing rows by depth, then in the listing's name order (as records_list_name_asc, kg_0009): one range per depth of a bound, merged in that order
# (kg.listing.depth_scopes), the rows the walk from the connector does not reach (0) among them, so that every range is an equality on the index.
LIVE = "kind IN (2, 3) AND NOT deleted AND NOT placeholder AND NOT alien"
ONLINE_INDEXES = [{"table": "kg.records", "name": "records_depth_name", "cols": 'org_id, app_sk, hdepth, substring(name_sort FROM 1 FOR 1024) ASC NULLS LAST, (id COLLATE "C")',
                   "where": LIVE},
                  # the rows a sync added while a recompute ran (depth -1), which the recompute's end derives under the connector's lock: few, never a read of the connector
                  {"table": "kg.records", "name": "records_depth_pending", "cols": "org_id, app_sk, sk", "where": "hdepth = -1"}]
TRIGGERS = [(f"kg_{t}_depth_{e}", f"kg.{t}") for t in ("records", "links") for e in ("insert", "update", "delete")]


def upgrade():
    run_sql(__file__)
    # db.migrate builds ONLINE_INDEXES before this transaction without blocking writers; here it is found valid (a new install builds it, empty)
    for ix in ONLINE_INDEXES:
        ensure_partitioned_index(op.get_bind(), **ix, blocking=True)
    run_vetted(__file__, *WRITERS)


def downgrade():
    # Exactly what this revision added, by name: the triggers, their functions and exemption, the writers (pins and registry rows), the index and the columns.
    for name, table in TRIGGERS:
        op.execute(f"DROP TRIGGER {name} ON {table}")
    op.execute("DROP TRIGGER kg_projection_depth_restore ON kg.projection_state")
    op.execute("DELETE FROM kernel.trigger_exemptions WHERE proc = 'kg.depth_stale()'::regprocedure")
    op.execute("DROP FUNCTION kg.depth_stale()")
    op.execute("DROP FUNCTION kg.depth_restored()")
    # each writer by its exact signature, from this revision's manifest: never another function of the same name
    for fn in [f for f in load(Path(__file__).parent / "vetted" / "manifest.yaml") if f.name in WRITERS]:
        op.execute(f"DELETE FROM kernel.vetted_write_pins WHERE proc = to_regprocedure('{fn.signature}')")
        op.execute(f"DELETE FROM kernel.function_registry WHERE proc = to_regprocedure('{fn.signature}')")
        op.execute(f"DROP FUNCTION IF EXISTS {fn.signature}")
    op.execute("SELECT kernel._sync_vetted_privs('kg.records'::regclass)")
    op.execute("SELECT kernel._sync_vetted_privs('kg.projection_state'::regclass)")
    for ix in ONLINE_INDEXES:
        op.execute(f"DROP INDEX IF EXISTS kg.{ix['name']}")
    op.execute("ALTER TABLE kg.projection_state DROP COLUMN depth_ready")
    op.execute("ALTER TABLE kg.records DROP COLUMN hdepth")
