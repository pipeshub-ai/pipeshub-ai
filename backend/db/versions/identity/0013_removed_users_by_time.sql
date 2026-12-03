-- Members removed since a time, per organisation (the start-up rewrite of session-end records reads them). Removed rows are few, so the
-- index is partial; the live rows have users_by_created.
CREATE INDEX users_removed_by_time ON identity.users (org_id, updated_at) WHERE is_deleted;
