"""graph: an isOfType edge starts at a record (a CHECK, NOT VALID: it refuses the rows written from now on and scans none of the rows already there)"""
from alembic import op

revision = "graph_0040"
down_revision = "graph_0039"
branch_labels = None
depends_on = None
older_code_compatible = "refuses only an isOfType edge that does not start at a record, which no release writes (the record listings probe these edges by from_coll = 'records')"

# NOT VALID takes a brief lock and reads no row (4.6 ms on PostgreSQL 17 whatever the table holds); it is enforced for every later insert and update.
# The rows already stored are not judged: validating them is a separate, deliberate step (ALTER TABLE ... VALIDATE CONSTRAINT) for an operator who wants
# the proof, and a store that holds a stray row keeps starting.
#
# A stray row (an isOfType edge that starts at another collection) is read by nothing, since the record listings name from_coll = 'records', and no
# release writes one, so there is no automatic repair. The constraint does refuse an UPDATE of such a row (the new row version is checked), but not a
# DELETE: an operator finds them with
#   SELECT org_id, from_coll, from_id, to_id FROM graph.edges WHERE coll = 'isOfType' AND from_coll <> 'records'
# and deletes them; VALIDATE CONSTRAINT then succeeds.
NAME = "edges_type_edge_from_record"


def upgrade():
    op.execute(f"""DO $$ BEGIN
      IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'graph.edges'::regclass AND conname = '{NAME}') THEN
        ALTER TABLE graph.edges ADD CONSTRAINT {NAME} CHECK (coll <> 'isOfType' OR from_coll = 'records') NOT VALID;
      END IF; END $$""")


def downgrade():
    op.execute(f"ALTER TABLE graph.edges DROP CONSTRAINT IF EXISTS {NAME}")
