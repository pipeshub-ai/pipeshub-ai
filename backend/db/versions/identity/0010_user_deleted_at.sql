-- deleted_at starts the grace window of a removed account; purge holds the progress of its erasure (who took over what it
-- owned, when the erasure was asked for, attempts). Accounts removed before this start their window now, in milliseconds
-- as the application writes them, so the purge's "still removed at this time" check matches.
ALTER TABLE identity.users ADD COLUMN IF NOT EXISTS deleted_at timestamptz, ADD COLUMN IF NOT EXISTS purge jsonb;
UPDATE identity.users SET deleted_at = date_trunc('milliseconds', now()) WHERE is_deleted AND deleted_at IS NULL;
