-- What a person has pinned. The item is named by its kind and the id its own store gave it, so there is no foreign key, and a pin
-- stays when its item is deleted: without it, somebody could tell a deleted item from one that was closed to them. No word about the
-- item is kept here.
-- `place` counts the pins of one person: it stays far below the end of int.
-- squawk-ignore-file prefer-bigint-over-int
CREATE TABLE dashboards.item_pins (
  org_id text NOT NULL,
  id dashboards.oid24 NOT NULL,
  user_id dashboards.oid24 NOT NULL,
  kind text NOT NULL CHECK (kind IN ('dashboard', 'artifact')),
  item_id text NOT NULL CHECK (char_length(item_id) BETWEEN 1 AND 128),
  pinned_at timestamptz NOT NULL,
  place int NOT NULL CHECK (place >= 1),            -- no two pins of a person have the same; the application gives out as many as one can have
  PRIMARY KEY (org_id, id)
);
-- one pin for each person and item; a person's list and their erase are read through it too
CREATE UNIQUE INDEX item_pins_by_user ON dashboards.item_pins (org_id, user_id, kind, item_id);
CREATE UNIQUE INDEX item_pins_place ON dashboards.item_pins (org_id, user_id, place);

SELECT kernel.apply_rls('dashboards.item_pins', 'org');
SELECT kernel.grant_import_access('dashboards.item_pins');

GRANT SELECT, INSERT, UPDATE, DELETE ON dashboards.item_pins TO pipeshub_node;
GRANT SELECT, INSERT, UPDATE, DELETE ON dashboards.item_pins TO pipeshub_import;

-- A move to or from another document store reads what changed from the log.
CREATE TRIGGER docstore_change_log AFTER INSERT OR UPDATE OR DELETE ON dashboards.item_pins
  FOR EACH ROW EXECUTE FUNCTION platform.docstore_log_change('id', 'dashboards.item_pins');
