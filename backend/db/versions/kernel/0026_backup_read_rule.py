"""kernel: the backup login reads what kernel.backup_allows admits (an extension point; everything here): the backup_read policy
of every org table asks it, and a global table's backup SELECT follows it"""
from pathlib import Path

from alembic import op
from db.lib.run_sql import run_sql

revision = "kernel_0026"
down_revision = "kernel_0025"
branch_labels = None
depends_on = None
older_code_compatible = ("the backup policy admits the same rows as before while kernel.backup_allows answers true (always, here), and "
                         "kernel._secure_rel and kernel.apply_rls keep their signatures")

_HERE = Path(__file__).parent


def upgrade() -> None:
    run_sql(__file__)


def _between(text: str, start: str, end: str) -> str:
    return text[text.index(start):text.index(end, text.index(start)) + len(end)]


def downgrade() -> None:
    # kernel_0021's _secure_rel and kernel_0003's apply_rls, every org relation secured again with them, then the hook goes
    k21 = (_HERE / "0021_org_erase_policy.sql").read_text()
    k03 = (_HERE / "0003_rls.sql").read_text()
    cur = op.get_bind().connection.cursor()
    cur.execute(_between(k21, "CREATE OR REPLACE FUNCTION kernel._secure_rel", "END $$;"))
    cur.execute(_between(k03, "CREATE FUNCTION kernel.apply_rls(", "END $$;").replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1))
    cur.execute("UPDATE kernel.policy_template SET qual = 'true' WHERE name = 'backup_read'")
    cur.execute(_between(k21, "SELECT count(*) FROM (SELECT kernel.apply_rls_partition", "class IN ('org', 'lineage')) x;"))
    cur.execute("DROP FUNCTION kernel.backup_allows(text)")
    cur.execute("REVOKE USAGE ON SCHEMA kernel FROM pipeshub_backup")
