-- The records whose text a redaction removed from the organisation's conversations (`redactRecordText`), one row per record,
-- written before the text is cleared. The deleted-record sweep redacts again only these records in an organisation whose
-- graph holds no record any more (`listRedactedRecordIds`): text written after the delete is then cleared, and a record that
-- is missing only because the graph is still being filled is left. The id is `<org>/<record>`; rows go with the organisation.
CREATE TABLE conversation.redacted_records (
  org_id text NOT NULL,
  id text COLLATE "C" NOT NULL,
  record_id text COLLATE "C" NOT NULL,
  at timestamptz NOT NULL,
  PRIMARY KEY (org_id, id)
);

SELECT kernel.apply_rls('conversation.redacted_records', 'org', p_jobs => true);
-- A store move copies the `redactedRecords` collection here as the import role.
SELECT kernel.grant_import_access('conversation.redacted_records');
GRANT SELECT, INSERT, UPDATE, DELETE ON conversation.redacted_records TO pipeshub_node, pipeshub_jobs;
GRANT SELECT, INSERT, UPDATE, DELETE ON conversation.redacted_records TO pipeshub_import;
