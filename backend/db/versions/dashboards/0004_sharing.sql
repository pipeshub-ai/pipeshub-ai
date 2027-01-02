-- Erasing somebody who had a dashboard before takes their name and keeps the time: that is since when its owner has it, which readers
-- are told. No code of an earlier build reads the column's value: it only compares it with the id of a person.
-- squawk-ignore ban-drop-not-null
ALTER TABLE dashboards.dashboard_hand_overs ALTER COLUMN user_id DROP NOT NULL;

-- Which share a reader has it from: a share that fails is taken back by it. NULL for a reader an earlier build added.
ALTER TABLE dashboards.dashboard_shares ADD COLUMN share_id text;

-- What sharing adds to a dashboard. Nullable with no default: older code neither names them nor writes them, and the readers
-- themselves are in dashboards.dashboard_shares since 0002. sharing_stopped_by can hold a person's id: it is in the table of the
-- erase test and in the repository's erasePerson.
ALTER TABLE dashboards.dashboards
  ADD COLUMN shares_changed_at timestamptz,         -- when who reads it last changed
  ADD COLUMN sharing_stopped_by dashboards.oid24,   -- the administrator who took every reader off; NULL with a time: they were erased
  ADD COLUMN sharing_stopped_at timestamptz;        -- NULL once it is shared again
