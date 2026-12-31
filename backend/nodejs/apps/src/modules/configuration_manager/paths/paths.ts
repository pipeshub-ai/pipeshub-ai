export const configPaths = {
  secretKeys: '/services/secretKeys',
  metricsCollection: '/services/metricsCollection',
  storageService: '/services/storage',
  connectors: {
    googleWorkspace: {
      base: '/services/connectors/googleWorkspace/',
      credentials: {
        individual:
          '/services/connectors/googleWorkspace/credentials/individual',
        business: '/services/connectors/googleWorkspace/credentials/business',
      },
      config: '/services/connectors/googleWorkspace/oauth/config',
    },
    atlassian: {
      base: '/services/connectors/atlassian/',
      credentials: '/services/connectors/atlassian/credentials',
      config: '/services/connectors/atlassian/config',
    },
    onedrive: {
      base: '/services/connectors/onedrive/',
      config: '/services/connectors/onedrive/config',
    },
    sharepoint: {
      base: '/services/connectors/sharepoint/',
      config: '/services/connectors/sharepoint/config',
    },
  },
  smtp: '/services/smtp',
  auth: {
    base: '/services/auth',
    azureAD: '/services/auth/azureAd',
    google: '/services/auth/google',
    okta: '/services/auth/okta',
    microsoft: '/services/auth/microsoft',
    sso: '/services/auth/sso',
    oauth: '/services/auth/oauth',
    github: '/services/auth/github',
  },
  aiModels: '/services/aiModels',
  aiModelsEmbedding: '/services/aiModels/embedding',
  aiGatewayIdentityPolicy: '/services/aiGateway/identityPolicy',
  // One entry per org: `${mcpAccessPolicy}/${orgId}`.
  mcpAccessPolicy: '/services/mcp/accessPolicy',
  systemPrompts: '/services/systemPrompts',
  // v2 re-runs the same backfill after the BullMQ queue prefix moved from the
  // default `bull` to the hash-tagged `{crawling}` (needed so BullMQ's
  // multi-key Lua scripts stay in one Redis Cluster slot). Jobs written under
  // the old prefix are invisible to both the queue and the worker, so the
  // backfill has to re-create every schedule from its persisted `sync` block.
  connectorSyncScheduledJobsMigrationV2:
    '/migrations/connector_sync_scheduled_jobs_v2',
  chatKbFiltersMigration: '/migrations/chat_kb_filters_v1',
  adminRoleMigration: '/migrations/admin_role_v1',
  documentOrgIdMigration: '/migrations/document_orgid_v1',
  signInMethodsRemovalMigration: '/migrations/sign_in_methods_removal_v1',
  webSearchDuckDuckGoDefaultMigration:
    '/migrations/web_search_duckduckgo_default_v1',
  // written by `python -m app.connectors.sources.custom_source.restore mark`
  customSourcesRestored: '/migrations/custom_sources_restored_v1',
  serviceAccountKindBackfill: '/migrations/service_account_kind_v1',
  // Value: JSON.stringify({ conversationsMigrated, agentConversationsMigrated, ... }).
  // See chat_sessions.migration.ts.
  chatSessionsMigration: '/migrations/chat_sessions_v1',
  // Python-owned flag (backend/python/app/migrations/kb_apps_migration.py) — read-only from Node.
  kbAppsMigrationDone: '/migrations/kb_apps_v1',
  webSearch: '/services/webSearch',
  slackBot: '/services/slackBot',
  db: {
    mongodb: '/services/mongodb',
    arangodb: '/services/arangodb',
    qdrant: '/services/qdrant',
  },
  keyValueStore: {
    redis: '/services/redis',
  },
  broker: {
    kafka: '/services/kafka',
    redisStreams: '/services/redis-streams',
    messageBroker: '/services/message-broker',
  },
  aiBackend: '/services/query',
  endpoint: '/services/endpoints',
  url: {
    auth: '/services/nodejs/auth',
    storage: 'services/nodejs/storage',
    communication: '/services/nodejs/communication',
    iam: '/services/nodejs/iam',
    kb: '/services/nodejs/kb',
    es: '/services/nodejs/es',
    cm: '/services/nodejs/cm',
    frontend: '/services/frontend',
    indexing: '/services/indexing',
    connector: '/services/connector',
    query: '/services/query',
  },
  platform: {
    settings: '/services/platform/settings',
  },
  deployment: '/services/deployment',
  inheritance: '/services/inheritance',
  // Encrypted like secretKeys. Only the harness worker reads workerCredential;
  // only Node reads attemptSigningKeys; verifiers read attemptPublicKeys.
  agentHarness: {
    workerCredential: '/services/agentHarness/workerCredential',
    // SEC-C-10: one credential set per machine role besides the worker's, encrypted like it.
    roleCredentialScrape: '/services/agentHarness/roleCredentials/scrape',
    roleCredentialEgressProxy:
      '/services/agentHarness/roleCredentials/egressProxy',
    roleCredentialSandboxBroker:
      '/services/agentHarness/roleCredentials/sandboxBroker',
    // ADR-KEY-02: what Node seals for each sandbox-plane component, under that component's own key (never SECRET_KEY).
    componentEgressProxy: '/services/agentHarness/components/egressProxy',
    componentSandboxBroker: '/services/agentHarness/components/sandboxBroker',
    attemptSigningKeys: '/services/agentHarness/attemptSigningKeys',
    attemptPublicKeys: '/services/agentHarness/attemptPublicKeys',
    // Per-org conversation retention periods (E7); absent: no automatic expiry.
    sessionRetention: '/services/agentHarness/sessionRetention',
    // Gateway tokens (E2): a keyring of their own; the tool gateway reads gatewayPublicKeys.
    gatewaySigningKeys: '/services/agentHarness/gatewaySigningKeys',
    gatewayPublicKeys: '/services/agentHarness/gatewayPublicKeys',
    // Approval rules per org and agent (P2.6c), and the org entries of an edition's approval-policy sections.
    approvals: '/services/agentHarness/approvals',
    // Org engine profile ceilings (E4a); admission and the worker read them for engine runs.
    engineProfiles: '/services/agentHarness/engineProfiles',
    modelAccess: '/services/agentHarness/modelAccess',
    // Each org's governed-memory policy (P7.3); absent: memory off.
    memory: '/services/agentHarness/memory',
    // WP-63: the worker's repository cache (sizes, use, low disk) for the admins' git hosts screen; the worker writes it.
    repositoryCache: '/services/agentHarness/repositoryCache',
  },
};
