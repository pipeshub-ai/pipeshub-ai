-- The rows a custom source keeps beside the graph (app/services/graph_db/postgres/ingest_rows.py). Typed columns, not JSON documents:
-- row-level security keeps an index on a JSON expression from being used, so every lookup would read the whole org.
CREATE SCHEMA IF NOT EXISTS ingest;

-- One row per item, container and group. A repeat of unchanged items rewrites round, session, updated_at and last_request_id on every
-- row: none of them is indexed and half of each page is left free, so those updates stay in place (HOT).
CREATE TABLE ingest.ingest_ledger (
  org_id text NOT NULL,
  id text COLLATE "C" NOT NULL,
  connector_id text NOT NULL,
  entity text NOT NULL,
  external_id text COLLATE "C" NOT NULL,
  kind text,
  state text NOT NULL DEFAULT 'undefined',
  version bigint,
  access_version bigint,
  delete_version bigint,
  content_digest text NOT NULL DEFAULT '',
  body_digest text NOT NULL DEFAULT '',
  access_digest text NOT NULL DEFAULT '',
  list_digest text NOT NULL DEFAULT '',
  last_change_digest text NOT NULL DEFAULT '',
  grant_count bigint NOT NULL DEFAULT 0,
  inherit_from text NOT NULL DEFAULT 'none',
  pending_inherit_from text,
  combine text NOT NULL DEFAULT 'any',
  pending_combine text,
  container text COLLATE "C",
  parent text COLLATE "C",
  pending_container text COLLATE "C",
  pending_parent text COLLATE "C",
  access_state text NOT NULL DEFAULT 'ok',
  list_job text,
  job_target text,
  schema_version bigint,
  last_error text,
  round bigint NOT NULL DEFAULT 0,
  session text,
  swept_round bigint,
  restore_id text,
  access_clients jsonb NOT NULL DEFAULT '[]',
  content_clients jsonb NOT NULL DEFAULT '[]',
  delete_client_id text,
  last_request_id text,
  expires_at bigint,
  updated_at bigint,
  content_tag text,
  problem text,
  problem_since bigint,
  retry_at bigint,
  adds_due boolean NOT NULL DEFAULT false,
  old_text boolean NOT NULL DEFAULT false,
  -- when an unfinished row last moved, for the listings of those; NULL on every other row, so that an ordinary write
  -- changes no indexed column and is still made in place
  due_since bigint GENERATED ALWAYS AS (coalesce(updated_at, 0) + NULLIF((state = 'deleting' OR list_job IS NOT NULL OR pending_container IS NOT NULL OR pending_parent IS NOT NULL)::integer, 0) - 1) STORED,
  PRIMARY KEY (org_id, id)
) WITH (fillfactor = 50, autovacuum_vacuum_scale_factor = 0.05, autovacuum_analyze_scale_factor = 0.02);

-- the walk of one source; these columns never change.
-- The predicates of this index and the next are true of every row. They are there so that only a statement that names the
-- column can use them: rows found by id then have the primary key and nothing else. Without them a planner that takes an
-- organization for small (its statistics are older than its rows) reads every row the organization has to find a few.
CREATE INDEX ingest_ledger_by_source ON ingest.ingest_ledger (org_id, connector_id, entity, id) WHERE entity IS NOT NULL;
-- a row named by the caller's id (a pending place); an external id is at most 2,400 bytes, which fits an index entry
CREATE INDEX ingest_ledger_by_external_id ON ingest.ingest_ledger (org_id, connector_id, entity, external_id)
  WHERE external_id IS NOT NULL;
-- unfinished and expiring rows only
CREATE INDEX ingest_ledger_deleting ON ingest.ingest_ledger (org_id, connector_id, id) WHERE state = 'deleting';
CREATE INDEX ingest_ledger_list_job ON ingest.ingest_ledger (org_id, connector_id, id) WHERE list_job IS NOT NULL;
-- what is under a container or an item: one seek per parent, in id order (children, count_below, depth_below)
CREATE INDEX ingest_ledger_container ON ingest.ingest_ledger (org_id, connector_id, container, id) WHERE container IS NOT NULL;
CREATE INDEX ingest_ledger_parent ON ingest.ingest_ledger (org_id, connector_id, parent, id) WHERE parent IS NOT NULL;
CREATE INDEX ingest_ledger_pending_container ON ingest.ingest_ledger (org_id, connector_id, pending_container, id) WHERE pending_container IS NOT NULL;
CREATE INDEX ingest_ledger_pending_parent ON ingest.ingest_ledger (org_id, connector_id, pending_parent, id) WHERE pending_parent IS NOT NULL;
CREATE INDEX ingest_ledger_uses_all ON ingest.ingest_ledger (org_id, connector_id)
  WHERE (combine = 'all' OR pending_combine = 'all') AND state NOT IN ('deleted', 'swept');
