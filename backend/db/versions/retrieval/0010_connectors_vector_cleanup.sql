-- The connectors service runs the cleanup sweeps that remove vectors without going through indexing: the orphan-point sweep (points
-- whose record is gone) and the org purge. Both read the org's points through the scroll and filter shapes and delete them in the
-- shape of writes.delete_batch (the points with their text and postings, or a tombstone in HNSW safe mode, and the count change).
-- Row security still holds it to the org in app.org_id. It inserts no point, group or membership.
GRANT SELECT, DELETE ON retrieval.points, retrieval.point_text, retrieval.postings TO pipeshub_connectors;
-- The delete locks its victims first (SELECT ... FOR UPDATE, so a writer holding one is waited for), and a row lock needs UPDATE;
-- PostgreSQL has no lock-only privilege, and a column-level grant is refused by check 38.
GRANT UPDATE ON retrieval.points TO pipeshub_connectors;
GRANT SELECT ON retrieval.point_groups, retrieval.group_members TO pipeshub_connectors;
GRANT SELECT, INSERT ON retrieval.point_tombstones TO pipeshub_connectors;
-- the deletes record the count and term-frequency change (the postings trigger writes lexical_term_delta as the deleting role)
GRANT INSERT ON retrieval.lexical_df_delta, retrieval.lexical_term_delta TO pipeshub_connectors;
