-- Write capture for an online move of the graph store (ArangoDB or Neo4j) to PostgreSQL. While capture is on, each process that writes
-- the graph appends the keys it is about to write to migration.graph_capture BEFORE the write; the copy re-reads those keys from the
-- source and writes PostgreSQL to match, so a row names what to re-read and never carries a payload. Rows are only appended until the
-- move is retired: the copy keeps a durable cursor (capture_cursor) instead of deleting what it applied.
CREATE SCHEMA IF NOT EXISTS migration;

-- One position space for intents and markers. CACHE 1: positions are handed out one at a time in allocation order, and the floor
-- (the lowest position a writer has not settled) reads last_value from the sequence. Allocation order is not commit order: a lower
-- seq can commit after a higher one. So readers move a (txid, seq) cursor and only read rows whose txid is below
-- pg_snapshot_xmin(pg_current_snapshot()), because every transaction below xmin has finished.
CREATE SEQUENCE migration.capture_seq AS bigint CACHE 1;

-- A writer never chooses a row's position, transaction or time: this stamps all three on insert, whatever the statement said.
-- The restore role is the one exception for the position: it may only insert (catalog check 28), so it holds no privilege on the
-- sequence, and a load keeps the exported positions; the sequence is owned by graph_capture.seq so the restore's `sequences` step
-- moves it past them before any writer runs again. Its transaction and time are still stamped: a restored row then sorts after
-- every cursor, and the copy reads it as a new intent (re-reading a key is idempotent).
CREATE FUNCTION migration.capture_stamp() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, migration, pg_temp AS $fn$
BEGIN
  IF current_user <> 'pipeshub_restore' OR NEW.seq IS NULL THEN
    NEW.seq := nextval('migration.capture_seq');
  END IF;
  NEW.txid := pg_current_xact_id()::text::bigint;
  NEW.at := clock_timestamp();
  RETURN NEW;
END $fn$;
REVOKE ALL ON FUNCTION migration.capture_stamp() FROM PUBLIC;

