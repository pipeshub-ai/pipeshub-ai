-- A nullable column beside s3 and azure_blob, and 'gcs' as a fourth storage vendor.
ALTER TABLE content.documents ADD COLUMN gcs jsonb;
-- The check is only widened, in the next statement of the same transaction; older code never writes the new value.
-- squawk-ignore ban-drop-constraint
ALTER TABLE content.documents DROP CONSTRAINT documents_storage_vendor_check;
ALTER TABLE content.documents ADD CONSTRAINT documents_storage_vendor_check
  CHECK (storage_vendor IN ('s3', 'azureBlob', 'gcs', 'local')) NOT VALID;
