"""identity: when an organisation was removed and how its erase stands, so the Node org purge erases removed organisations"""
from alembic import op
from db.lib.run_sql import run_sql
from db.lib.vetted import run_vetted

revision = "identity_0011"
down_revision = "identity_0010"
branch_labels = None
depends_on = None
older_code_compatible = "only adds nullable columns and two functions; older code never reads them and never erases a removed organisation"

FUNCTIONS = (("next_org", "text, boolean"), ("deleted_orgs", "text, int"))


def upgrade():
    run_sql(__file__)
    run_vetted(__file__, *[name for name, _ in FUNCTIONS])


def downgrade():
    op.execute("DROP FUNCTION " + ", ".join(f"identity.{name}({args})" for name, args in FUNCTIONS))
    op.execute("DELETE FROM kernel.function_registry WHERE proc::oid NOT IN (SELECT oid FROM pg_proc)")
    op.execute("ALTER TABLE identity.orgs DROP COLUMN IF EXISTS erase, DROP COLUMN IF EXISTS deleted_at")
