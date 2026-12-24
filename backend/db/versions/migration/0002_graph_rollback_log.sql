-- The rollback log of a graph store switch. Once the graph store has been switched to PostgreSQL, every statement that writes graph.nodes or
-- graph.edges logs the keys it wrote in migration.graph_rollback_log, in the writer's own transaction; undoing the switch replays those keys
-- from PostgreSQL into the store it came from. A row names keys only, never a payload: the replay re-reads each key and writes what it finds,
-- or deletes it when it is gone. One control row says whether writes are logged (logging), refused (held, closed) or left alone (off).

-- One row for the install, changed only by the owner (the migrate login), and only through the transitions listed in rollback_control_change.
-- epoch: the window's, raised at each switch.
CREATE TABLE migration.rollback_control (
  only_row   boolean PRIMARY KEY DEFAULT true CHECK (only_row),
  epoch      bigint NOT NULL DEFAULT 0 CHECK (epoch >= 0),
  state      text NOT NULL DEFAULT 'off' CHECK (state IN ('off', 'logging', 'held', 'closed')),
  changed_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
INSERT INTO migration.rollback_control DEFAULT VALUES;
SELECT kernel.register_internal('migration.rollback_control');

-- kind N: node ids of one collection (["id", ...]); P: edge pairs of one edge collection ([[from_coll, from_id, to_coll, to_id], ...], any
-- ekey). One row per statement, org and collection. Readers order by (txid, seq) and read only rows whose txid is below
-- pg_snapshot_xmin(pg_current_snapshot()), as for migration.graph_capture: a lower seq can commit after a higher one.
CREATE TABLE migration.graph_rollback_log (
  org_id text NOT NULL,
  seq    bigint GENERATED ALWAYS AS IDENTITY,
  txid   bigint NOT NULL,
  epoch  bigint NOT NULL,
  kind   "char" NOT NULL CHECK (kind IN ('N', 'P')),
  coll   text NOT NULL CHECK (coll <> ''),
  keys   jsonb NOT NULL CHECK (jsonb_typeof(keys) = 'array' AND keys <> '[]'),
  at     timestamptz NOT NULL,
  PRIMARY KEY (org_id, seq)
);
CREATE INDEX graph_rollback_log_by_txid ON migration.graph_rollback_log (txid, seq);
SELECT kernel.apply_rls('migration.graph_rollback_log', 'org');
SELECT kernel.grant_import_access('migration.graph_rollback_log');

-- The services' INSERT on the log is for the log trigger alone, which runs as the role that wrote the graph, so the privilege cannot be taken
-- away. The trigger fires one level down, so its insert runs at trigger depth 2; a statement a service sends runs at depth 1 and is refused
-- (as kg.stamp_change, kg_0022). No service can create a trigger or a function, and the log trigger is reviewed by its body hash.
CREATE FUNCTION migration.rollback_log_guard() RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $fn$
BEGIN
  IF current_user IN ('pipeshub_connectors', 'pipeshub_indexing', 'pipeshub_query') AND pg_trigger_depth() < 2 THEN
    RAISE EXCEPTION 'migration.graph_rollback_log is written by the graph rollback triggers only' USING ERRCODE = '42501';
  END IF;
  RETURN NEW;
END $fn$;
REVOKE ALL ON FUNCTION migration.rollback_log_guard() FROM PUBLIC;
SELECT kernel.exempt_trigger('migration.rollback_log_guard()', 'refuses a rollback log row a service role inserts itself; reads and writes nothing', 'security-review');
CREATE TRIGGER rollback_log_guard BEFORE INSERT ON migration.graph_rollback_log FOR EACH ROW EXECUTE FUNCTION migration.rollback_log_guard();
ALTER TABLE migration.graph_rollback_log ENABLE ALWAYS TRIGGER rollback_log_guard;

-- Outside the kernel schema no function names a kernel table (catalog check 97), so the read is the kernel's own; the owner alone may call it.
-- VOLATILE, so that it sees a window that committed while the statement waited.
CREATE FUNCTION kernel.a_restore_window_is_open() RETURNS boolean LANGUAGE sql VOLATILE SET search_path = pg_catalog, pg_temp AS
  $fn$ SELECT EXISTS (SELECT 1 FROM kernel.restore_window) $fn$;
REVOKE ALL ON FUNCTION kernel.a_restore_window_is_open() FROM PUBLIC;

-- Every change of the control is a barrier. It takes SHARE ROW EXCLUSIVE on both graph tables (and so on every leaf), which conflicts with the
-- ROW EXCLUSIVE every writer holds until it ends: the change waits for every transaction that has written the graph, and a writer that comes
-- after it waits for its commit and then reads the new state (READ COMMITTED: each statement of the log trigger takes a new snapshot). The lock is
-- taken here, not by the caller, so no caller can skip it. Writers take the two tables in either order (records removal writes edges, then
-- nodes; an upsert writes nodes, then edges), so no fixed order of the two locks avoids a deadlock with one of them: the change waits for
-- one table holding nothing else, tries the other without waiting, and on a miss lets both go and starts again from the other table. It never
-- holds a graph lock while it waits for another, so it cannot be part of a deadlock with a writer; the caller's lock_timeout bounds each wait.
-- The switch (off -> logging) and the hand-over (held -> closed) also change the profile, so they must already hold the profile barrier
-- (advisory 7341, taken first by the profile switch): a write unit takes it shared and then the graph's ROW EXCLUSIVE, and taking the two in
-- the other order would wait on each other.
-- No control change while a restore window is open, and no window opens unless the control is off (restore_window_needs_rollback_off):
-- the restore role writes unlogged and is not held, so its rows must never land while a switch can be undone. Both sides meet on the control
-- row's lock, and the change must run at READ COMMITTED so that its read of the window sees a window that committed while it waited.
CREATE FUNCTION migration.rollback_control_change() RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $fn$
DECLARE nodes_first boolean := true; waited boolean;
BEGIN
  IF (OLD.state, NEW.state) NOT IN (('off', 'logging'), ('logging', 'held'), ('held', 'logging'), ('held', 'closed'), ('logging', 'off'), ('closed', 'off')) THEN
    RAISE EXCEPTION 'graph rollback control: % -> % is not a transition', OLD.state, NEW.state USING ERRCODE = '55000';
  END IF;
  IF (NEW.state = 'logging' AND OLD.state = 'off' AND NEW.epoch <= OLD.epoch) OR (NOT (NEW.state = 'logging' AND OLD.state = 'off') AND NEW.epoch <> OLD.epoch) THEN
    RAISE EXCEPTION 'graph rollback control: the epoch rises at the switch and only there' USING ERRCODE = '55000';
  END IF;
  IF (OLD.state, NEW.state) IN (('off', 'logging'), ('held', 'closed')) AND NOT EXISTS (
       SELECT 1 FROM pg_locks WHERE pid = pg_backend_pid() AND locktype = 'advisory' AND classid = 7341 AND objid = 1 AND objsubid = 2
         AND mode = 'ExclusiveLock' AND granted) THEN
    RAISE EXCEPTION 'graph rollback control: % -> % takes the profile barrier first (in the transaction that switches the profile)', OLD.state, NEW.state
      USING ERRCODE = '55000';
  END IF;
  IF current_setting('transaction_isolation') <> 'read committed' THEN
    RAISE EXCEPTION 'graph rollback control: change it at READ COMMITTED' USING ERRCODE = '25000';
  END IF;
  IF kernel.a_restore_window_is_open() THEN
    RAISE EXCEPTION 'graph rollback control: a restore window is open; close it first' USING ERRCODE = '55000';
  END IF;
  LOOP
    waited := false;
    BEGIN
      IF nodes_first THEN
        LOCK TABLE graph.nodes IN SHARE ROW EXCLUSIVE MODE;
        waited := true;
        LOCK TABLE graph.edges IN SHARE ROW EXCLUSIVE MODE NOWAIT;
      ELSE
        LOCK TABLE graph.edges IN SHARE ROW EXCLUSIVE MODE;
        waited := true;
        LOCK TABLE graph.nodes IN SHARE ROW EXCLUSIVE MODE NOWAIT;
      END IF;
      EXIT;
    EXCEPTION WHEN lock_not_available THEN
      IF NOT waited THEN
        RAISE;          -- the caller's lock_timeout ran out on the wait
      END IF;
    END;
    nodes_first := NOT nodes_first;
    PERFORM pg_sleep(0.01);
  END LOOP;
  NEW.changed_at := clock_timestamp();
  RETURN NEW;
END $fn$;
REVOKE ALL ON FUNCTION migration.rollback_control_change() FROM PUBLIC;
CREATE TRIGGER rollback_control_change BEFORE UPDATE ON migration.rollback_control FOR EACH ROW EXECUTE FUNCTION migration.rollback_control_change();
ALTER TABLE migration.rollback_control ENABLE ALWAYS TRIGGER rollback_control_change;

-- A restore window opens only while the control is off. FOR SHARE waits for a control change that is open and then reads what it committed.
CREATE FUNCTION migration.restore_window_needs_rollback_off() RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $fn$
BEGIN
  IF (SELECT state FROM migration.rollback_control FOR SHARE) <> 'off' THEN
    RAISE EXCEPTION 'a restore window opens only while the graph rollback control is off' USING ERRCODE = '55000';
  END IF;
  RETURN NEW;
END $fn$;
REVOKE ALL ON FUNCTION migration.restore_window_needs_rollback_off() FROM PUBLIC;
CREATE TRIGGER restore_window_needs_rollback_off BEFORE INSERT ON kernel.restore_window FOR EACH ROW
  EXECUTE FUNCTION migration.restore_window_needs_rollback_off();
ALTER TABLE kernel.restore_window ENABLE ALWAYS TRIGGER restore_window_needs_rollback_off;

-- After every statement that writes the graph, as the writer, in its transaction (one trigger per table and event: PostgreSQL refuses
-- transition tables on a trigger of several events). An error here undoes the statement, so the trigger is also the gate:
-- - A transaction that is not READ COMMITTED reads the control in a snapshot that may predate the switch and would write unlogged, so it
--   is refused whatever the state (every graph writer runs at READ COMMITTED).
-- - held and closed refuse the write with 25006, the code of a held org's fence, so callers retry it as one.
-- - logging logs the keys of the old and the new rows (an UPDATE of a key column moves a row from one key to another, and both must be
--   replayed), one row per org and collection.
-- The control is read once, before any transition table. The restore role holds INSERT only (catalog check 28) and cannot read the control;
-- it loads an org that has no rows yet (db.restore_window), and only while the control is off (restore_window_needs_rollback_off), so there
-- is nothing to roll back. enable_nestloop and jit are off for kg_0004's
-- reason (the transition tables have no statistics).
-- shortcut: one statement writes one key array per org and collection, however many rows it changes, as kg.log_graph_change does; chunk it
-- when a bulk writer needs to.
CREATE FUNCTION migration.log_graph_rollback() RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp SET enable_nestloop = off SET jit = off AS $fn$
DECLARE s text; e bigint;
BEGIN
  IF current_user = 'pipeshub_restore' THEN
    RETURN NULL;
  END IF;
  IF current_setting('transaction_isolation') <> 'read committed' THEN
    RAISE EXCEPTION 'graph writes run at READ COMMITTED' USING ERRCODE = '25000';
  END IF;
  SELECT state, epoch INTO s, e FROM migration.rollback_control;
  IF s = 'off' THEN
    RETURN NULL;
  ELSIF s IS DISTINCT FROM 'logging' THEN
    RAISE EXCEPTION 'graph writes held: the graph store is being switched back' USING ERRCODE = '25006';
  END IF;
  IF TG_TABLE_NAME = 'nodes' THEN
    IF TG_OP = 'INSERT' THEN
      INSERT INTO migration.graph_rollback_log (org_id, txid, epoch, kind, coll, keys, at)
        SELECT n.org_id, pg_current_xact_id()::text::bigint, e, 'N', n.coll, jsonb_agg(DISTINCT n.id), clock_timestamp() FROM newtab n GROUP BY 1, 5;
    ELSIF TG_OP = 'DELETE' THEN
      INSERT INTO migration.graph_rollback_log (org_id, txid, epoch, kind, coll, keys, at)
        SELECT o.org_id, pg_current_xact_id()::text::bigint, e, 'N', o.coll, jsonb_agg(DISTINCT o.id), clock_timestamp() FROM oldtab o GROUP BY 1, 5;
    ELSE
      INSERT INTO migration.graph_rollback_log (org_id, txid, epoch, kind, coll, keys, at)
        SELECT k.org_id, pg_current_xact_id()::text::bigint, e, 'N', k.coll, jsonb_agg(DISTINCT k.id), clock_timestamp()
        FROM (SELECT n.org_id, n.coll, n.id FROM newtab n UNION ALL SELECT o.org_id, o.coll, o.id FROM oldtab o) k GROUP BY 1, 5;
    END IF;
  ELSE
    IF TG_OP = 'INSERT' THEN
      INSERT INTO migration.graph_rollback_log (org_id, txid, epoch, kind, coll, keys, at)
        SELECT n.org_id, pg_current_xact_id()::text::bigint, e, 'P', n.coll, jsonb_agg(DISTINCT jsonb_build_array(n.from_coll, n.from_id, n.to_coll, n.to_id)),
               clock_timestamp() FROM newtab n GROUP BY 1, 5;
    ELSIF TG_OP = 'DELETE' THEN
      INSERT INTO migration.graph_rollback_log (org_id, txid, epoch, kind, coll, keys, at)
        SELECT o.org_id, pg_current_xact_id()::text::bigint, e, 'P', o.coll, jsonb_agg(DISTINCT jsonb_build_array(o.from_coll, o.from_id, o.to_coll, o.to_id)),
               clock_timestamp() FROM oldtab o GROUP BY 1, 5;
    ELSE
      INSERT INTO migration.graph_rollback_log (org_id, txid, epoch, kind, coll, keys, at)
        SELECT k.org_id, pg_current_xact_id()::text::bigint, e, 'P', k.coll, jsonb_agg(DISTINCT jsonb_build_array(k.from_coll, k.from_id, k.to_coll, k.to_id)),
               clock_timestamp()
        FROM (SELECT n.org_id, n.coll, n.from_coll, n.from_id, n.to_coll, n.to_id FROM newtab n
              UNION ALL SELECT o.org_id, o.coll, o.from_coll, o.from_id, o.to_coll, o.to_id FROM oldtab o) k GROUP BY 1, 5;
    END IF;
  END IF;
  RETURN NULL;
END $fn$;
REVOKE ALL ON FUNCTION migration.log_graph_rollback() FROM PUBLIC;
SELECT kernel.exempt_trigger('migration.log_graph_rollback()', 'refuses a graph write that is not READ COMMITTED or that comes while the rollback control is held or closed, and inserts the keys of the changed nodes and edge pairs into migration.graph_rollback_log as the writer of graph.*, in its transaction, while it is logging; reads nothing but the control and its transition tables', 'security-review');

-- kg refuses a TRUNCATE too (kg_0004); the log does not depend on kg keeping its trigger.
CREATE FUNCTION migration.refuse_graph_truncate() RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $fn$
BEGIN
  RAISE EXCEPTION 'truncating graph.nodes or graph.edges would leave the graph rollback log incomplete' USING ERRCODE = '0A000';
END $fn$;
REVOKE ALL ON FUNCTION migration.refuse_graph_truncate() FROM PUBLIC;

CREATE TRIGGER rollback_log_insert AFTER INSERT ON graph.nodes REFERENCING NEW TABLE AS newtab FOR EACH STATEMENT EXECUTE FUNCTION migration.log_graph_rollback();
CREATE TRIGGER rollback_log_update AFTER UPDATE ON graph.nodes REFERENCING OLD TABLE AS oldtab NEW TABLE AS newtab FOR EACH STATEMENT EXECUTE FUNCTION migration.log_graph_rollback();
CREATE TRIGGER rollback_log_delete AFTER DELETE ON graph.nodes REFERENCING OLD TABLE AS oldtab FOR EACH STATEMENT EXECUTE FUNCTION migration.log_graph_rollback();
CREATE TRIGGER rollback_log_insert AFTER INSERT ON graph.edges REFERENCING NEW TABLE AS newtab FOR EACH STATEMENT EXECUTE FUNCTION migration.log_graph_rollback();
CREATE TRIGGER rollback_log_update AFTER UPDATE ON graph.edges REFERENCING OLD TABLE AS oldtab NEW TABLE AS newtab FOR EACH STATEMENT EXECUTE FUNCTION migration.log_graph_rollback();
CREATE TRIGGER rollback_log_delete AFTER DELETE ON graph.edges REFERENCING OLD TABLE AS oldtab FOR EACH STATEMENT EXECUTE FUNCTION migration.log_graph_rollback();
CREATE TRIGGER rollback_truncate BEFORE TRUNCATE ON graph.nodes FOR EACH STATEMENT EXECUTE FUNCTION migration.refuse_graph_truncate();
CREATE TRIGGER rollback_truncate BEFORE TRUNCATE ON graph.edges FOR EACH STATEMENT EXECUTE FUNCTION migration.refuse_graph_truncate();
-- the triggers fire under session_replication_role = replica too
ALTER TABLE graph.nodes ENABLE ALWAYS TRIGGER rollback_log_insert, ENABLE ALWAYS TRIGGER rollback_log_update,
  ENABLE ALWAYS TRIGGER rollback_log_delete, ENABLE ALWAYS TRIGGER rollback_truncate;
ALTER TABLE graph.edges ENABLE ALWAYS TRIGGER rollback_log_insert, ENABLE ALWAYS TRIGGER rollback_log_update,
  ENABLE ALWAYS TRIGGER rollback_log_delete, ENABLE ALWAYS TRIGGER rollback_truncate;

-- Every role that writes the graph runs the log trigger, so it reads the control and appends to the log (the restore role
-- excepted, above). The copy back (the import role) reads the log; the owner truncates it when the window ends.
GRANT SELECT ON migration.rollback_control TO pipeshub_connectors, pipeshub_indexing, pipeshub_query, pipeshub_import;
GRANT INSERT ON migration.graph_rollback_log TO pipeshub_connectors, pipeshub_indexing, pipeshub_query;
GRANT SELECT ON migration.graph_rollback_log TO pipeshub_import;
