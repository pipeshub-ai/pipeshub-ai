"""graph: the indexes a people-filtered search pages its candidates by: a person's entity relations of one type, each
led by the org and keyed by record so a page reads past its cursor"""
from alembic import op
from db.lib.ddl import ensure_partitioned_index

revision = "graph_0041"
down_revision = "graph_0040"
branch_labels = None
depends_on = None
older_code_compatible = "adds indexes only; older code reads the same rows through the indexes it used"

# An entity relation's ekey is its edgeType (postgres/base.py _ekey). The primary key puts ekey last, so a person's edges of one type were a
# range over every edge of the person; these read only the asked type, in record order.
_ER = "coll = 'entityRelations'"
ONLINE_INDEXES = [
    {"table": "graph.edges", "name": "edges_er_by_person_out", "cols": "org_id, to_id, ekey, from_id",
     "where": f"{_ER} AND from_coll = 'records'"},
    {"table": "graph.edges", "name": "edges_er_by_person_in", "cols": "org_id, from_id, ekey, to_id",
     "where": f"{_ER} AND to_coll = 'records'"},
]


def upgrade():
    # db.migrate builds ONLINE_INDEXES before this transaction without blocking writers; here they are found valid (a new install builds them, empty)
    for ix in ONLINE_INDEXES:
        ensure_partitioned_index(op.get_bind(), **ix, blocking=True)


def downgrade():
    for ix in ONLINE_INDEXES:
        op.execute(f"DROP INDEX IF EXISTS graph.{ix['name']}")
