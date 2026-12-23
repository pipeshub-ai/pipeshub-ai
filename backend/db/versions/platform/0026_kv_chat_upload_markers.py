"""platform: query may write the marker a chat upload keeps until it has answered"""
import re
from pathlib import Path

from alembic import op
from db.lib.run_sql import run_sql

revision = "platform_0026"
down_revision = "platform_0025"
branch_labels = None
depends_on = None
older_code_compatible = (
    "a replaced function that widens one role's writes by one prefix (/services/janitor/chatCancelledUploads/uploads/) and "
    "refuses none it granted, so earlier code reads and writes as before"
)


def upgrade():
    run_sql(__file__)


def downgrade():
    """Restore platform.kv_may as platform_0024 defined it (platform_0025 leaves it alone), read from that revision's own file."""
    text = (Path(__file__).with_name("0024_kv_key_fence.sql")).read_text(encoding="utf-8")
    match = re.search(r"CREATE OR REPLACE FUNCTION platform\.kv_may\(p_key text, p_write boolean\).*?\$\$;", text, re.S)
    assert match is not None, "platform_0024 no longer defines platform.kv_may"
    op.get_bind().connection.cursor().execute(match.group(0))
