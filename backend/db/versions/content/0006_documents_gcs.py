"""content: documents stored on Google Cloud Storage"""
from alembic import op
from db.lib.run_sql import run_sql

revision = "content_0006"
down_revision = "content_0005"
branch_labels = None
depends_on = None
older_code_compatible = "adds a nullable column and widens a check; older code writes neither the column nor the new vendor"


def upgrade():
    run_sql(__file__)


def downgrade():
    # Destroys data: the row of every document stored on Google Cloud Storage is deleted (the objects stay in the bucket).
    # The table forces row-level security, which would hide every org's rows from the owner: lift it for the delete so that no org keeps a row the old check refuses.
    op.execute("ALTER TABLE content.documents NO FORCE ROW LEVEL SECURITY")
    op.execute("DELETE FROM content.documents WHERE storage_vendor = 'gcs'")
    op.execute("ALTER TABLE content.documents FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE content.documents DROP CONSTRAINT documents_storage_vendor_check")
    op.execute("ALTER TABLE content.documents ADD CONSTRAINT documents_storage_vendor_check CHECK (storage_vendor IN ('s3', 'azureBlob', 'local'))")
    op.execute("ALTER TABLE content.documents DROP COLUMN gcs")
