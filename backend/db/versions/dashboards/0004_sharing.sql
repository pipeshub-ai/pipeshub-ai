-- What sharing adds to a dashboard. Nullable with no default: older code neither names them nor writes them, and the readers
-- themselves are in dashboards.dashboard_shares since 0002. sharing_stopped_by can hold a person's id: it is in the table of the
-- erase test and in the repository's erasePerson.
ALTER TABLE dashboards.dashboards
  ADD COLUMN shares_changed_at timestamptz,         -- when who reads it last changed
  ADD COLUMN sharing_stopped_by dashboards.oid24,   -- the administrator who took every reader off; NULL with a time: they were erased
  ADD COLUMN sharing_stopped_at timestamptz;        -- NULL once it is shared again
