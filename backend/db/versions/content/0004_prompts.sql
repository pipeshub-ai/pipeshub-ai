-- The prompt library: one row per saved prompt. Publishing changes `visibility`; there is no copy.
CREATE TABLE content.prompts (
  org_id text NOT NULL,
  id content.oid24 NOT NULL,
  created_by content.oid24 NOT NULL,
  title text NOT NULL,
  content text NOT NULL,
  visibility text NOT NULL DEFAULT 'private' CHECK (visibility IN ('private', 'org')),
  created_at timestamptz NOT NULL,
  updated_at timestamptz NOT NULL,
  PRIMARY KEY (org_id, id)
);
CREATE INDEX prompts_by_creator ON content.prompts (org_id, created_by, updated_at DESC, id DESC);
CREATE INDEX prompts_published ON content.prompts (org_id, updated_at DESC, id DESC) WHERE visibility = 'org';

SELECT kernel.apply_rls('content.prompts', 'org');
SELECT kernel.grant_import_access('content.prompts');

GRANT SELECT, INSERT, UPDATE, DELETE ON content.prompts TO pipeshub_node;
GRANT SELECT, INSERT, UPDATE, DELETE ON content.prompts TO pipeshub_import;
