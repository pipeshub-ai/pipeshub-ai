"""kg: the projection reads ``isDeletedAtSource`` of a record group (a group the source deleted, kept only while trashed records belong to it, reads as deleted)"""
import re
from pathlib import Path

from alembic import op

revision = "kg_0037"
down_revision = "kg_0036"
branch_labels = None
depends_on = None
older_code_compatible = "adds a key to the projected subset of a document; older code reads the keys it knows and ignores the new one"
# No new projection code epoch: a copy verified before this revision holds a marked group as live, which the verify finds as a difference and takes back to the walk.

# kg_0026's kg.proj_doc with isDeletedAtSource beside isDeleted: a change to it is a change of the node, which a group's column `deleted` follows.
UPGRADE = """CREATE OR REPLACE FUNCTION kg.proj_doc(p_coll text, p_doc jsonb) RETURNS jsonb LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
  SELECT CASE WHEN p_coll IN ('apps', 'recordGroups', 'records') THEN jsonb_strip_nulls(jsonb_build_object(
    'accessRule', p_doc->'accessRule', 'permissionModel', p_doc->'permissionModel',
    'connectorId', p_doc->'connectorId', 'type', p_doc->'type', 'name', p_doc->'name', 'groupName', p_doc->'groupName', 'recordName', p_doc->'recordName',
    'externalRecordId', p_doc->'externalRecordId', 'recordType', p_doc->'recordType', 'origin', p_doc->'origin', 'virtualRecordId', p_doc->'virtualRecordId',
    'createdAtTimestamp', p_doc->'createdAtTimestamp', 'updatedAtTimestamp', p_doc->'updatedAtTimestamp',
    'sourceCreatedAtTimestamp', p_doc->'sourceCreatedAtTimestamp', 'sourceLastModifiedTimestamp', p_doc->'sourceLastModifiedTimestamp',
    'sizeInBytes', p_doc->'sizeInBytes', 'mimeType', p_doc->'mimeType', 'hideChildren', p_doc->'hideChildren', 'accessOnly', p_doc->'accessOnly', 'orgId', p_doc->'orgId',
    'deletedAtTimestamp', p_doc->'deletedAtTimestamp', 'deleteBatchId', p_doc->'deleteBatchId', 'indexingStatus', p_doc->'indexingStatus', 'connectorName', p_doc->'connectorName'))
    || COALESCE(CASE WHEN jsonb_typeof(p_doc->'isDeleted') <> 'null' THEN jsonb_build_object('isDeleted', p_doc->'isDeleted') END, '{}'::jsonb)
    || COALESCE(CASE WHEN jsonb_typeof(p_doc->'isDeletedAtSource') <> 'null' THEN jsonb_build_object('isDeletedAtSource', p_doc->'isDeletedAtSource') END, '{}'::jsonb)
    || COALESCE(CASE WHEN jsonb_typeof(p_doc->'isPlaceholder') <> 'null' THEN jsonb_build_object('isPlaceholder', p_doc->'isPlaceholder') END, '{}'::jsonb)
    WHEN p_coll = 'files' THEN jsonb_strip_nulls(jsonb_build_object('isFile', p_doc->'isFile', 'sizeInBytes', p_doc->'sizeInBytes')) END $$;"""

# kg_0026's kg.proj_doc, which the downgrade puts back.
DOWNGRADE = re.search(r"CREATE OR REPLACE FUNCTION kg\.proj_doc\(.*?\$\$;", (Path(__file__).parent / "0026_kb_listing.sql").read_text(), re.S).group(0)


def upgrade():
    op.execute(UPGRADE)


def downgrade():
    op.execute(DOWNGRADE)
