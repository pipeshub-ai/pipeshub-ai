"""platform: indexing may read the attribute catalog and read and write attribute coverage and the record index projector's state (connectors may write that state, which the org purge deletes)"""
import re
from pathlib import Path

from alembic import op
from db.lib.run_sql import run_sql

revision = "platform_0028"
down_revision = "platform_0027"
branch_labels = None
depends_on = None
older_code_compatible = (
    "a replaced function that widens two roles' access by three prefixes and refuses none it granted, so earlier code "
    "reads and writes as before"
)


def _function(file: str, pattern: str) -> str:
    text = (Path(__file__).with_name(file)).read_text(encoding="utf-8")
    match = re.search(pattern, text, re.S)
    assert match is not None, f"{file} no longer defines the function"
    return match.group(0)


def upgrade():
    run_sql(__file__)


def downgrade():
    """Restore platform.kv_may as platform_0027 defined it, read from that revision's own file."""
    cursor = op.get_bind().connection.cursor()
    cursor.execute(_function("0027_kv_attribute_coverage.sql", r"CREATE OR REPLACE FUNCTION platform\.kv_may\(p_key text, p_write boolean\).*?\$\$;"))
