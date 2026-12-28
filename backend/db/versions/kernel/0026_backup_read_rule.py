"""kernel: the backup login reads the org rows kernel.backup_allows admits (an extension point; everything here), which the
backup_read policy of every org table asks, and the global tables while kernel.settings.backup_reads_global (true here)"""
from pathlib import Path

from alembic import op
from db.lib.run_sql import run_sql

revision = "kernel_0026"
down_revision = "kernel_0025"
branch_labels = None
depends_on = None
older_code_compatible = ("the backup policy admits the same rows as before while kernel.backup_allows answers true (always, here), the "
                         "new setting defaults to true, and kernel._secure_rel and kernel.apply_rls keep their signatures")

_HERE = Path(__file__).parent


def upgrade() -> None:
    run_sql(__file__)


def _between(text: str, start: str, end: str) -> str:
    return text[text.index(start):text.index(end, text.index(start)) + len(end)]


def downgrade() -> None:
    # kernel_0021's _secure_rel and kernel_0003's apply_rls, every org relation and every global table secured again with them (a
    # global table whose backup SELECT the setting had taken gets it back, with its schema's USAGE), then the hook and setting go
    k21 = (_HERE / "0021_org_erase_policy.sql").read_text()
    k03 = (_HERE / "0003_rls.sql").read_text()
    cur = op.get_bind().connection.cursor()
    cur.execute(_between(k21, "CREATE OR REPLACE FUNCTION kernel._secure_rel", "END $$;"))
    cur.execute(_between(k03, "CREATE FUNCTION kernel.apply_rls(", "END $$;").replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1))
    cur.execute("UPDATE kernel.policy_template SET qual = 'true' WHERE name = 'backup_read'")
    cur.execute(_between(k21, "SELECT count(*) FROM (SELECT kernel.apply_rls_partition", "class IN ('org', 'lineage')) x;"))
    cur.execute("SELECT count(kernel.apply_rls(rel, 'global', jobs_access, vetted_read, '5s', vetted_write)) "
                "FROM kernel.rls_registry WHERE class = 'global'")
    cur.execute("DROP FUNCTION kernel.backup_allows(text)")
    cur.execute("ALTER TABLE kernel.settings DROP COLUMN backup_reads_global")
    cur.execute("REVOKE USAGE ON SCHEMA kernel FROM pipeshub_backup")
