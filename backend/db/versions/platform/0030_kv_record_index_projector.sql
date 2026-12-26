-- The record index projector (app/modules/record_index/projector.py, run by indexing: app/indexing_main.py through
-- app/modules/indexing/record_index_projector_loop.py) reads and writes three prefixes that platform_0013's matrix does not open to indexing:
--   /services/attributeCatalog/: read, the definitions it projects with (app/modules/attributes/catalog_store.py::GenerationalCatalogStore);
--   /services/attributeCoverage/: read and written, a key marked stale when its epoch moves and cleared after its repair pass
--       (app/modules/attributes/coverage.py::CoverageStore.update, a compare-and-set, which row security checks against the read policy too);
--   /services/recordIndex/projector/: read and written, its watermarks, checkpoints and epochs (app/modules/record_index/projector_state.py).
-- Connectors may now write the projector's keys too: the org purge deletes them with the org's other keys.
-- Without it, in enforce, every projector pass failed at its first read. This replaces platform.kv_may with platform_0029's definition plus
-- those grants; nothing else changes.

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
