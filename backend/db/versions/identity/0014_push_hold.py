"""identity: the hold on accounts and addresses used before, so a custom source never gives them what an earlier person had"""
from alembic import op
from db.lib.keep_rows import refuse_while_rows
from db.lib.run_sql import run_sql

revision = "identity_0014"
down_revision = "identity_0013"
branch_labels = None
depends_on = ("platform_data_0003",)
older_code_compatible = (
    "adds a table and columns that older code never reads; a trigger keeps the holds and the used addresses for the accounts it makes, "
    "removes, switches off and moves. The one write it refuses to older code is bringing back a person, in an organisation that has "
    "used a custom source or may have; no organisation has one before newer code runs")


def upgrade():
    run_sql(__file__)
    op.execute("CREATE TRIGGER docstore_change_log AFTER INSERT OR UPDATE OR DELETE ON identity.used_addresses "
               "FOR EACH ROW EXECUTE FUNCTION platform.docstore_log_change('id', 'identity.used_addresses')")


def downgrade():
    # An organisation without a custom source loses nothing that a later upgrade would miss. Not known counts as having had one: it was
    # copied from a document store that had no mark yet, or the database was restored from a backup.
    lost = "the holds and the used addresses of an organisation that"
    refuse_while_rows(revision, "identity.orgs", f"{lost} has used a custom source", where="had_custom_source", name_orgs=True)
    refuse_while_rows(revision, "identity.orgs", f"{lost} may have used a custom source", where="had_custom_source IS NULL", name_orgs=True,
                      advice="An earlier release runs on this schema. To go down all the same, find out first whether they had one: "
                             "docs/custom-source-operations.md, Before going back to an earlier release")
    op.execute("DROP TRIGGER IF EXISTS erased_before_noted ON identity.users")
    op.execute("DELETE FROM kernel.trigger_exemptions WHERE proc = 'identity.erased_before_noted()'::regprocedure")
    op.execute("DROP FUNCTION IF EXISTS identity.erased_before_noted()")
    op.execute("DROP TRIGGER IF EXISTS hold_unaware_write ON identity.users")
    op.execute("DELETE FROM kernel.trigger_exemptions WHERE proc = 'identity.hold_unaware_write()'::regprocedure")
    op.execute("DROP FUNCTION IF EXISTS identity.hold_unaware_write()")
    op.execute("DROP FUNCTION IF EXISTS identity.used_address_hash(text, text)")
    op.execute("DROP TRIGGER IF EXISTS docstore_change_log ON identity.used_addresses")
    op.execute("DELETE FROM kernel.rls_registry WHERE rel = 'identity.used_addresses'::regclass")
    op.execute("DROP TABLE identity.used_addresses")
    op.execute("ALTER TABLE identity.users DROP CONSTRAINT IF EXISTS users_return_needs_closing, DROP COLUMN IF EXISTS push_closed_life, "
               "DROP COLUMN IF EXISTS push_life, DROP COLUMN IF EXISTS push_hold")
    op.execute("ALTER TABLE identity.orgs DROP COLUMN IF EXISTS had_custom_source")
