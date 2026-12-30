-- The key fence (app/config/key_fence.py, libs/secrets/keyFence.ts) records which SECRET_KEY this install's secrets are encrypted
-- with, and every running process keeps a short-lived lease under it naming its own key. Each encrypted write compares the fence in
-- the same statement, so every role that writes a secret reads the fence. Neither holds a secret: the fence is a fingerprint of the
-- key, a lease a fingerprint and a time. Least privilege:
--   connectors          writes the fence (a fresh install's first start creates it: key_fence.ensure_key_fence) and its own leases
--   query, indexing     read the fence; write only their own leases (/services/keyFence/live/<fp8>/<service>-<host>-<pid>)
--   kv                  reads the fence (its one encrypted write, the fleet breaker's key, is fenced)
-- connectors also writes /services/metricsCollection: it re-encrypts that key once in place where released builds stored it as
-- plaintext (app/config/legacy_plaintext.py, run by connectors_main.py), a compare-and-set that enforce refused without this grant.
-- The recovery records (/recovery/: the recover command's audit and quarantine records) and every change of the fence after it is
-- created are node's only (pipeshub_node may write every key), so the recover command runs with the Node API's login.
-- Built on platform_0023's definition (platform_0020's, the record index's keys, the AI mode's endpoint capacities and indexing's
-- conversation redaction intents), which stays.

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
      OR p_key = '/services/keyFence' OR p_key OPERATOR(pg_catalog.~) '^/services/keyFence/live/[^/]+/connectors-'
      OR p_key = '/services/metricsCollection'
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
      OR p_key OPERATOR(pg_catalog.~) '^/services/keyFence/live/[^/]+/indexing-'
      OR (NOT p_write AND (pg_catalog.starts_with(p_key, '/services/recordIndex/catalog/') OR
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
