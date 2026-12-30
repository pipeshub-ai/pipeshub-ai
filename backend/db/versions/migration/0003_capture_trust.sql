-- Who may write the graph write capture (migration_0001) and the rollback log (migration_0002), and when.

-- It runs only where capture never ran: the control is still ('off', 0) and the heartbeat, cursor, marker and intent tables are empty,
-- so the tables it changes hold no row and no intent is left to replay at a later arm. Before this revision an intent is recorded
-- whatever the control says, so the control alone does not tell. No build arms capture or records an intent; an install that did by hand
-- is refused here and the upgrade changes nothing. The migrate login reads none of the intents under forced row security, so the table's
-- row security is lifted for this check alone (as kg_0023 does for kg.counts), and the remedy empties it with TRUNCATE, which row
-- security does not filter.
ALTER TABLE migration.graph_capture NO FORCE ROW LEVEL SECURITY;
DO $do$
BEGIN
  IF EXISTS (SELECT 1 FROM migration.capture_control WHERE state <> 'off' OR epoch <> 0)
     OR EXISTS (SELECT 1 FROM migration.capture_heartbeat) OR EXISTS (SELECT 1 FROM migration.capture_cursor)
     OR EXISTS (SELECT 1 FROM migration.capture_marker) OR EXISTS (SELECT 1 FROM migration.graph_capture) THEN
    RAISE EXCEPTION 'migration_0003 runs only where graph write capture never ran. As the migrate login, set the control to (''off'', 0) '
      'and empty migration.capture_heartbeat, migration.capture_cursor, migration.capture_marker and migration.graph_capture '
      '(TRUNCATE migration.graph_capture: that login sees none of its rows), then upgrade again' USING ERRCODE = '55000';
  END IF;
END $do$;
ALTER TABLE migration.graph_capture FORCE ROW LEVEL SECURITY;

-- The database numbers each process's heartbeat row: a process inserts once (RETURNING instance) and then updates its row by instance,
-- so a replacement that reuses a pod name adds a row and leaves its predecessor's floor in place. A role may still send OVERRIDING SYSTEM
-- VALUE; the key is per role (heartbeat_own binds owner_role to current_user), so the values it takes block no other role's rows.
-- An update moves only the row the transaction names in app.capture_instance (heartbeat_instance, below), so an update by pod name from
-- a replacement cannot raise its predecessor's floor either.
-- The table is empty (the check above) and no build writes it, so the rewrite and the key change hold its lock for no time and break no client.
-- squawk-ignore adding-field-with-default,adding-serial-primary-key-field,ban-drop-constraint
ALTER TABLE migration.capture_heartbeat DROP CONSTRAINT capture_heartbeat_pkey, ADD COLUMN instance bigint GENERATED ALWAYS AS IDENTITY, ADD PRIMARY KEY (owner_role, instance);
-- No service deletes a heartbeat row, its own included: only the owner (the migrate login) forgets a dead process.
REVOKE DELETE ON migration.capture_heartbeat FROM pipeshub_connectors, pipeshub_indexing, pipeshub_query;
-- A service updates only the row its transaction names (set_config('app.capture_instance', <instance>, true)); with none named it
-- updates no row. It guards against a process that updates the wrong row by mistake, not against one that names another process's row
-- on purpose: two processes of one role hold the same login, and the database cannot tell them apart.
CREATE POLICY heartbeat_instance ON migration.capture_heartbeat AS RESTRICTIVE FOR UPDATE TO pipeshub_connectors, pipeshub_indexing, pipeshub_query
  USING (instance::text = current_setting('app.capture_instance', true));
SELECT kernel.register_internal_policy('migration.capture_heartbeat', 'heartbeat_instance');

-- The copy's cursor decides which intents it never reads again, so the migrate login writes it (the copy holds that login already),
-- not the import role, which the document-store import also uses. One row per epoch and consumer: a copy started for another epoch
-- cannot move this one's.
-- The table is empty (the check above) and no build writes it, so the rewrite and the key change hold its lock for no time and break no client.
-- squawk-ignore adding-required-field,adding-serial-primary-key-field,ban-drop-constraint
ALTER TABLE migration.capture_cursor DROP CONSTRAINT capture_cursor_pkey, ADD COLUMN epoch bigint NOT NULL, ADD PRIMARY KEY (epoch, consumer);
REVOKE INSERT, UPDATE ON migration.capture_cursor FROM pipeshub_import;

-- A writer never chooses a row's position, transaction or time, and records a row only while capture is armed at the row's epoch. An
-- intent is recorded before its write, so a refused intent is a refused write (the runtime records only while armed). The control is
-- read in the statement's snapshot: it is not a barrier, since a service cannot lock the control row (FOR SHARE needs UPDATE); the
-- arming steps in the graph_db guide are. The restore role writes no capture row: a row names keys in the exporting install's source
-- store, and its position would come from the restore input. That is a rule here, not a grant the restore role happens to lack.
CREATE OR REPLACE FUNCTION migration.capture_stamp() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, migration, pg_temp AS $fn$
DECLARE s text; e bigint;
BEGIN
  IF current_user = 'pipeshub_restore' THEN
    RAISE EXCEPTION '%.% is install state: a restore writes none of its rows', TG_TABLE_SCHEMA, TG_TABLE_NAME USING ERRCODE = '42501';
  END IF;
  SELECT c.state, c.epoch INTO s, e FROM migration.capture_control c;
  IF s IS DISTINCT FROM 'armed' OR NEW.epoch IS DISTINCT FROM e THEN
    RAISE EXCEPTION 'graph write capture is not armed at epoch % (the control is %, epoch %)', NEW.epoch, s, e USING ERRCODE = '55000';
  END IF;
  NEW.seq := nextval('migration.capture_seq');
  NEW.txid := pg_current_xact_id()::text::bigint;
  NEW.at := clock_timestamp();
  RETURN NEW;
END $fn$;

-- The restore role writes no rollback log row either, at any trigger depth (the log trigger returns at once for it). The guard also runs
-- once per statement, before any row is formed: an INSERT that leaves seq out takes the identity's next value before a row trigger runs,
-- so a refusal there alone would still move the sequence. (graph_capture.seq has no default, so capture_stamp refuses in time.)
CREATE OR REPLACE FUNCTION migration.rollback_log_guard() RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $fn$
BEGIN
  IF current_user = 'pipeshub_restore' THEN
    RAISE EXCEPTION 'migration.graph_rollback_log is install state: a restore writes none of its rows' USING ERRCODE = '42501';
  END IF;
  IF current_user IN ('pipeshub_connectors', 'pipeshub_indexing', 'pipeshub_query') AND pg_trigger_depth() < 2 THEN
    RAISE EXCEPTION 'migration.graph_rollback_log is written by the graph rollback triggers only' USING ERRCODE = '42501';
  END IF;
  RETURN NEW;
END $fn$;
SELECT kernel.exempt_trigger('migration.rollback_log_guard()', 'refuses a rollback log row the restore role inserts, or one a service role inserts itself; reads and writes nothing', 'security-review');
CREATE TRIGGER rollback_log_guard_statement BEFORE INSERT ON migration.graph_rollback_log FOR EACH STATEMENT
  EXECUTE FUNCTION migration.rollback_log_guard();
ALTER TABLE migration.graph_rollback_log ENABLE ALWAYS TRIGGER rollback_log_guard_statement;
