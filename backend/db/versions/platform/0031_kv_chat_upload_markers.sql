-- A chat upload stores a marker under /services/janitor/chatCancelledUploads/uploads/<org>/ before its first store write
-- (app/services/chat_attachments/cancelled.py::begin_upload), and an upload whose marker was not stored is refused:
--   written by query: the upload route creates the marker, names each stored file in it and deletes it once it has answered
--   settled by connectors: its chatCancelledUploads janitor task erases what an unfinished upload left (it writes every janitor key)
-- Without this grant, in enforce, every chat attachment was refused. Query already reads the prefix, which the upsert needs too, and
-- writes no other janitor key: the task states, the other tasks' intents and this task's own state stay the connectors service's.
-- This replaces platform.kv_may with platform_0030's definition plus query's writes to that prefix; nothing else changes.

CREATE OR REPLACE FUNCTION platform.kv_may(p_key text, p_write boolean) RETURNS boolean
LANGUAGE sql STABLE PARALLEL SAFE AS $$
SELECT CASE current_user
  WHEN 'pipeshub_node' THEN true
  WHEN 'pipeshub_connectors' THEN CASE WHEN p_write THEN
      pg_catalog.starts_with(p_key, '/services/connectors/') OR pg_catalog.starts_with(p_key, '/services/oauth/')
      OR p_key = '/services/toolset-instances' OR pg_catalog.starts_with(p_key, '/services/toolsets/') OR pg_catalog.starts_with(p_key, '/services/oauths/toolsets/')
      OR pg_catalog.starts_with(p_key, '/services/toolset-user-instances/') OR pg_catalog.starts_with(p_key, '/services/toolset-personal-owners/')
      OR pg_catalog.starts_with(p_key, '/services/toolset-tool-rules/') OR pg_catalog.starts_with(p_key, '/services/api-toolsets/')
      OR (pg_catalog.starts_with(p_key, '/services/mcp/') AND NOT pg_catalog.starts_with(p_key, '/services/mcp/accessPolicy/'))
      OR pg_catalog.starts_with(p_key, '/services/softDeletePurge/') OR pg_catalog.starts_with(p_key, '/services/storageRelease/')
      OR pg_catalog.starts_with(p_key, '/services/lateWriteSweep/') OR pg_catalog.starts_with(p_key, '/services/storageMigration/')
      OR pg_catalog.starts_with(p_key, '/services/entityCleanup/') OR pg_catalog.starts_with(p_key, '/services/scopeFields/')
      OR pg_catalog.starts_with(p_key, '/services/demoData/') OR p_key = '/services/deployment'
      OR pg_catalog.starts_with(p_key, '/services/vectordb/embedding_epoch/')
      OR pg_catalog.starts_with(p_key, '/migrations/') OR pg_catalog.starts_with(p_key, 'state:')
      OR pg_catalog.starts_with(p_key, '/services/agentHarness/credentials/') OR p_key = '/services/agentHarness/credentialKeys'
      OR pg_catalog.starts_with(p_key, '/services/controlPlane/credentials/')
      OR p_key IN ('/services/agentHarness/repositoryCache', '/services/harness/revokedReleaseKeys')
      OR pg_catalog.starts_with(p_key, '/services/janitor/')
      OR pg_catalog.starts_with(p_key, '/services/indexing/pointsRepair/')
      OR p_key IN ('/services/licence/affected', '/services/licence/connectors')
      OR pg_catalog.starts_with(p_key, '/services/recordIndex/catalog/') OR pg_catalog.starts_with(p_key, '/services/recordIndex/backfill/')
      OR pg_catalog.starts_with(p_key, '/services/memory_index/watermark/')
      OR p_key = '/services/keyFence' OR p_key OPERATOR(pg_catalog.~) '^/services/keyFence/live/[^/]+/connectors-'
      OR p_key = '/services/metricsCollection'
      OR pg_catalog.starts_with(p_key, '/services/attributeCatalog/') OR pg_catalog.starts_with(p_key, '/services/attributeCoverage/')
      OR pg_catalog.starts_with(p_key, '/services/recordIndex/projector/')
    ELSE NOT (p_key IN ('/services/smtp', '/services/slackBot') OR pg_catalog.starts_with(p_key, '/services/auth/')
              OR pg_catalog.starts_with(p_key, '/services/mcp/accessPolicy/') OR pg_catalog.starts_with(p_key, 'crawl:')) END
  WHEN 'pipeshub_query' THEN CASE WHEN p_write THEN
      p_key = '/services/toolset-instances' OR pg_catalog.starts_with(p_key, '/services/toolsets/') OR pg_catalog.starts_with(p_key, '/services/oauths/toolsets/')
      OR pg_catalog.starts_with(p_key, '/services/toolset-user-instances/') OR pg_catalog.starts_with(p_key, '/services/toolset-personal-owners/')
      OR pg_catalog.starts_with(p_key, '/services/toolset-tool-rules/') OR pg_catalog.starts_with(p_key, '/services/api-toolsets/')
      OR (pg_catalog.starts_with(p_key, '/services/mcp/') AND NOT pg_catalog.starts_with(p_key, '/services/mcp/accessPolicy/'))
      OR pg_catalog.starts_with(p_key, '/services/agents/') OR p_key = '/services/aiModelApiModes'
      OR pg_catalog.starts_with(p_key, '/services/scopeFields/') OR pg_catalog.starts_with(p_key, '/services/vectordb/') OR pg_catalog.starts_with(p_key, 'state:')
      OR pg_catalog.starts_with(p_key, '/services/sandbox/alerts/')
      OR p_key = '/services/aiEndpointCaps'
      OR pg_catalog.starts_with(p_key, '/services/agentHarness/credentials/') OR p_key = '/services/agentHarness/credentialKeys'
      OR pg_catalog.starts_with(p_key, '/services/controlPlane/credentials/')
      OR p_key OPERATOR(pg_catalog.~) '^/services/keyFence/live/[^/]+/query-'
      OR pg_catalog.starts_with(p_key, '/services/janitor/chatCancelledUploads/uploads/')
    ELSE NOT (p_key IN ('/services/smtp', '/services/slackBot') OR pg_catalog.starts_with(p_key, '/services/auth/')
              OR pg_catalog.starts_with(p_key, '/services/mcp/accessPolicy/') OR pg_catalog.starts_with(p_key, 'crawl:')) END
  WHEN 'pipeshub_indexing' THEN NOT platform.kv_admin_or_credential(p_key) AND (
      pg_catalog.starts_with(p_key, 'state:') OR pg_catalog.starts_with(p_key, '/services/scopeFields/') OR pg_catalog.starts_with(p_key, '/services/vectordb/')
      OR pg_catalog.starts_with(p_key, '/services/platform/artifactRollout/membership/') OR pg_catalog.starts_with(p_key, '/services/entityCleanup/')
      OR pg_catalog.starts_with(p_key, '/migrations/class_units_backfill/') OR p_key = '/services/indexing/spendGuard/hmacKey'
      OR pg_catalog.starts_with(p_key, '/migrations/pdf_page_limit_audit')
      OR p_key = '/services/vectorStorage/autotune/rebuildClaim'
      OR pg_catalog.starts_with(p_key, '/services/indexing/pointsRepair/')
      OR pg_catalog.starts_with(p_key, '/services/recordIndex/backfill/')
      OR pg_catalog.starts_with(p_key, '/services/janitor/conversationRecordRedaction/pending/')
      OR pg_catalog.starts_with(p_key, '/services/memory_index/watermark/')
      OR p_key OPERATOR(pg_catalog.~) '^/services/keyFence/live/[^/]+/indexing-'
      OR pg_catalog.starts_with(p_key, '/services/attributeCoverage/') OR pg_catalog.starts_with(p_key, '/services/recordIndex/projector/')
      OR (NOT p_write AND (pg_catalog.starts_with(p_key, '/services/recordIndex/catalog/') OR pg_catalog.starts_with(p_key, '/services/attributeCatalog/') OR
        p_key IN ('/services/secretKeys', '/services/endpoints', '/services/storage', '/services/arangodb', '/services/kafka', '/services/redis',
                  '/services/qdrant', '/services/pgvector', '/services/opensearch', '/services/redis-vector', '/services/aiModels',
                  '/services/aiGateway/identityPolicy', '/services/namedEntities', '/services/metricsCollection', '/services/platform/settings',
                  '/services/file_types/config', '/migrations/kh_listing_state_v1', '/migrations/etcd_to_redis', '/services/indexing/spendGuard',
                  '/services/indexing/parseAdmission', '/services/aiEndpointCaps', '/services/keyFence')
        OR pg_catalog.starts_with(p_key, '/services/janitor/orgPurge/requested/')
        OR p_key OPERATOR(pg_catalog.~) '^/services/connectors/[^/]+/metadataSchemas/')))
  WHEN 'pipeshub_kv' THEN NOT platform.kv_admin_or_credential(p_key) AND (p_key = '/services/indexing/spendGuard/hmacKey' OR (NOT p_write AND p_key IN (
      '/services/aiModels', '/services/secretKeys', '/services/aiGateway/identityPolicy', '/services/metricsCollection', '/migrations/etcd_to_redis',
      '/services/redis', '/services/aiEndpointCaps', '/services/keyFence')))
  ELSE false END $$;
