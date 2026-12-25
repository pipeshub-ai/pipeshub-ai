-- MEM-V2 V1.3: the memory projector's change sequence per partition. The row whose content_key is '' is the partition's
-- own: its seq is the partition's sequence, floor the sequence of its last reset. Every other row is a content (a hash,
-- never text) and the sequence of its last change. A mark increments the partition row and writes its contents in one
-- transaction, so the row lock orders marks of one partition and a reader that sees seq n sees every content marked at it.
CREATE TABLE harness.memory_index_feed (
  org_id text NOT NULL,
  partition_key text COLLATE "C" NOT NULL,
  content_key text COLLATE "C" NOT NULL,
  seq bigint NOT NULL,
  floor bigint NOT NULL DEFAULT 0,
  region text NOT NULL,
  PRIMARY KEY (org_id, partition_key, content_key)
);
CREATE INDEX memory_index_feed_by_seq ON harness.memory_index_feed (org_id, partition_key, seq);

SELECT kernel.apply_rls('harness.memory_index_feed', 'org', p_jobs => true);
GRANT SELECT, INSERT, UPDATE, DELETE ON harness.memory_index_feed TO pipeshub_node, pipeshub_jobs;
