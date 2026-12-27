"""platform: the connectors role may write the record index's attribute catalog and backfill checkpoints (the org purge deletes them); indexing reads the catalog and reads and writes the checkpoints"""
import re
from pathlib import Path

from alembic import op
from db.lib.run_sql import run_sql

revision = "platform_0021"
down_revision = "platform_0020"
branch_labels = None
depends_on = None
older_code_compatible = (
    "a replaced function that widens two roles' access by two record index key prefixes and refuses none it granted, so earlier code "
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
    """Restore platform.kv_may as platform_0020 defined it, read from that revision's own file."""
    cursor = op.get_bind().connection.cursor()
    cursor.execute(_function("0020_kv_licence_connectors.sql", r"CREATE OR REPLACE FUNCTION platform\.kv_may\(p_key text, p_write boolean\).*?\$\$;"))
