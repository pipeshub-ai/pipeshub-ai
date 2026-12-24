"""platform: the deployment profile names the graph store; the operator declares it and switches it with the profile epoch"""
from alembic import op
from db.lib.run_sql import run_sql
from db.lib.vetted import run_vetted

revision = "platform_0027"
down_revision = "platform_0026"
branch_labels = None
depends_on = None


def upgrade():
    run_sql(__file__)
    run_vetted(__file__, "profile_store", "declare_profile_store", "switch_profile_store")


def downgrade():
    op.execute("DROP FUNCTION platform.profile_store(text), platform.declare_profile_store(int, text, text), "
               "platform.switch_profile_store(int, text, text)")
    op.execute("DELETE FROM kernel.function_registry WHERE proc::oid NOT IN (SELECT oid FROM pg_proc)")
    op.execute("REVOKE SELECT, UPDATE ON platform.deployment_profile FROM pipeshub_vetted_platform")
    op.execute("UPDATE kernel.rls_registry SET vetted_read = false, vetted_write = false WHERE rel = 'platform.deployment_profile'::regclass")
