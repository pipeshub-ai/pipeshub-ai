-- Whether a citation's source still says what it quotes (`citation_verifications`), one row per citation, written by the
-- verifier only and conditionally on the row it read (its `version`, set here, and its `verified_revision`), so a slower
-- check never overwrites a newer result. A failed read moves only the attempt columns. A citation with no row is
-- unverified. Ids, a status, the source's revision token and which checks passed; no text of the citation or its source.
-- Times are this server's clock. The id is `<org>:<citation>`; rows go with the organisation.
CREATE TABLE conversation.citation_verifications (
  org_id text NOT NULL,
  id text COLLATE "C" NOT NULL,
  citation_id text COLLATE "C" NOT NULL,
  status text NOT NULL CHECK (status IN ('unverified', 'verified', 'moved', 'changed', 'source_gone', 'unreachable', 'unverifiable')),
  last_verified_at timestamptz,
  verified_revision text,
  checks jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(checks) = 'array' AND NOT jsonb_path_exists(checks,
    '$[*] ? (!(@.step == "ready" || @.step == "exists" || @.step == "revision" || @.step == "block_hash" || @.step == "quote"))')),
  policy_mode text NOT NULL CHECK (policy_mode IN ('on_event', 'immutable', 'authority', 'ttl')),
  policy_max_age_ms bigint CHECK (policy_max_age_ms >= 0),
  last_attempt_at timestamptz,
  last_attempt_status text CHECK (last_attempt_status IN ('verified', 'moved', 'changed', 'source_gone', 'unreachable', 'unverifiable')),
  version bigint NOT NULL CHECK (version >= 1),
  PRIMARY KEY (org_id, id)
);

SELECT kernel.apply_rls('conversation.citation_verifications', 'org', p_jobs => true);
-- A store move copies the `citationVerifications` collection here as the import role.
SELECT kernel.grant_import_access('conversation.citation_verifications');
GRANT SELECT, INSERT, UPDATE, DELETE ON conversation.citation_verifications TO pipeshub_node, pipeshub_jobs;
GRANT SELECT, INSERT, UPDATE, DELETE ON conversation.citation_verifications TO pipeshub_import;
