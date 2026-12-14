-- deleted_at (epoch ms) is when a group was deleted: the clock of its purge. Groups deleted before this keep their last write, which a
-- deleted group's later membership writes never move, as that time.
ALTER TABLE identity.user_groups ADD COLUMN IF NOT EXISTS deleted_at bigint;
UPDATE identity.user_groups SET deleted_at = (extract(epoch FROM updated_at) * 1000)::bigint WHERE is_deleted AND deleted_at IS NULL;
