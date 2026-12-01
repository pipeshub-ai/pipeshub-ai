"""platform data: the jobs role may read and delete mail log entries, for the janitor's retention task"""
from alembic import op
from db.lib.run_sql import run_sql

revision = "platform_data_0013"
down_revision = "platform_data_0012"
branch_labels = None
depends_on = None
older_code_compatible = "only the jobs role gains access to one table; older code never purges it and keeps every privilege it had"


def upgrade():
    run_sql(__file__)


def downgrade():
    op.execute("REVOKE ALL ON platform.mail_log FROM pipeshub_jobs")
    op.execute("""DO $$ DECLARE r kernel.rls_registry; BEGIN
      FOR r IN SELECT * FROM kernel.rls_registry WHERE rel = 'platform.mail_log'::regclass
      LOOP PERFORM kernel.apply_rls(r.rel, r.class, false, r.vetted_read, '5s', r.vetted_write); END LOOP; END $$""")
