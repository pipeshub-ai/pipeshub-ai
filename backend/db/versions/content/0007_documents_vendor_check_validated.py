"""content: the vendor check of content.documents is validated"""
from alembic import op
from db.lib.run_sql import run_sql

revision = "content_0007"
down_revision = "content_0006"
branch_labels = None
depends_on = None
older_code_compatible = "marks a check valid that every row already meets; it refuses no write that it did not refuse before"


def upgrade():
    run_sql(__file__)


def downgrade():
    # as content_0006 left it: the same check, not validated
    op.execute("ALTER TABLE content.documents DROP CONSTRAINT documents_storage_vendor_check")
    op.execute("ALTER TABLE content.documents ADD CONSTRAINT documents_storage_vendor_check "
               "CHECK (storage_vendor IN ('s3', 'azureBlob', 'gcs', 'local')) NOT VALID")
