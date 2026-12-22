-- deleted_at (epoch ms) is when an app was deleted: the clock of its purge. Apps deleted before this take their last write as that time.
ALTER TABLE oauth.apps ADD COLUMN IF NOT EXISTS deleted_at bigint;
UPDATE oauth.apps SET deleted_at = (extract(epoch FROM updated_at) * 1000)::bigint WHERE is_deleted AND deleted_at IS NULL;