-- One switch for the install, written only by the migrate role (the orchestrator). epoch 0 means no move was ever planned.
CREATE TABLE migration.capture_control (
  only_row   boolean PRIMARY KEY DEFAULT true CHECK (only_row),
  epoch      bigint NOT NULL DEFAULT 0 CHECK (epoch >= 0),
  state      text NOT NULL DEFAULT 'off' CHECK (state IN ('off', 'planned', 'armed', 'retired')),
  changed_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
INSERT INTO migration.capture_control DEFAULT VALUES;

-- One row per live process that writes the graph. A process writes only rows of its own service role, and seen_at only as the
-- database's clock, so no process can keep another alive, remove it, or look fresher than it is. floor_seq: the lowest position the
-- process has not settled yet (the next position when it has nothing open). Every live writer always reports a floor; the feed holds
-- at the lowest.
CREATE TABLE migration.capture_heartbeat (
  pod        text NOT NULL,
  owner_role name NOT NULL DEFAULT current_user,
  service    text NOT NULL,
  build      text NOT NULL,
  host       text NOT NULL,
  pid        bigint NOT NULL,
  epoch      bigint NOT NULL,
  armed_at   timestamptz,
  floor_seq  bigint NOT NULL CHECK (floor_seq >= 0),
  started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  seen_at    timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (owner_role, pod)      -- per role, so one role cannot hold a pod name another role needs
);

-- The intents. op: N node, D node delete (with every edge touching it), E a node's edges in edge_coll (direction o/i/b),
-- P one edge pair (coll/key -> to_coll/to_key in edge_coll), F field scope (the nodes of coll whose `field` equals key),
-- C re-copy collection coll ('*': every collection). txid: the writing transaction (top level). Readers order by (txid, seq) and read
-- only rows whose txid is below pg_snapshot_xmin(pg_current_snapshot()): every transaction below xmin has finished, so no row can
-- appear later behind the cursor.
CREATE TABLE migration.graph_capture (
  org_id    text NOT NULL,
  seq       bigint NOT NULL,
  txid      bigint NOT NULL,
  epoch     bigint NOT NULL,
  pod       text NOT NULL,
  op        "char" NOT NULL CHECK (op IN ('N', 'D', 'E', 'P', 'F', 'C')),
  coll      text NOT NULL CHECK (coll <> ''),
  key       text,
  edge_coll text NOT NULL DEFAULT '',
  direction "char" NOT NULL DEFAULT '-' CHECK (direction IN ('o', 'i', 'b', '-')),
  to_coll   text NOT NULL DEFAULT '',
  to_key    text NOT NULL DEFAULT '',
  field     text NOT NULL DEFAULT '',
  at        timestamptz NOT NULL,
  PRIMARY KEY (org_id, seq),
  CHECK ((op = 'C') = (key IS NULL)
     AND (op = 'E') = (direction <> '-') AND (op <> 'E' OR edge_coll <> '')
     AND (op = 'P') = (to_key <> '') AND (op <> 'P' OR (edge_coll <> '' AND to_coll <> ''))
     AND (op = 'F') = (field <> ''))
);
CREATE INDEX graph_capture_by_txid ON migration.graph_capture (txid, seq);
ALTER SEQUENCE migration.capture_seq OWNED BY migration.graph_capture.seq;
CREATE TRIGGER capture_stamp BEFORE INSERT ON migration.graph_capture FOR EACH ROW EXECUTE FUNCTION migration.capture_stamp();
SELECT kernel.apply_rls('migration.graph_capture', 'org');
SELECT kernel.grant_import_access('migration.graph_capture');

-- A re-copy of whole collections that no org's intent can stand for: a write whose org the writer could not tell, a write that went
-- around the graph interface, or a collection dropped or renamed. Collection names only: no org, no key.
CREATE TABLE migration.capture_marker (
  seq    bigint PRIMARY KEY,
  txid   bigint NOT NULL,
  epoch  bigint NOT NULL,
  pod    text NOT NULL,
  coll   text NOT NULL CHECK (coll <> ''),
  reason text NOT NULL CHECK (reason IN ('org_unresolved', 'bypass', 'ddl')),
  at     timestamptz NOT NULL
);
CREATE INDEX capture_marker_by_txid ON migration.capture_marker (txid, seq);
CREATE TRIGGER capture_stamp BEFORE INSERT ON migration.capture_marker FOR EACH ROW EXECUTE FUNCTION migration.capture_stamp();

-- The copy's acknowledged (txid, seq) per consumer; it only moves forward (the reader updates it only to a greater pair).
CREATE TABLE migration.capture_cursor (
  consumer  text PRIMARY KEY,
  upto_txid bigint NOT NULL CHECK (upto_txid >= 0),
  upto_seq  bigint NOT NULL CHECK (upto_seq >= 0),
  acked_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

SELECT kernel.register_internal('migration.capture_control');
SELECT kernel.register_internal('migration.capture_heartbeat');
SELECT kernel.register_internal('migration.capture_marker');
SELECT kernel.register_internal('migration.capture_cursor');

ALTER TABLE migration.capture_heartbeat ENABLE ROW LEVEL SECURITY;
CREATE POLICY heartbeat_own ON migration.capture_heartbeat TO pipeshub_connectors, pipeshub_indexing, pipeshub_query
  USING (owner_role = current_user) WITH CHECK (owner_role = current_user AND seen_at = now());
CREATE POLICY heartbeat_read ON migration.capture_heartbeat FOR SELECT TO pipeshub_import USING (true);
SELECT kernel.register_internal_policy('migration.capture_heartbeat', 'heartbeat_own');
SELECT kernel.register_internal_policy('migration.capture_heartbeat', 'heartbeat_read');

-- The backlog for lag and barrier checks. Under forced row security a login that is not the import role reads none of the intents,
-- so a count there would say "nothing pending": this refuses instead of answering 0.
CREATE FUNCTION migration.capture_backlog(p_txid bigint, p_seq bigint)
RETURNS TABLE (pending bigint, first_txid bigint, last_txid bigint, markers bigint)
LANGUAGE plpgsql STABLE SET search_path = pg_catalog, migration, pg_temp AS $fn$
BEGIN
  IF NOT pg_has_role(current_user, 'pipeshub_import', 'USAGE') THEN
    RAISE EXCEPTION 'the capture backlog is read as the import role' USING ERRCODE = '42501';
  END IF;
  RETURN QUERY
    SELECT count(*), min(g.txid), max(g.txid),
           (SELECT count(*) FROM migration.capture_marker m WHERE (m.txid, m.seq) > (p_txid, p_seq))
    FROM migration.graph_capture g WHERE (g.txid, g.seq) > (p_txid, p_seq);
END $fn$;
REVOKE ALL ON FUNCTION migration.capture_backlog(bigint, bigint) FROM PUBLIC;

-- The graph writers are the Python services (connectors, indexing, query); Node and the key-value role write no graph.
GRANT USAGE ON SCHEMA migration TO pipeshub_connectors, pipeshub_indexing, pipeshub_query, pipeshub_import;
GRANT USAGE, SELECT ON SEQUENCE migration.capture_seq TO pipeshub_connectors, pipeshub_indexing, pipeshub_query;
-- A writer appends and reads back its own org's rows (RETURNING seq, txid); it cannot change or delete one.
GRANT SELECT, INSERT ON migration.graph_capture, migration.capture_marker TO pipeshub_connectors, pipeshub_indexing, pipeshub_query;
GRANT SELECT ON migration.capture_control TO pipeshub_connectors, pipeshub_indexing, pipeshub_query, pipeshub_import;
GRANT SELECT, INSERT, UPDATE, DELETE ON migration.capture_heartbeat TO pipeshub_connectors, pipeshub_indexing, pipeshub_query;
GRANT SELECT ON migration.capture_heartbeat TO pipeshub_import;
-- The copy reads everything and keeps its cursor; nothing is deleted before the move is retired (the owner truncates then).
GRANT SELECT ON migration.graph_capture, migration.capture_marker TO pipeshub_import;
GRANT SELECT, INSERT, UPDATE ON migration.capture_cursor TO pipeshub_import;
GRANT EXECUTE ON FUNCTION migration.capture_backlog(bigint, bigint) TO pipeshub_import;
