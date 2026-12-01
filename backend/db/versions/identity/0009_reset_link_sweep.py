"""identity: the jobs role may read and delete used reset links, for the TTL sweeper"""
from alembic import op
from db.lib.run_sql import run_sql

revision = "identity_0009"
down_revision = "identity_0008"
branch_labels = None
depends_on = None
older_code_compatible = "only the jobs role gains access to one table; older code never sweeps it and keeps every privilege it had"


def upgrade():
    run_sql(__file__)


def downgrade():
    op.execute("REVOKE ALL ON identity.used_reset_links FROM pipeshub_jobs")
    op.execute("""DO $$ DECLARE r kernel.rls_registry; BEGIN
      FOR r IN SELECT * FROM kernel.rls_registry WHERE rel = 'identity.used_reset_links'::regclass
      LOOP PERFORM kernel.apply_rls(r.rel, r.class, false, r.vetted_read, '5s', r.vetted_write); END LOOP; END $$""")
