-- One row per entry and address that the source lists and nobody was given the entry for (services/graph_db/postgres/push_rows.py).
-- ready: the person may have it now, so the source is asked to send the entry again.
CREATE TABLE ingest.ingest_waiting (
  org_id text NOT NULL,
  entry_id text COLLATE "C" NOT NULL,
  address text COLLATE "C" NOT NULL,
  connector_id text NOT NULL,
  entity text NOT NULL,
  ready boolean NOT NULL DEFAULT false,
  PRIMARY KEY (org_id, entry_id, address)
);
CREATE INDEX ingest_waiting_by_source ON ingest.ingest_waiting (org_id, connector_id, entry_id);
CREATE INDEX ingest_waiting_by_address ON ingest.ingest_waiting (org_id, address, entry_id) WHERE NOT ready;
CREATE INDEX ingest_waiting_held ON ingest.ingest_waiting (org_id, connector_id, address) WHERE NOT ready;
CREATE INDEX ingest_waiting_ready ON ingest.ingest_waiting (org_id, connector_id, entry_id) WHERE ready;

SELECT kernel.apply_rls('ingest.ingest_waiting', 'org');

GRANT SELECT, INSERT, UPDATE, DELETE ON ingest.ingest_waiting TO pipeshub_connectors;
