-- When a project was deleted. The project purge selects on it, never on updated_at, which later writes to a deleted
-- project move. Projects deleted before the column existed stay NULL: the purge leaves them until a run that takes
-- earlier deletes dates them.
ALTER TABLE content.projects ADD COLUMN IF NOT EXISTS deleted_at timestamptz;
