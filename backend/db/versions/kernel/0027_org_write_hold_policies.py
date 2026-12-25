"""kernel: a write hold on every org table, three restrictive policies for every role that ask kernel.org_write_allowed(org, role) about
each row written (an extension point; it holds nothing here)"""
from pathlib import Path

from alembic import op
from db.lib.run_sql import run_sql

revision = "kernel_0027"
down_revision = "kernel_0026"
branch_labels = None
depends_on = None
older_code_compatible = ("three restrictive policies on every org table that admit every row while kernel.org_write_allowed answers true "
                         "(always, here); kernel._secure_rel and kernel.apply_rls keep their signatures, and the check view accepts exactly "
                         "these policies")

_HERE = Path(__file__).parent


def upgrade() -> None:
    run_sql(__file__)


def _between(text: str, start: str, end: str) -> str:
    return text[text.index(start):text.index(end, text.index(start)) + len(end)]


def downgrade() -> None:
    # kernel_0024's wrapper and org_policy_violations and kernel_0026's _secure_rel, then the three policies off every org relation, then the two functions
    k24 = (_HERE / "0024_bootstrap_admin.sql").read_text()
    k26 = (_HERE / "0026_backup_read_rule.sql").read_text()
    cur = op.get_bind().connection.cursor()
    cur.execute(_between(k24, "DROP VIEW kernel.rls_violations;", "REVOKE ALL ON kernel.rls_violations FROM PUBLIC;"))
    cur.execute(_between(k24, "CREATE OR REPLACE VIEW kernel.org_policy_violations", "   FROM cat;"))
    cur.execute(_between(k26, "CREATE OR REPLACE FUNCTION kernel._secure_rel", "END $$;"))
    cur.execute("""DO $$ DECLARE r regclass; BEGIN
  FOR r IN SELECT g.rel FROM kernel.rls_registry g WHERE g.class IN ('org', 'lineage')
           UNION SELECT t.relid FROM kernel.rls_registry g, LATERAL pg_partition_tree(g.rel) t WHERE g.class IN ('org', 'lineage') LOOP
    EXECUTE format('DROP POLICY IF EXISTS org_hold_ins ON %s', r);
    EXECUTE format('DROP POLICY IF EXISTS org_hold_upd ON %s', r);
    EXECUTE format('DROP POLICY IF EXISTS org_hold_del ON %s', r);
  END LOOP; END $$""")
    cur.execute("DROP FUNCTION kernel._org_hold_policies_ok(regclass), kernel.org_write_allowed(text, name)")
