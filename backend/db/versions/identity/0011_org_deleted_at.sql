-- deleted_at starts the grace window of a removed organisation; erase holds the progress of its deactivation and erasure (when the
-- deactivation completed, when the erase was asked for, attempts, the final check, when it was erased). Organisations removed before
-- this start their window now, in milliseconds as the application writes them.
ALTER TABLE identity.orgs ADD COLUMN IF NOT EXISTS deleted_at timestamptz, ADD COLUMN IF NOT EXISTS erase jsonb;
UPDATE identity.orgs SET deleted_at = date_trunc('milliseconds', now()) WHERE is_deleted AND deleted_at IS NULL;