-- page_due("move"): the two indexes above answer a lookup by the place's id, not the org's whole list
CREATE INDEX ingest_ledger_moving ON ingest.ingest_ledger (org_id, connector_id, id) WHERE pending_container IS NOT NULL OR pending_parent IS NOT NULL;
-- what GET /problems lists
CREATE INDEX ingest_ledger_problem ON ingest.ingest_ledger (org_id, connector_id, id)
  WHERE state IN ('live', 'undefined') AND (problem IS NOT NULL OR access_state = 'unresolved');
-- items whose earlier text may still be read while the new one waits to be indexed: read with every change of access
CREATE INDEX ingest_ledger_old_text ON ingest.ingest_ledger (org_id, connector_id, id) WHERE old_text;
-- page_due, longest waiting first
CREATE INDEX ingest_ledger_deleting_due ON ingest.ingest_ledger (org_id, due_since, id) WHERE state = 'deleting';
CREATE INDEX ingest_ledger_deleting_due_by_source ON ingest.ingest_ledger (org_id, connector_id, due_since, id) WHERE state = 'deleting';
CREATE INDEX ingest_ledger_list_job_due ON ingest.ingest_ledger (org_id, due_since, id) WHERE list_job IS NOT NULL;
CREATE INDEX ingest_ledger_list_job_due_by_source ON ingest.ingest_ledger (org_id, connector_id, due_since, id) WHERE list_job IS NOT NULL;
CREATE INDEX ingest_ledger_move_due ON ingest.ingest_ledger (org_id, due_since, id) WHERE pending_container IS NOT NULL OR pending_parent IS NOT NULL;
CREATE INDEX ingest_ledger_move_due_by_source ON ingest.ingest_ledger (org_id, connector_id, due_since, id) WHERE pending_container IS NOT NULL OR pending_parent IS NOT NULL;
CREATE INDEX ingest_ledger_retry ON ingest.ingest_ledger (org_id, retry_at, id) WHERE retry_at IS NOT NULL;
CREATE INDEX ingest_ledger_retry_by_source ON ingest.ingest_ledger (org_id, connector_id, retry_at, id) WHERE retry_at IS NOT NULL;
CREATE INDEX ingest_ledger_expires ON ingest.ingest_ledger (org_id, expires_at, id) WHERE expires_at IS NOT NULL;

-- what rarely changes and can be long, under the ledger row's id
CREATE TABLE ingest.ingest_details (
  org_id text NOT NULL,
  id text COLLATE "C" NOT NULL,
  connector_id text NOT NULL,
  attributes jsonb,
  facts jsonb,
  PRIMARY KEY (org_id, id)
);
CREATE INDEX ingest_details_by_source ON ingest.ingest_details (org_id, connector_id, id);

CREATE TABLE ingest.ingest_sessions (
  org_id text NOT NULL,
  connector_id text NOT NULL,
  session_id text NOT NULL,
  sync_id text NOT NULL,
  state text NOT NULL,
  round bigint NOT NULL,
  created_at bigint NOT NULL,
  counts jsonb NOT NULL DEFAULT '{}',
  hold_id text,
  expires_at bigint,
  PRIMARY KEY (org_id, connector_id, session_id)
);

CREATE INDEX ingest_sessions_expires ON ingest.ingest_sessions (org_id, expires_at, session_id) WHERE expires_at IS NOT NULL;

CREATE TABLE ingest.ingest_uploads (
  org_id text NOT NULL,
  upload_id text COLLATE "C" NOT NULL,
  connector_id text NOT NULL,
  owner_id text NOT NULL,
  state text NOT NULL,
  created_at bigint NOT NULL,
  updated_at bigint NOT NULL,
  document_id text,
  file_name text,
  size bigint,
  sha256 text,
  list_count bigint,
  link_until bigint,
  PRIMARY KEY (org_id, upload_id)
);
CREATE INDEX ingest_uploads_by_source ON ingest.ingest_uploads (org_id, connector_id, upload_id);
-- clean-up reads only uploads that are not kept
CREATE INDEX ingest_uploads_unfinished ON ingest.ingest_uploads (org_id, updated_at, upload_id) WHERE state <> 'kept';
-- what is still open, counted against the limit of a source and of the org
CREATE INDEX ingest_uploads_open ON ingest.ingest_uploads (org_id, connector_id, upload_id) WHERE state NOT IN ('kept', 'removing');

SELECT kernel.apply_rls('ingest.ingest_ledger', 'org');
SELECT kernel.apply_rls('ingest.ingest_details', 'org');
SELECT kernel.apply_rls('ingest.ingest_sessions', 'org');
SELECT kernel.apply_rls('ingest.ingest_uploads', 'org');

-- the connectors service alone writes a custom source
GRANT USAGE ON SCHEMA ingest TO pipeshub_connectors;
GRANT SELECT, INSERT, UPDATE, DELETE ON ingest.ingest_ledger, ingest.ingest_details, ingest.ingest_sessions, ingest.ingest_uploads TO pipeshub_connectors;
