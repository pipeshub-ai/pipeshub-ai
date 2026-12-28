-- The dashboards people save. A definition says what to show and holds no results; the application checks it before it is
-- written and when it is read. Every column that can hold a person's id is in the table of the erase test
-- (backend/nodejs/apps/tests/stores/contract/dashboard.contract.ts), and so in the repository's erasePerson.
-- The counters go up by one for each change a person makes to one dashboard: they stay far below the end of int.
-- squawk-ignore-file prefer-bigint-over-int

-- An id's form never changes, as with content.oid24.
-- squawk-ignore ban-create-domain-with-constraint
CREATE DOMAIN dashboards.oid24 AS text COLLATE "C" CHECK (VALUE ~ '^[0-9a-f]{24}$');

CREATE TABLE dashboards.dashboards (
  org_id text NOT NULL,
  id dashboards.oid24 NOT NULL,
  owner_user_id dashboards.oid24 NOT NULL,
  version int NOT NULL CHECK (version >= 1),
  share_revision int NOT NULL CHECK (share_revision >= 0),
  next_tile int NOT NULL CHECK (next_tile >= 1),    -- the number the next new tile gets: outside the definition, so no edit winds it back
  definition jsonb NOT NULL,
  saved_by dashboards.oid24,                        -- NULL: that person was erased
  saved_at timestamptz NOT NULL,
  repeat_key text CHECK (char_length(repeat_key) <= 200),
  repeat_digest text,
  place int CHECK (place >= 1),                     -- of the person who made it, no two the same; NULL once it is handed over
  created_at timestamptz NOT NULL,
  PRIMARY KEY (org_id, id),
  CHECK ((repeat_key IS NULL) = (repeat_digest IS NULL))
);
-- No index by author, reader or sharer: only the erase of a person looks for those, once, through one organisation's dashboards.
CREATE INDEX dashboards_by_owner ON dashboards.dashboards (org_id, owner_user_id, saved_at DESC, id DESC);
-- one dashboard for each key of a person: the same key of somebody else is another one
CREATE UNIQUE INDEX dashboards_repeat_key ON dashboards.dashboards (org_id, owner_user_id, repeat_key) WHERE repeat_key IS NOT NULL;
-- the application counts what a person has and takes the first free place: two that make the last one at once cannot both
CREATE UNIQUE INDEX dashboards_place ON dashboards.dashboards (org_id, owner_user_id, place) WHERE place IS NOT NULL;

-- Earlier versions; the current one is in dashboards.dashboards. The repository keeps the newest 50.
CREATE TABLE dashboards.dashboard_versions (
  org_id text NOT NULL,
  dashboard_id dashboards.oid24 NOT NULL,
  version int NOT NULL,
  definition jsonb NOT NULL,
  saved_by dashboards.oid24,
  saved_at timestamptz NOT NULL,
  PRIMARY KEY (org_id, dashboard_id, version),
  FOREIGN KEY (org_id, dashboard_id) REFERENCES dashboards.dashboards (org_id, id) ON DELETE CASCADE
);

CREATE TABLE dashboards.dashboard_shares (
  org_id text NOT NULL,
  dashboard_id dashboards.oid24 NOT NULL,
  principal_type text NOT NULL,                     -- no list of kinds here: another kind of reader needs no revision
  principal_id text NOT NULL CHECK (principal_type <> 'user' OR principal_id ~ '^[0-9a-f]{24}$'),
  shared_by dashboards.oid24,
  shared_at timestamptz NOT NULL,
  pos int NOT NULL,                                 -- the order they were added in
  PRIMARY KEY (org_id, dashboard_id, principal_type, principal_id),
  FOREIGN KEY (org_id, dashboard_id) REFERENCES dashboards.dashboards (org_id, id) ON DELETE CASCADE
);

-- Who had a dashboard before, the latest last: a removed person who is restored gets it back by their entry here.
CREATE TABLE dashboards.dashboard_hand_overs (
  org_id text NOT NULL,
  dashboard_id dashboards.oid24 NOT NULL,
  pos int NOT NULL,
  user_id dashboards.oid24 NOT NULL,
  at timestamptz NOT NULL,
  PRIMARY KEY (org_id, dashboard_id, pos),
  FOREIGN KEY (org_id, dashboard_id) REFERENCES dashboards.dashboards (org_id, id) ON DELETE CASCADE
);
CREATE INDEX dashboard_hand_overs_by_user ON dashboards.dashboard_hand_overs (org_id, user_id);

SELECT kernel.apply_rls('dashboards.dashboards', 'org');
SELECT kernel.apply_rls('dashboards.dashboard_versions', 'org');
SELECT kernel.apply_rls('dashboards.dashboard_shares', 'org');
SELECT kernel.apply_rls('dashboards.dashboard_hand_overs', 'org');
SELECT kernel.grant_import_access('dashboards.dashboards');
SELECT kernel.grant_import_access('dashboards.dashboard_versions');
SELECT kernel.grant_import_access('dashboards.dashboard_shares');
SELECT kernel.grant_import_access('dashboards.dashboard_hand_overs');

GRANT USAGE ON SCHEMA dashboards TO pipeshub_node, pipeshub_import;
GRANT SELECT, INSERT, UPDATE, DELETE ON dashboards.dashboards, dashboards.dashboard_versions, dashboards.dashboard_shares, dashboards.dashboard_hand_overs TO pipeshub_node;
GRANT SELECT, INSERT, UPDATE, DELETE ON dashboards.dashboards, dashboards.dashboard_versions, dashboards.dashboard_shares, dashboards.dashboard_hand_overs TO pipeshub_import;

-- A move to or from another document store reads what changed from the log: each row names the dashboard to export again.
CREATE TRIGGER docstore_change_log AFTER INSERT OR UPDATE OR DELETE ON dashboards.dashboards
  FOR EACH ROW EXECUTE FUNCTION platform.docstore_log_change('id', 'dashboards.dashboards');
CREATE TRIGGER docstore_change_log AFTER INSERT OR UPDATE OR DELETE ON dashboards.dashboard_versions
  FOR EACH ROW EXECUTE FUNCTION platform.docstore_log_change('dashboard_id', 'dashboards.dashboard_versions');
CREATE TRIGGER docstore_change_log AFTER INSERT OR UPDATE OR DELETE ON dashboards.dashboard_shares
  FOR EACH ROW EXECUTE FUNCTION platform.docstore_log_change('dashboard_id', 'dashboards.dashboard_shares');
CREATE TRIGGER docstore_change_log AFTER INSERT OR UPDATE OR DELETE ON dashboards.dashboard_hand_overs
  FOR EACH ROW EXECUTE FUNCTION platform.docstore_log_change('dashboard_id', 'dashboards.dashboard_hand_overs');
