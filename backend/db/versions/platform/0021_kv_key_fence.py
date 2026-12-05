"""platform: the key fence, its leases, the recovery records and the legacy plaintext re-encryption in the service roles' key-value access"""
import re
from pathlib import Path

from alembic import op
from db.lib.run_sql import run_sql

revision = "platform_0021"
down_revision = "platform_0020"
branch_labels = None
depends_on = None
older_code_compatible = "the matrix grants the fence, lease, recovery and metrics settings keys and refuses none it granted, so earlier code reads and writes as before"


def upgrade():
    run_sql(__file__)


def downgrade():
    """Restore platform.kv_may as platform_0020 defined it, read from that revision's own file."""
    text = (Path(__file__).with_name("0020_kv_licence_connectors.sql")).read_text(encoding="utf-8")
    match = re.search(r"CREATE OR REPLACE FUNCTION platform\.kv_may\(p_key text, p_write boolean\).*?\$\$;", text, re.S)
    assert match is not None, "platform_0020 no longer defines platform.kv_may"
    op.get_bind().connection.cursor().execute(match.group(0))
