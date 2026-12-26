-- MEM-V2 V1.1 PR 3: the parts layer's registry. One row per content (content_key = hash of author, speaker, original
-- timestamp and text: no scope, no container) and one row per message that holds it. The text stays in the conversation
-- store; scope and audience are read live from it, so project_id/agent_key here are a cached copy for filtering only.
CREATE TABLE harness.memory_parts (
  org_id text NOT NULL,
  content_key text COLLATE "C" NOT NULL,
  part_version_id text COLLATE "C" NOT NULL,
  author_id text COLLATE "C" NOT NULL,
  partition_key text COLLATE "C" NOT NULL,
  speaker text NOT NULL CHECK (speaker IN ('user', 'assistant')),
  said_at bigint NOT NULL,
  zone text,
  origins jsonb NOT NULL DEFAULT '[]'::jsonb,
  registered_at bigint NOT NULL,
  touched_at bigint NOT NULL,
  region text NOT NULL,
  PRIMARY KEY (org_id, content_key)
);
CREATE INDEX memory_parts_by_author ON harness.memory_parts (org_id, author_id);

CREATE TABLE harness.memory_part_holders (
  org_id text NOT NULL,
  session_id text COLLATE "C" NOT NULL,
  message_id text COLLATE "C" NOT NULL,
  content_key text COLLATE "C" NOT NULL,
  part_version_id text COLLATE "C" NOT NULL,
  part_kind text NOT NULL CHECK (part_kind IN ('user', 'answer')),
  content_rev bigint NOT NULL,
  content_hash text NOT NULL,
  author_id text COLLATE "C" NOT NULL,
  suspended boolean NOT NULL,
  project_id text,
  agent_key text,
  region text NOT NULL,
  PRIMARY KEY (org_id, session_id, message_id),
  FOREIGN KEY (org_id, content_key) REFERENCES harness.memory_parts (org_id, content_key) ON DELETE CASCADE
);
CREATE INDEX memory_part_holders_by_content ON harness.memory_part_holders (org_id, content_key);

SELECT kernel.apply_rls('harness.memory_parts', 'org', p_jobs => true);
SELECT kernel.apply_rls('harness.memory_part_holders', 'org', p_jobs => true);
GRANT SELECT, INSERT, UPDATE, DELETE ON harness.memory_parts, harness.memory_part_holders TO pipeshub_node, pipeshub_jobs;
