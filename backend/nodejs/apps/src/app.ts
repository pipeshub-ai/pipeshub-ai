// The edition seam loads first: an edition's schemas register their model names
// (org, users) before any shared module imports a schema with the same name.
import {
  PERSON_TEXT_ROUTES,
  personTextJsonBody,
} from './libs/middlewares/person-text-body.middleware';
import './config';
import express, {
  Express,
  NextFunction,
  Request,
  Response,
  Router,
} from 'express';
import { dependencyHealth } from './modules/agent-harness/ops/dependency-health';
import path from 'path';
import { randomUUID } from 'crypto';
import cors from 'cors';
import { corsOptions } from './libs/middlewares/cors.options';
import http from 'http';
import { Container } from 'inversify';
import { Logger } from './libs/services/logger.service';
import { useRateLimitCache } from './libs/middlewares/shared-rate-limit-store';
import { useNotificationExtensions } from './modules/notification/registry/extensions';
import { useClientAssertionReplayStore } from './modules/oauth_provider/services/client_assertion';
import { useRunClaims } from './modules/enterprise_search/utils/run-claim';
import { ICacheService } from './libs/services/cache/cacheService.interface';
import { ensureSessionClock } from './libs/utils/session-clock';
import { setHeldRecordGuard } from './libs/utils/session-ended-marker';
import {
  announceSessionEndReplay,
  stopSessionEndReplay,
  withdrawSessionEndReplayAnnouncement,
  erasedByNow,
  startSessionEndReplay,
} from './libs/utils/session-end-replay';
import {
  createHealthRouter,
  watchServiceOutages,
} from './modules/tokens_manager/routes/health.routes';
import { createBuildInfoRouter } from './modules/tokens_manager/routes/build-info.routes';
import {
  HEALTH_LIVE_PATH,
  livenessHandler,
} from './modules/tokens_manager/routes/health-live.route';
import {
  HEALTH_READY_PATH,
  createReadinessGate,
  localServices,
  readinessHandler,
} from './modules/tokens_manager/routes/health-ready.route';
import {
  isFirstApiProcess,
  reloadInOtherProcesses,
} from './libs/services/api-processes';
import { HttpDrain, trackRequests } from './libs/services/http-drain';
import { ConfigService } from './modules/tokens_manager/services/cm.service';
import { createCodeGraphRouter } from './modules/enterprise_search/routes/code-graph.routes';
import { createCodingSessionsRouter } from './modules/coding_sessions/routes/coding_sessions.routes';
import { createLocalReposRouter } from './modules/local_repos/routes/local_repos.routes';
import { createGraphViewRouter } from './modules/enterprise_search/routes/graph-view.routes';
import {
  createDataExplorerRouter,
  dataExplorerEnabled,
} from './modules/data_explorer/routes/data-explorer.routes';
import {
  ErrorMiddleware,
  isMalformedPathError,
} from './libs/middlewares/error.middleware';
import { OAuthTokenService } from './modules/oauth_provider/services/oauth_token.service';
import {
  registerOAuthTokenService,
  resolveOAuthTokenService,
} from './libs/services/oauth-token-service.provider';
import { requestContextMiddleware } from './libs/middlewares/request.context';
import { accessLog } from './libs/middlewares/access-log.middleware';
import { pageForItsDataAddress } from './libs/middlewares/page-data-address.middleware';
import { precompressedStatic } from './libs/middlewares/precompressed-static.middleware';
import {
  HEADER_CHANNEL,
  HEADER_REQUEST_ID,
  injectRequestHeaders,
  runWithRequestContext,
  newSystemRoot,
  sanitizeRootId,
} from './libs/context/request-context';
import {
  loadPlugins,
  pluginHttpMiddlewares,
  pluginRouters,
  shutdownPlugins,
  startPlugins,
} from './libs/plugins';
import {
  configureEnvelopeFromSecret,
  configureInbox,
} from './libs/context/envelope';
import { PgInbox } from './libs/services/consumer-inbox';
import { AuthTokenService } from './libs/services/authtoken.service';
import { TokenScopes } from './libs/enums/token-scopes.enum';
import { useRunTokenMinter } from './libs/services/token-class';
import {
  OutboxDispatcher,
  startOutboxDispatchers,
} from './libs/services/outbox/outbox.dispatcher';
import {
  JanitorRunner,
  buildJanitorTasks,
  janitorDisabled,
  kvLeaseFactory,
  readRetention,
  setJanitorRetentionReader,
  type JanitorKv,
} from './libs/services/janitor';
import { docStore } from './libs/repositories/store-select';
import { IMessageProducer } from './libs/types/messaging.types';
import { xssSanitizationMiddleware } from './libs/middlewares/xss-sanitization.middleware';
import { operatorKeyGuardMiddleware } from './libs/middlewares/operator-key-guard.middleware';

import {
  isPlaceholderSecretKey,
  loadConfigurationManagerConfig,
} from './modules/configuration_manager/config/config';
import {
  refusePublishedKeyOnNewStore,
  ringSecret,
  SECRET_KEY_ENV,
} from './libs/encryptor/secret-key-ring';
import { MigrationService } from './modules/configuration_manager/services/migration.service';
import { createOAuthRouter } from './modules/tokens_manager/routes/oauth.routes';
import { createProcessMetricsServer } from './libs/services/process-metrics';
import { KeyValueStoreService } from './libs/services/keyValueStore.service';
import {
  forgetMarksAfterRestore,
  OlderReleaseRepair,
} from './modules/user_management/services/restored-marks.service';
import { getOrgRepository } from './libs/repositories/org';
import type { SetupTokenService } from './modules/user_management/services/setup-token.service';
import { withDeadline } from './modules/storage/utils/call-deadline';
import {
  assertOpensDataEdition,
  enforceDataEdition,
} from './libs/config/data-edition';
import {
  etcdCopiedEarlier,
  etcdNotCompared,
  etcdCopy,
  etcdNotCopied,
  recordEtcdCopy,
  recordStores,
  declinesEtcd,
  pendingMoveCode,
  checkStores,
  StoreRecordRefused,
} from './libs/config/store-record';
import {
  appStart,
  emptyInstallRefusal,
  emptyStartAccepted,
  printedCode,
  acceptAtStart,
  waitForOtherStart,
  holdsNoSettings,
  isExistingInstall,
} from './libs/config/empty-redis-guard';
import { configPaths } from './modules/configuration_manager/paths/paths';
import { installOrgErase } from './modules/user_management/services/org-erase.boot';
import type { EntitiesEventProducer } from './modules/user_management/services/entity_events.service';
// Import shared symbols from `./config` rather than `./modules/*` directly.
import {
  createStorageRouter,
  StorageContainer,
  createConnectorRouter,
  explainRateLimiterOnceReady,
  TokenManagerContainer,
  createUserRouter,
  createUserGroupRouter,
  createOrgRouter,
  UserManagerContainer,
  AuthServiceContainer,
  createUserAccountRouter,
  createOrgAuthConfigRouter,
  MailServiceContainer,
  createMailServiceRouter,
  createSupportRouter,
  createFeedbackRouter,
  EnterpriseSearchAgentContainer,
  createConversationalRouter,
  createSemanticSearchRouter,
  createRetrieveRouter,
  createAgentConversationalRouter,
  createChatSpeechRouter,
  KnowledgeBaseContainer,
  createKnowledgeBaseRouter,
  ConfigurationManagerContainer,
  createConfigurationManagerRouter,
  createWorkspaceAuthRouter,
  createFeatureFlagRouter,
  createOrgConfigRouter,
  createRequestRouter,
  createDelegationRouter,
  OAuthAppsContainer,
  createOAuthAppsRouter,
  editionBoot,
  conversationEdition,
  dataExplorerAccess,
  dynamicClientOrg,
  harnessEdition,
  orgLifecycleHook,
  scopedTokenGuard,
} from './config';
import { installOrgLifecycle } from './libs/org-lifecycle';
import type { EditionContainers } from './libs/edition/edition-boot';
import { setSeatGuard } from './libs/edition/seat-guard';
import { setSignInGate } from './libs/edition/sign-in-gate';
import { setStorageReplicaProblemReader } from './modules/storage/utils/replicas';
import { NotificationContainer } from './modules/notification/container/notification.container';
import { NotificationConsumer } from './modules/notification/service/notification.consumer';
import { MailConsumer } from './modules/mail/services/mail.consumer';
import { MailSenderService } from './modules/mail/services/mail.sender.service';
import { BrokerTopic } from './libs/types/messaging.types';
import { createNotificationRouter } from './modules/notification/routes/notification.routes';
import { createOpenAIModelsRouter } from './modules/configuration_manager/routes/openai_models.routes';
import { createOpenAICompatRouter } from './modules/openai_compat/routes/openai_compat.routes';
import {
  loadAppConfig,
  AppConfig,
} from './modules/tokens_manager/config/config';
import { NotificationService } from './modules/notification/service/notification.service';
import { DesktopProxySocketGateway } from './modules/desktop_proxy/socket/desktop-proxy.gateway';
import { DesktopProxyContainer } from './modules/desktop_proxy/container/desktop-proxy.container';
import { createDesktopProxyRouter } from './modules/desktop_proxy/routes/desktop-proxy.routes';
import { registerDesktopPresence } from './libs/services/desktop-presence.provider';
import { createInternalRouteGuardFromEnv } from './libs/middlewares/internal-route-guard.middleware';
import {
  createGlobalRateLimiter,
  useCallerKeys,
  createSlackEventsRateLimiter,
  slackEventsRateLimitPerMinute,
} from './libs/middlewares/rate-limit.middleware';
import {
  applyApiDocsCsp,
  applyDocumentCsp,
  securityHeaderPolicy,
  securityHeaders,
  SecurityHeaderPolicy,
  ShellScriptHashes,
} from './libs/middlewares/security-headers';
import { hardenedProfile } from './libs/utils/security-profile';
import { createCspReportRouter } from './libs/middlewares/csp-report';
import { ApiDocsContainer } from './modules/api-docs/docs.container';
import { createApiDocsRouter } from './modules/api-docs/docs.routes';
import { sourceFontsFallback } from './modules/api-docs/source-fonts';
import { CrawlingManagerContainer } from './modules/crawling_manager/container/cm_container';
import createCrawlingManagerRouter from './modules/crawling_manager/routes/cm_routes';
import { CrawlingSchedulerService } from './modules/crawling_manager/services/crawling_service';
import {
  checkAndMigrateIfNeeded,
  copyOutsideNamespaceWarning,
  MIGRATION_FLAG_KEY,
  MigrationConfig,
  type MigrationResult,
  unfinishedCopyMessage,
  unreadableOutsideNamespaceWarning,
  EtcdLost,
  etcdSilentMessage,
  withEtcdReason,
  KVStoreMigrationService,
  type CopiedOutside,
} from './libs/keyValueStore/migration/kvStoreMigration.service';
import { StoreType } from './libs/keyValueStore/constants/KeyValueStoreType';
import { createTeamsRouter } from './modules/user_management/routes/teams.routes';
import { OAuthProviderContainer } from './modules/oauth_provider/container/oauth.provider.container';
import { createOAuthProviderRouter } from './modules/oauth_provider/routes/oauth.provider.routes';
import { createAgentRegistrationRouter } from './modules/oauth_provider/routes/agent-registration.routes';
import { createOAuthClientsRouter } from './modules/oauth_provider/routes/oauth.clients.routes';
import { createServiceAccountsRouter } from './modules/user_management/routes/service-accounts.routes';
import { createServiceTokenRouter } from './modules/oauth_provider/routes/service-token.routes';
import { ServiceAccountsService } from './modules/user_management/services/service-accounts.service';
import { ServiceTokenService } from './modules/oauth_provider/services/service-token.service';
import { createPatRouter } from './modules/oauth_provider/routes/pat.routes';
import {
  createAuthMdRouter,
  createOIDCDiscoveryRouter,
} from './modules/oauth_provider/routes/oid.provider.routes';
import {
  resolveMessageBrokerConfig,
  ensureMessageTopicsExist,
  REQUIRED_TOPICS,
} from './libs/services/message-broker.factory';
import { ToolsetsContainer } from './modules/toolsets/container/toolsets.container';
import { createToolsetsRouter } from './modules/toolsets/routes/toolsets_routes';
import { SkillsContainer } from './modules/skills/container/skills.container';
import { createSkillsRouter } from './modules/skills/routes/skills.routes';
import { createPromptLibraryRouter } from './modules/prompt_library/routes/prompt.routes';
import {
  noStoreForRefusedBodies,
  whenDashboardsAreOn,
} from './modules/dashboards/feature';
import {
  createDashboardsRouter,
  DASHBOARDS_API_PREFIX,
} from './modules/dashboards/routes/dashboards.routes';
import {
  createPinsRouter,
  PINS_API_PREFIX,
} from './modules/pins/routes/pins.routes';
import { McpServersContainer } from './modules/mcp_servers/container/mcp_servers.container';
import { ApiToolsetsContainer } from './modules/api_toolsets/container/api_toolsets.container';
import { createApiToolsetsRouter } from './modules/api_toolsets/routes/api_toolsets.routes';
import { createMcpServersRouter } from './modules/mcp_servers/routes/mcp_servers.routes';
import {
  createMcpClientMetadataHandler,
  MCP_CLIENT_METADATA_PATH,
} from './modules/mcp_servers/routes/mcp_client_metadata';
import { CONVERSATION_TYPES } from './modules/enterprise_search/services/conversation/conversation.types';
import { IConversationGuards } from './modules/enterprise_search/services/conversation/http/conversation-guards';
import { ConversationEditionContainers } from './modules/enterprise_search/services/conversation/conversation-edition';
import {
  drainRuns,
  stopAllRuns,
} from './modules/enterprise_search/utils/active-runs';
import { ProjectsContainer } from './modules/projects/container/project.container';
import { createProjectsRouter } from './modules/projects/routes/project.routes';
import { createArtifactsRouter } from './modules/artifacts/routes/artifacts.routes';
import { createMCPRouter } from './modules/mcp/routes/mcp.routes';
import { mcpJsonBodyParser } from './modules/mcp/middlewares/mcp-body.middleware';
import { createIngestDoor, pushCaller } from './modules/custom_source/routes';
import { createCredentialRouter } from './modules/custom_source/credential.routes';
import { createAdminRouter } from './modules/custom_source/admin.routes';
import { getOAuthAppRepository } from './libs/repositories/oauth-app';
import type { OAuthAppService } from './modules/oauth_provider/services/oauth.app.service';
import { isCustomSourcesEnabled } from './modules/custom_source/feature';
import type { AuthMiddleware } from './libs/middlewares/auth.middleware';
import { releaseOnClientClose } from './libs/utils/release-on-close';
import {
  MAX_SLACK_EVENT_BODY_BYTES,
  declaresOversizedSlackEvent,
  refuseOversizedSlackEvent,
} from './integrations/slack-bot/src/utils/event-body';
// Side-effect import: registers edition-specific Redis providers for this process.
import './redisProviders';
import { EncryptionService } from './libs/encryptor/encryptor';
import { keepKeyFenceLease } from './libs/secrets/keyFence';
import {
  bootMessage,
  causedByUnreadable,
  unreadableBootKeys,
} from './libs/secrets/bootKeys';
import { AGENT_HARNESS_INTERNAL_PREFIX } from './modules/agent-harness/transport/internal-routes';
import { AGENT_HARNESS_AUTHORITY } from './modules/agent-harness/binders/tokens';
import type { HarnessAuthority } from './modules/agent-harness/application/harness-authority';
import { startMetricsCredentialFile } from './modules/agent-harness/transport/metrics-credential-file';
import { PRINCIPAL_DEACTIVATION } from './modules/agent-harness/application/principal-deactivation';
import {
  createAgentHarnessInternalApp,
  InternalListenerConfig,
  internalListenerConfig,
  internalListenerWanted,
  internalRoutesElsewhere,
} from './modules/agent-harness/transport/internal-listener';
import {
  applyReadLimits,
  boundedServer,
  PUBLIC_READ_LIMITS,
} from './modules/agent-harness/transport/read-limits';
import {
  createAgentHarnessSessionRouter,
  createChatHarnessSessionRouter,
  useRunChatModelGate,
} from './modules/agent-harness/transport/session-routes';
import { requireChatModelForRunIn } from './modules/enterprise_search/utils/default-chat-model';
import { createAgentConfigRouter } from './modules/agent-harness/transport/agent-config-routes';
import {
  AGENT_HARNESS_API_PREFIX,
  harnessNamespaceUnmatched,
  harnessNamespaceWhileOff,
  whenHarnessSwitchedOn,
} from './modules/agent-harness/transport/harness-switch';
import { agentHarnessSwitchedOn } from './modules/agent-harness/config';
import {
  AGENT_HARNESS_RUNS_PREFIX,
  createAgentHarnessRunsRouter,
} from './modules/agent-harness/transport/run-list-routes';
import {
  AGENT_HARNESS_ADMIN_PREFIX,
  createAgentHarnessAdminRouter,
} from './modules/agent-harness/transport/admin-routes';
import {
  MEMORIES_PREFIX,
  createMemoryRouter,
} from './modules/agent-harness/transport/memory-routes';
import {
  INBOX_PREFIX,
  createInboxRouter,
} from './modules/agent-harness/transport/inbox-routes';
import {
  mountEditionRouters,
  type HarnessEdition,
} from './modules/agent-harness/edition';
import {
  MODEL_ACCOUNTS_PREFIX,
  createModelAccountRouter,
} from './modules/agent-harness/transport/model-account-routes';
import {
  ENGINE_ACCOUNTS_PREFIX,
  createEngineSignInRouter,
} from './modules/agent-harness/transport/engine-signin-routes';
import {
  CONTROL_PLANE_API_PREFIX,
  CONTROL_PLANE_INTERNAL_BINDINGS_PREFIX,
  CONTROL_PLANE_ME_CAPABILITIES_PATH,
  createControlPlaneAdminRouter,
  createInternalBindingRouter,
  createMeCapabilitiesRouter,
} from './modules/control-plane';
import { createResolvedTurnGuard } from './modules/agent-harness/transport/resolved-turn-header';
import {
  SCHEDULES_PREFIX,
  TRIGGERS_PREFIX,
  createScheduleRouter,
  createTriggerRouter,
  triggerRawBody,
} from './modules/agent-harness/transport/schedule-routes';
import {
  PUBLICATIONS_PREFIX,
  createPublicationRouter,
} from './modules/agent-harness/transport/publication-routes';
import {
  CAPABILITY_SYNC_PATH,
  createHarnessCapabilitySyncRouter,
} from './modules/agent-harness/transport/capability-sync-routes';
import {
  RedisConnectionProviderFactory,
  checkRedisEvictionPolicy,
  closeAllRedisProviders,
  getPreparedRedisProvider,
} from './libs/services/redis/connectionProviderFactory';
import type { IRedisConnectionProvider } from './libs/services/redis/connectionProvider.interface';

/**
 * How long a stopping process waits for the requests it accepted, unless
 * SHUTDOWN_DRAIN_MS says otherwise. The image's process monitor gives the
 * workers up to 40 s of the container's 60 s grace before it signals Node, so
 * this, the answers' stop after it and the disposals fit in the rest. Keep
 * SHUTDOWN_DRAIN_MS under the platform's grace period.
 */
const DEFAULT_SHUTDOWN_DRAIN_MS = 10_000;
// Answers still running after the drain are stopped, saving what they have, within this.
const RUN_STOP_MS = 5_000;
// A schedule-repair pass gets at most this before the drain starts (the default drain time): waiting a whole
// longer drain for it as well could run past the platform's grace period.
const SCHEDULE_REPAIR_WAIT_MS = 10_000;

const shutdownDrainMs = (): number => {
  const configured = Number.parseInt(process.env.SHUTDOWN_DRAIN_MS ?? '', 10);
  return configured >= 0 ? configured : DEFAULT_SHUTDOWN_DRAIN_MS;
};

const loggerConfig = {
  service: 'Application',
};

const SCHEDULE_REPAIR_INTERVAL_MS = 60 * 60 * 1000;
const HOLD_REPAIR_INTERVAL_MS = 60 * 1000;

/**
 * SEC-AZ-08: deactivating a person (a user-module route) stops their harness
 * runs and schedules through the harness's own service.
 */
export function shareUserDeactivation(from: Container, to: Container): void {
  if (!from.isBound(PRINCIPAL_DEACTIVATION) || to.isBound(PRINCIPAL_DEACTIVATION)) {
    return;
  }
  to.bind(PRINCIPAL_DEACTIVATION).toDynamicValue(() =>
    from.get(PRINCIPAL_DEACTIVATION),
  );
}

/** How long start-up waits for each step of preparing the setup token. */
const SETUP_TOKEN_STARTUP_DEADLINE_MS = 2_000;

export class Application {
  private app: Express;
  private headerPolicy?: SecurityHeaderPolicy;
  private readonly shellHashes = new ShellScriptHashes();
  private server: http.Server;
  private tokenManagerContainer!: Container;
  private storageServiceContainer!: Container;
  private esAgentContainer!: Container;
  private logger!: Logger;
  private authServiceContainer!: Container;
  private entityManagerContainer!: Container;
  private knowledgeBaseContainer!: Container;
  private configurationManagerContainer!: Container;
  private mailServiceContainer!: Container;
  private notificationContainer!: Container;
  private desktopProxyContainer!: Container;
  private outboxDispatcher: OutboxDispatcher | null = null;
  private changeRowsDispatcher: OutboxDispatcher | null = null;
  private janitor: JanitorRunner | null = null;
  private scheduleRepairTimer: NodeJS.Timeout | null = null;
  private serviceWatchTimer: NodeJS.Timeout | null = null;
  private scheduleRepairPass: Promise<void> | null = null;
  private readonly holdRepairPasses: Record<
    'changes' | 'accounts',
    Promise<void> | null
  > = { changes: null, accounts: null };
  private holdRepairTimer: NodeJS.Timeout | null = null;
  private readonly holdRepair = new OlderReleaseRepair(
    () => loadAppConfig(),
    () => this.forgetMarksAfterRestore(),
  );
  /** The background rewrite of session-end records, kept so shutdown can wait for its I/O already under way. */
  private sessionEndReplay: Promise<void> | null = null;
  private crawlingManagerContainer!: Container;
  private apiDocsContainer!: Container;
  private oauthProviderContainer!: Container;
  private toolsetsContainer!: Container;
  private skillsContainer!: Container;
  private oauthAppsContainer!: Container;
  private mcpServersContainer!: Container;
  private apiToolsetsContainer!: Container;
  private projectsContainer!: Container;
  private desktopProxySocketGateway: DesktopProxySocketGateway | null = null;
  private port: number;
  private internalListener: InternalListenerConfig;
  private internalServer: http.Server | null = null;
  private readonly drains: HttpDrain[] = [];
  private stopping: Promise<void> | null = null;

  /** `edition`: the build's (config.ts) unless a caller pins one, as the shared route test pins the default. */
  constructor(private readonly edition: HarnessEdition = harnessEdition) {
    this.app = express();
    this.app.disable('x-powered-by');
    this.port = parseInt(process.env.PORT || '3000', 10);
    this.internalListener = internalListenerConfig();
    this.server = this.track(boundedServer(this.app, PUBLIC_READ_LIMITS));
  }

  /** Answers a request that did not come in on the API's own port (another API process's, index.ts). */
  handle(req: http.IncomingMessage, res: http.ServerResponse): void {
    this.app(req, res);
  }

  private keepAlive(server: http.Server): http.Server {
    applyReadLimits(server, PUBLIC_READ_LIMITS);
    return this.track(server);
  }

  private track(server: http.Server): http.Server {
    this.drains.push(trackRequests(server));
    return server;
  }

  private startJanitor(
    configurationManagerConfig: ReturnType<
      typeof loadConfigurationManagerConfig
    >,
    appConfig: AppConfig,
  ): void {
    if (janitorDisabled()) {
      this.logger.info('Janitor not started: JANITOR_DISABLED=true');
      return;
    }
    const kv = KeyValueStoreService.getInstance(configurationManagerConfig);
    const deps = { logger: this.logger, kv, appConfig };
    const settingsStore = async (): Promise<Pick<JanitorKv, 'get'>> =>
      (await editionBoot.janitorSettingsStore?.(deps)) ?? kv;
    setJanitorRetentionReader(async () => readRetention(await settingsStore()));
    this.janitor = new JanitorRunner({
      tasks: buildJanitorTasks(deps, editionBoot),
      settingsStore,
      stateStore: kv,
      lease: kvLeaseFactory(kv),
      logger: this.logger,
    });
    this.janitor.start();
  }

  /**
   * The process's Redis provider, ready to open clients. Everything that reaches Redis during start-up comes through
   * here first: before it, a mode that only `REDIS_PROVIDER_MODULE` registers is unknown.
   */
  private async startupRedisProvider(): Promise<IRedisConnectionProvider> {
    // Import REDIS_PROVIDER_MODULE (R10): nothing else in this process does, and a mode it registers is resolved
    // by every RedisService, RedisDistributedKeyValueStore and streams client.
    await RedisConnectionProviderFactory.ensureProviderModuleLoaded();

    // Resolve rotating credentials (F1) before the first client is built. Node has two fingerprints (environment
    // config for the KV store, stored config for services), so a provider's `prepare()` must prime a process-level
    // credential cache, not per-instance state, for one call to cover both.
    return getPreparedRedisProvider();
  }

  async initialize(): Promise<void> {
    try {
      // Initialize Logger
      this.logger = new Logger(loggerConfig);
      installOrgLifecycle({ orgLifecycleHook, scopedTokenGuard });

      // Before any container: plug-ins listen for what start-up announces.
      await loadPlugins();

      await checkRedisEvictionPolicy(await this.startupRedisProvider());

      // Loads configuration
      const configurationManagerConfig = loadConfigurationManagerConfig();
      // Before anything reads or writes settings: another edition's data would read as empty here.
      await enforceDataEdition(
        KeyValueStoreService.getInstance(configurationManagerConfig),
        this.logger,
        refusePublishedKeyOnNewStore,
      );
      // Once per process. Existing installs cannot change the key yet, so log and continue.
      if (isPlaceholderSecretKey(ringSecret(SECRET_KEY_ENV))) {
        this.logger.error(
          'SECRET_KEY is a placeholder, shorter than 16 characters or too repetitive. Set a random value of at least 16 characters.',
        );
      }
      const appConfig = await loadAppConfig();
      configureEnvelopeFromSecret(appConfig.scopedJwtSecret, () =>
        ConfigService.getInstance().getScopedJwtSecret(),
      );
      // What the AI backend is sent in place of a caller's app session, so a run never holds one.
      const runTokens = new AuthTokenService(
        appConfig.jwtSecret,
        appConfig.scopedJwtSecret,
      );
      useRunTokenMinter((bearer) => runTokens.runTokenFor(bearer));

      // Ensure message broker topics/streams exist
      try {
        this.logger.info('Ensuring message broker topics exist...');
        const brokerConfig = resolveMessageBrokerConfig(appConfig);
        await ensureMessageTopicsExist(brokerConfig, this.logger, [
          ...REQUIRED_TOPICS,
          ...editionBoot.topics,
        ]);
        this.logger.info('Message broker topics check completed');
      } catch (brokerError: any) {
        this.logger.warn(
          `Could not verify/create message broker topics: ${brokerError.message}.`,
        );
      }

      this.tokenManagerContainer = await TokenManagerContainer.initialize(
        configurationManagerConfig,
      );
      if (this.tokenManagerContainer.isBound('RedisService')) {
        const cache =
          this.tokenManagerContainer.get<ICacheService>('RedisService');
        useRateLimitCache(cache);
        useClientAssertionReplayStore(cache);
        useRunClaims(cache);
        useNotificationExtensions({ cache: () => cache });
      }

      this.configurationManagerContainer =
        await ConfigurationManagerContainer.initialize(
          configurationManagerConfig,
          appConfig,
        );
      // TODO: Initialize Logger separately and not in token manager

      // Before the storage container: its start-up replica check and /health must read the saved settings alike.
      setStorageReplicaProblemReader(editionBoot.storageReplicaProblemReader);
      this.storageServiceContainer = await StorageContainer.initialize(
        configurationManagerConfig,
        appConfig,
      );

      this.entityManagerContainer = await UserManagerContainer.initialize(
        configurationManagerConfig,
        appConfig,
      );
      this.authServiceContainer = await AuthServiceContainer.initialize(
        configurationManagerConfig,
        appConfig,
      );
      this.esAgentContainer = await EnterpriseSearchAgentContainer.initialize(
        configurationManagerConfig,
        appConfig,
        this.edition,
      );
      shareUserDeactivation(this.esAgentContainer, this.entityManagerContainer);
      this.knowledgeBaseContainer = await KnowledgeBaseContainer.initialize(
        configurationManagerConfig,
        appConfig,
      );
      shareUserDeactivation(this.esAgentContainer, this.knowledgeBaseContainer);

      await editionBoot.initialize(configurationManagerConfig, appConfig);
      setSeatGuard(editionBoot.seatGuard);
      setSignInGate(editionBoot.signInGate);

      this.mailServiceContainer =
        await MailServiceContainer.initialize(appConfig, configurationManagerConfig);

      this.notificationContainer =
        await NotificationContainer.initialize(appConfig);

      this.crawlingManagerContainer = await CrawlingManagerContainer.initialize(
        configurationManagerConfig,
        appConfig,
      );
      installOrgErase({
        logger: this.logger,
        appConfig,
        scheduler: () =>
          this.crawlingManagerContainer.get<CrawlingSchedulerService>(
            CrawlingSchedulerService,
          ),
        events: () =>
          this.entityManagerContainer.get<EntitiesEventProducer>(
            'EntitiesEventProducer',
          ),
        kv: KeyValueStoreService.getInstance(configurationManagerConfig),
      });
      this.desktopProxyContainer =
        await DesktopProxyContainer.initialize(appConfig);

      this.oauthProviderContainer = await OAuthProviderContainer.initialize(
        configurationManagerConfig,
        appConfig,
      );

      this.toolsetsContainer = await ToolsetsContainer.initialize(
        configurationManagerConfig,
      );

      this.skillsContainer = await SkillsContainer.initialize(
        configurationManagerConfig,
      );

      this.oauthAppsContainer = await OAuthAppsContainer.initialize(
        configurationManagerConfig,
      );
      this.mcpServersContainer = await McpServersContainer.initialize(
        configurationManagerConfig,
      );
      this.apiToolsetsContainer = await ApiToolsetsContainer.initialize(
        configurationManagerConfig,
      );
      this.projectsContainer = await ProjectsContainer.initialize(
        configurationManagerConfig,
        appConfig,
      );
      conversationEdition.bind(
        this.conversationContainers(),
        appConfig,
        this.logger,
      );
      // The project conversation list, the artifacts gallery and the notification routes authorize with the same guards as the chat routes.
      const guards = this.esAgentContainer.get<IConversationGuards>(
        CONVERSATION_TYPES.ConversationGuards,
      );
      for (const container of [
        this.projectsContainer,
        this.knowledgeBaseContainer,
        this.entityManagerContainer,
      ]) {
        container
          .bind<IConversationGuards>(CONVERSATION_TYPES.ConversationGuards)
          .toConstantValue(guards);
      }

      await this.addOAuthServicesToAuthMiddleware();

      this.configurationManagerContainer
        .bind<MigrationService>(MigrationService)
        .toSelf()
        .inSingletonScope();

      // Initialize API Documentation
      this.apiDocsContainer = await ApiDocsContainer.initialize();

      this.configureSecurityHeaders(appConfig);
      // Slack events proxy must be mounted before body-parsing middleware
      // so the raw request body is forwarded intact for signature verification
      this.setupSlackEventsProxy();
      editionBoot.mountRawRoutes(this.app);

      // Configure Express
      this.configureMiddleware(appConfig);
      this.configureRoutes();
      this.setupApiDocs();
      this.configureErrorHandling();

      await startPlugins();

      // Domain events are written to the outbox by whoever makes the change;
      // this is what actually delivers them. Without it running, events queue
      // durably and nothing reaches the permission graph, so it starts with
      // the application rather than on first use.
      [this.outboxDispatcher, this.changeRowsDispatcher] =
        startOutboxDispatchers(
          this.entityManagerContainer.get<IMessageProducer>('MessageProducer'),
          this.logger,
          () => dependencyHealth.report('broker'),
        );

      // Mongo expires old notifications by itself; on PostgreSQL the janitor's ttlSweep task does it (as the jobs role).
      // The consumer inbox needs it too: it prunes the inbox past the replay window.
      this.startJanitor(configurationManagerConfig, appConfig);
      if (docStore() === 'postgres' && process.env.PG_JOBS_URL) {
        configureInbox(new PgInbox());
      } else {
        // shortcut: MESSAGE_BROKER=postgres or KV_STORE_TYPE=postgres with MongoDB documents has no jobs pool here, so no inbox; add one when that layout ships
        this.logger.info(
          'No consumer inbox (needs DOC_STORE=postgres and PG_JOBS_URL): a redelivered notification or mail event may be processed again',
        );
      }

      this.notificationContainer
        .get<NotificationService>(NotificationService)
        .initialize(this.server);
      this.desktopProxySocketGateway = this.desktopProxyContainer.get(
        DesktopProxySocketGateway,
      );
      registerDesktopPresence(this.desktopProxySocketGateway);
      this.desktopProxySocketGateway.initialize(this.server);

      this.bootstrapNotificationBrokerConsumer();
      this.bootstrapMailBrokerConsumer();
      editionBoot.startWorkers(this.logger);

      // Serve static frontend files\
      const publicDir = path.join(__dirname, 'public');
      const staticAssetPrefix = `${path.sep}_next${path.sep}static${path.sep}`;
      this.app.use(pageForItsDataAddress());
      this.app.use(precompressedStatic(publicDir));
      this.app.use(
        express.static(publicDir, {
          setHeaders: (res, filePath) => {
            if (filePath.endsWith('.html')) this.documentCsp(res, filePath, res.req.path);
            // Everything under /_next/static is content-hashed, so a given URL's
            // bytes never change. Every other file (index.html, /_redirects) is
            // replaced in place on deploy and must be revalidated, or a client
            // keeps a shell that references the previous build's chunk hashes.
            res.setHeader(
              'Cache-Control',
              filePath.includes(staticAssetPrefix)
                ? 'public, max-age=31536000, immutable'
                : 'no-cache',
            );
          },
        }),
      );
      const sourceFonts = sourceFontsFallback();
      if (sourceFonts) this.app.use('/fonts', sourceFonts);

      // The SPA shell is HTML; serving it for a build asset that express.static
      // did not find breaks the page instead of failing the one request. Browsers
      // reject it ("Refused to execute script ... MIME type ('text/html')"), and
      // CDNs that cache on URL extension rather than Content-Type store that HTML
      // body under the .js URL, so one client requesting a stale chunk poisons the
      // asset for everyone until the entry expires. Fail these closed.
      const buildAssetPath =
        /\.(?:js|mjs|css|map|json|wasm|png|jpe?g|gif|svg|webp|avif|ico|woff2?|ttf|otf|eot)$/i;

      const sendShell = (req: Request, res: Response, ...segments: string[]): void => {
        const shell = path.join(publicDir, ...segments, 'index.html');
        this.documentCsp(res, shell, req.path);
        res.sendFile(shell, {
          headers: { 'Cache-Control': 'no-cache' },
        });
      };

      const isApiRequest = (req: Request): boolean =>
        /^\/(?:api|\.well-known|mcp)(?:\/|$)/i.test(req.path);
      const answerUnknownApiPath = (req: Request, res: Response): void => {
        res.status(404).json({
          error: {
            code: 'NOT_FOUND',
            message: `Cannot ${req.method} ${req.path}`,
          },
        });
      };

      // SPA fallback route\
      this.app.get('*', (_req, res) => {
        // The Next.js static export emits a single index.html for the
        // slug-less OAuth callback page, but IdPs redirect to per-slug URLs
        // (e.g. /toolsets/oauth/callback/Gmail) for redirect-URI parity with
        // the legacy SPA. Resolve those to the matching callback HTML before
        // falling back to the root index.html; otherwise the wildcard would
        // send the root page which hydrates as `/` and redirects the popup
        // to /chat, so OAuth never completes.
        const oauthCallbackMatch = _req.path.match(
          /^\/(toolsets|connectors)\/oauth\/callback\/[^/]+\/?$/,
        );
        if (oauthCallbackMatch?.[1]) {
          sendShell(_req, res, oauthCallbackMatch[1], 'oauth', 'callback');
          return;
        }

        // `/record/<recordId>` URLs (shared links, backend citation links,
        // etc.) can't be pre-rendered per id under `output: 'export'` since
        // `generateStaticParams()` would have to enumerate every record id.
        // Serve the single `/record/` HTML shell directly — the client reads
        // the id from `window.location.pathname` — so the URL stays intact
        // (no redirect, no visible `?recordId=` query param) and matches the
        // pattern used above for OAuth callback slugs.
        const recordMatch = _req.path.match(/^\/record\/[^/]+(?:\/.*)?$/);
        if (recordMatch) {
          sendShell(_req, res, 'record');
          return;
        }

        // API and discovery clients parse JSON; an HTML shell with 200 reads
        // as success to them, so an unknown path here must be a JSON 404.
        if (isApiRequest(_req)) {
          answerUnknownApiPath(_req, res);
          return;
        }

        if (_req.path.startsWith('/_next/') || buildAssetPath.test(_req.path)) {
          res.setHeader('Cache-Control', 'no-store');
          res.status(404).type('text/plain').send('Not Found');
          return;
        }

        // Every workspace page is pre-rendered, so an unmatched /workspace/
        // URL is a page this build does not have. The root shell would
        // hydrate as `/` and redirect to /chat; serve the not-found page.
        if (/^\/workspace\//.test(_req.path)) {
          const notFound = path.join(publicDir, '404.html');
          this.documentCsp(res, notFound, _req.path);
          res.status(404).sendFile(notFound, {
            headers: { 'Cache-Control': 'no-cache' },
          });
          return;
        }

        sendShell(_req, res);
      });

      // The fallback above answers GET only. Without these, Express answers an API client in HTML: any other method on
      // an unknown path, and a path it cannot decode (`/api/v1/%`), which fails after the error middleware's place.
      this.app.use((req: Request, res: Response, next: NextFunction) => {
        if (isApiRequest(req)) answerUnknownApiPath(req, res);
        else next();
      });
      const answerError = ErrorMiddleware.handleError();
      this.app.use(
        (error: Error, req: Request, res: Response, next: NextFunction) => {
          // A page path that cannot be decoded is the caller's mistake too: Express's own final handler would print
          // the raw path and a stack to stderr, which reads as a server error.
          if (isApiRequest(req) || isMalformedPathError(error)) {
            answerError(error, req, res, next);
          } else next(error);
        },
      );

      const leaseStore = KeyValueStoreService.getInstance(
        loadConfigurationManagerConfig(),
      );
      keepKeyFenceLease(
        (key, value, ttl) => leaseStore.setWithExpiry(key, value, ttl),
        'nodejs',
        (error) =>
          this.logger.warn('Could not renew the key fence lease', {
            error: error instanceof Error ? error.message : String(error),
          }),
      );
      this.logger.info('Application initialized successfully');
    } catch (error: any) {
      this.logger.error(
        `Failed to initialize application: ${error.message}`,
        error.stack,
      );
      if (causedByUnreadable(error)) {
        // Fail closed as before, but say which start-up values cannot be read and what the operator can do.
        let keys: string[] = [];
        try {
          const config = loadConfigurationManagerConfig();
          keys = await unreadableBootKeys(
            KeyValueStoreService.getInstance(config),
            EncryptionService.getInstance(config.algorithm, config.secretKey),
            'nodejs',
          );
        } catch {
          /* the store itself is not answering: the line above already says why */
        }
        this.logger.error(bootMessage(keys));
      }
      throw error;
    }
  }

  private requireHeaderPolicy(): SecurityHeaderPolicy {
    if (!this.headerPolicy) throw new Error('security headers are configured before routes');
    return this.headerPolicy;
  }

  private documentCsp(res: Response, htmlFile: string, requestPath: string): void {
    applyDocumentCsp(res, this.requireHeaderPolicy(), this.shellHashes, htmlFile, requestPath);
  }

  private conversationContainers(): ConversationEditionContainers {
    return {
      enterpriseSearch: this.esAgentContainer,
      projects: this.projectsContainer,
      knowledgeBase: this.knowledgeBaseContainer,
      entityManager: this.entityManagerContainer,
      notification: this.notificationContainer,
    };
  }

  // Before the raw-body routes as well, so their replies carry the headers too.
  private configureSecurityHeaders(appConfig: AppConfig): void {
    this.headerPolicy = securityHeaderPolicy(
      process.env,
      editionBoot.cspSources,
      appConfig.connectorPublicUrl,
      editionBoot.unframeablePaths,
    );
    if (hardenedProfile() && process.env.STRICT_MODE !== undefined) {
      this.logger.warn(
        'STRICT_MODE is not read on the hardened profile: security headers and the CSP are always on (ADR-WEB-01). ' +
          'To let a known site embed the app, set CSP_FRAME_ANCESTORS; to diagnose a blocked page, CSP_REPORT_ONLY=true.',
      );
    } else if (!this.headerPolicy.enforced) {
      this.logger.warn(
        'Security headers run as before this release (compatibility profile, ADR-OPS-07): any site may frame the app, ' +
          'the CSP only reports, and no HSTS. Set PIPESHUB_HARDENED=true (or STRICT_MODE=true) to enforce them.',
      );
    }
    this.app.use(...securityHeaders(this.headerPolicy));
  }

  private configureMiddleware(appConfig: AppConfig): void {
    // Unset means trust no proxy: req.ip is the socket address.
    if (appConfig.trustProxy.warning) {
      this.logger.warn(appConfig.trustProxy.warning);
    }
    this.app.set('trust proxy', appConfig.trustProxy.value);

    // Before the shared body parsers: reports arrive as application/csp-report or application/reports+json.
    this.app.use(createCspReportRouter(this.logger));

    // Request context middleware
    this.app.use(requestContextMiddleware);

    // A client never supplies X-PipesHub-Resolved: Node signs its own for the query service (CPD-10).
    this.app.use(createResolvedTurnGuard(() => this.esAgentContainer));

    // CORS - ensure this matches your frontend domain
    this.app.use(
      cors(corsOptions(process.env, conversationEdition.exposedHeaders)),
    );

    // One access line per request; before the body parsers so their 400/413 are logged too.
    this.app.use(accessLog());

    // Liveness: no I/O, no auth, and ahead of the rate limiter, so a probe is
    // never throttled and never waits on a store. Dependency state is on
    // /api/v1/health.
    this.app.get(HEALTH_LIVE_PATH, livenessHandler);
    // Readiness: 503 until this pod's own Python services have each answered
    // once, then 200 without asking again. Also ahead of the rate limiter.
    this.app.get(
      HEALTH_READY_PATH,
      readinessHandler(createReadinessGate(localServices(appConfig))),
    );

    // The rate limiter counts the caller before any route signs them in, so it checks the token's signature itself.
    useCallerKeys([
      appConfig.jwtSecret,
      resolveOAuthTokenService()?.getPublicKey(),
    ]);
    // Made once, here, because the custom source push door runs the same ones ahead of the body parsers.
    const guards = [
      createGlobalRateLimiter(
        this.logger,
        appConfig.maxRequestsPerMinute,
        appConfig.scopedJwtSecret,
      ),
      ...pluginHttpMiddlewares(),
      // Registered after the rate limiter: a rejection ends the request through
      // next(error), which skips every later middleware, so these requests would
      // otherwise never count towards the limit.
      operatorKeyGuardMiddleware,
    ];
    // It reads its own bodies, within its limits and after it knows the caller, and answers its paths itself.
    this.app.use(
      createIngestDoor({
        guards,
        caller: pushCaller(() =>
          this.tokenManagerContainer.get<AuthMiddleware>('AuthMiddleware'),
        ),
        connectorUrl: () => appConfig.connectorBackend,
      }),
    );

    // The same for the admin routes of a custom source: their bodies pass on unparsed.
    this.app.use(
      createAdminRouter({
        guards,
        enabled: isCustomSourcesEnabled,
        authenticate: (req, res, next): Promise<void> =>
          this.tokenManagerContainer
            .get<AuthMiddleware>('AuthMiddleware')
            .authenticate(req, res, next),
        connectorUrl: (): string => appConfig.connectorBackend,
        explainLimiter: explainRateLimiterOnceReady(
          () => this.tokenManagerContainer,
        ),
      }),
    );

    // Body parsing. /mcp and the triggers have their own, smaller limits, and they must come first:
    // a JSON parser skips a body an earlier one has read, and one that came
    // after the shared 10 MB parser would never get to apply its limit.
    this.app.use('/mcp', ...mcpJsonBodyParser());
    // A webhook trigger's signature covers its raw bytes, under its own cap (TR-04).
    this.app.use(TRIGGERS_PREFIX, triggerRawBody());
    this.app.use([...PERSON_TEXT_ROUTES], personTextJsonBody());
    this.app.use(express.json({ limit: '10mb' }));
    this.app.use(express.urlencoded({ extended: true }));
    this.app.use(DASHBOARDS_API_PREFIX, noStoreForRefusedBodies());
    this.app.use(xssSanitizationMiddleware);

    // Before the rate limiter (which skips /internal/ paths) and every router.
    // `deny` (any case) refuses public requests, `log` records them; unset is `deny`;
    // an unknown value warns at boot and denies.
    this.app.use(createInternalRouteGuardFromEnv(this.logger, process.env));

    // Global rate limiter, plug-in middleware and the query-name guard - apply to all routes.
    this.app.use(...guards);
    this.app.use(
      reloadInOtherProcesses((token) =>
        new AuthTokenService(
          appConfig.jwtSecret,
          appConfig.scopedJwtSecret,
        ).verifyScopedToken(token, TokenScopes.FETCH_CONFIG),
      ),
    );
  }

  private createCustomSourceCredentials(): Router {
    const oauthApps = (): OAuthAppService =>
      this.oauthProviderContainer.get<OAuthAppService>('OAuthAppService');
    const accounts = (): ServiceAccountsService =>
      this.entityManagerContainer.get<ServiceAccountsService>(
        'ServiceAccountsService',
      );
    return createCredentialRouter({
      enabled: isCustomSourcesEnabled,
      authenticate: (req, res, next) =>
        this.tokenManagerContainer
          .get<AuthMiddleware>('AuthMiddleware')
          .authenticate(req, res, next),
      authenticateService: (req, res, next) =>
        this.tokenManagerContainer
          .get<AuthMiddleware>('AuthMiddleware')
          .scopedTokenValidator(TokenScopes.CUSTOM_SOURCE_REMOVE)(
          req,
          res,
          next,
        ),
      removeAccount: (orgId, accountId) => accounts().remove(orgId, accountId),
      connectorUrl: () =>
        this.tokenManagerContainer.get<AppConfig>('AppConfig').connectorBackend,
      findAccount: (orgId, slug) => accounts().findByName(orgId, slug),
      createAccount: async (orgId, input) =>
        (await accounts().create(orgId, input)).id,
      createClient: (params) => oauthApps().createIngestClient(params),
      revokeClient: (params) => oauthApps().revokeIngestClient(params),
      listClientIds: (orgId, options) =>
        getOAuthAppRepository().listIngestClientIds(orgId, options),
      findClient: (clientId) =>
        getOAuthAppRepository().findByClientId(clientId),
    });
  }

  private configureRoutes(): void {
    // Health check routes
    this.app.use(
      '/api/v1/health',
      createHealthRouter(
        this.tokenManagerContainer,
        this.configurationManagerContainer,
      ),
    );
    this.serviceWatchTimer = watchServiceOutages(
      this.tokenManagerContainer.get<AppConfig>('AppConfig'),
    );

    // The version and commit admins see in settings.
    this.app.use(
      '/api/v1/build-info',
      createBuildInfoRouter(this.tokenManagerContainer),
    );

    this.app.use(
      '/api/v1/users',
      createUserRouter(this.entityManagerContainer),
    );
    this.app.use(
      '/api/v1/teams',
      createTeamsRouter(this.entityManagerContainer),
    );
    this.app.use(
      '/api/v1/userGroups',
      createUserGroupRouter(this.entityManagerContainer),
    );
    this.app.use('/api/v1/org', createOrgRouter(this.entityManagerContainer));

    this.app.use(
      '/api/v1/orgConfig',
      createOrgConfigRouter(this.entityManagerContainer),
    );

    this.app.use(
      '/api/v1/requests',
      createRequestRouter(this.entityManagerContainer),
    );

    this.app.use(
      '/api/v1/featureFlags',
      createFeatureFlagRouter(this.entityManagerContainer),
    );

    this.app.use(
      '/api/v1/userAccount',
      createUserAccountRouter(this.authServiceContainer),
    );
    this.app.use(
      '/api/v1/orgAuthConfig',
      createOrgAuthConfigRouter(this.authServiceContainer),
    );

    this.app.use(
      '/api/v1',
      createWorkspaceAuthRouter(this.authServiceContainer),
    );

    // storage routes
    this.app.use(
      '/api/v1/document',
      createStorageRouter(this.storageServiceContainer),
    );

    // desktop relay routes (connector service -> user's desktop app)
    this.app.use(
      '/api/v1/desktop',
      createDesktopProxyRouter(this.desktopProxyContainer),
    );

    useRunChatModelGate(requireChatModelForRunIn);

    // enterprise search conversational routes
    this.app.use(
      '/api/v1/conversations',
      whenHarnessSwitchedOn(createChatHarnessSessionRouter(this.esAgentContainer)),
    );
    this.app.use(
      '/api/v1/conversations',
      createConversationalRouter(this.esAgentContainer),
    );

    // enterprise search agent routes
    this.app.use(
      '/api/v1/agents',
      createAgentConversationalRouter(this.esAgentContainer),
    );
    this.app.use(
      '/api/v1/agents',
      whenHarnessSwitchedOn(createAgentHarnessSessionRouter(this.esAgentContainer)),
    );
    this.app.use(
      '/api/v1/agents',
      whenHarnessSwitchedOn(createAgentConfigRouter(this.esAgentContainer)),
    );

    // chat speech (TTS/STT) proxy routes to the Python AI backend
    this.app.use('/api/v1/chat', createChatSpeechRouter(this.esAgentContainer));

    // Scheduling is not the harness's (ADR-SCH-02 D1): mounted on every install, ahead of the harness namespace's
    // guard; each request answers 404 while the org's Labs scheduled runs is off.
    this.app.use(SCHEDULES_PREFIX, createScheduleRouter(this.esAgentContainer));
    this.app.use(TRIGGERS_PREFIX, createTriggerRouter(this.esAgentContainer));
    // Ahead of the guard too: a publication can be listed and revoked whatever the harness switch says.
    this.app.use(
      PUBLICATIONS_PREFIX,
      createPublicationRouter(this.esAgentContainer, { existingOnly: true }),
    );
    this.app.use(AGENT_HARNESS_API_PREFIX, harnessNamespaceWhileOff());
    this.app.use(AGENT_HARNESS_INTERNAL_PREFIX, internalRoutesElsewhere());
    if (internalListenerWanted()) {
      this.internalServer = this.track(
        boundedServer(
          createAgentHarnessInternalApp(this.esAgentContainer),
          this.internalListener.readLimits,
        ),
      );
    }
    this.app.use(
      ENGINE_ACCOUNTS_PREFIX,
      whenHarnessSwitchedOn(createEngineSignInRouter(this.esAgentContainer)),
    );
    this.app.use(
      AGENT_HARNESS_ADMIN_PREFIX,
      whenHarnessSwitchedOn(createAgentHarnessAdminRouter(this.esAgentContainer)),
    );
    mountEditionRouters(this.app, this.esAgentContainer, this.edition);
    this.app.use(
      AGENT_HARNESS_RUNS_PREFIX,
      whenHarnessSwitchedOn(createAgentHarnessRunsRouter(this.esAgentContainer)),
    );
    this.app.use(
      MODEL_ACCOUNTS_PREFIX,
      whenHarnessSwitchedOn(createModelAccountRouter(this.esAgentContainer)),
    );
    this.app.use(
      CONTROL_PLANE_INTERNAL_BINDINGS_PREFIX,
      createInternalBindingRouter(this.esAgentContainer),
    );
    this.app.use(
      CONTROL_PLANE_ME_CAPABILITIES_PATH,
      createMeCapabilitiesRouter(this.esAgentContainer),
    );
    // After the routers of more specific control-plane paths (internal bindings, me/capabilities).
    this.app.use(
      CONTROL_PLANE_API_PREFIX,
      createControlPlaneAdminRouter(
        this.esAgentContainer,
        // An edition's control-plane routes serve its harness features (ADR-OPS-06).
        agentHarnessSwitchedOn() ? this.edition.controlPlaneRoutes : [],
      ),
    );
    this.app.use(
      PUBLICATIONS_PREFIX,
      whenHarnessSwitchedOn(createPublicationRouter(this.esAgentContainer)),
    );
    this.app.use(
      CAPABILITY_SYNC_PATH,
      createHarnessCapabilitySyncRouter(this.esAgentContainer),
    );
    this.app.use(MEMORIES_PREFIX, whenHarnessSwitchedOn(createMemoryRouter(this.esAgentContainer)));
    this.app.use(INBOX_PREFIX, whenHarnessSwitchedOn(createInboxRouter(this.esAgentContainer)));

    // enterprise semantic search routes
    this.app.use(
      '/api/v1/search',
      createSemanticSearchRouter(this.esAgentContainer),
    );

    // chunks with citations for developers' own RAG; stores nothing
    this.app.use(
      '/api/v1/retrieve',
      createRetrieveRouter(this.esAgentContainer),
    );

    // code-graph status for the dashboard (repos and their graph status)
    this.app.use(
      '/api/v1/code-graph',
      createCodeGraphRouter(this.esAgentContainer),
    );

    // push a local repository to be indexed into the code graph (proxy to the connectors service)
    this.app.use(
      '/api/v1/local-repos',
      createLocalReposRouter(this.tokenManagerContainer),
    );

    // a person's own Claude Code sessions, uploaded by the plugin (proxy to the connectors service)
    this.app.use(
      '/api/v1/coding-sessions',
      createCodingSessionsRouter(this.tokenManagerContainer),
    );

    // the graph explorer's reads: expand and revalidate (permission-aware, never cached)
    this.app.use('/api/v1/graph', createGraphViewRouter(this.esAgentContainer));

    // the data explorer: mounted only when the operator turned it on (DATA_EXPLORER_ENABLED); off, every route answers 404
    if (dataExplorerEnabled()) {
      this.app.use(
        '/api/v1/data-explorer',
        createDataExplorerRouter(this.esAgentContainer, {
          access: dataExplorerAccess,
        }),
      );
    }

    // enterprise search connectors routes — pass the crawling container
    // whole so the route factory can resolve any crawling-side service it
    // needs (currently the scheduler).
    // The push credential of a custom source.
    this.app.use('/api/v1/connectors', this.createCustomSourceCredentials());
    this.app.use(
      '/api/v1/connectors',
      createConnectorRouter(
        this.tokenManagerContainer,
        this.crawlingManagerContainer,
      ),
    );

    // OAuth config routes
    this.app.use(
      '/api/v1/oauth',
      createOAuthRouter(this.tokenManagerContainer),
    );

    // knowledge base routes
    this.app.use(
      '/api/v1/knowledgeBase',
      createKnowledgeBaseRouter(this.knowledgeBaseContainer),
    );

    editionBoot.mountRoutes(this.app, this.editionContainers());
    for (const { path: mountPath, router } of pluginRouters()) {
      this.app.use(mountPath, router);
    }

    this.app.use(
      '/api/v1/artifacts',
      createArtifactsRouter(this.knowledgeBaseContainer),
    );

    this.app.use(
      '/api/v1/notifications',
      createNotificationRouter(this.entityManagerContainer),
    );

    // configuration manager routes
    this.app.use(
      '/api/v1/configurationManager',
      createConfigurationManagerRouter(this.configurationManagerContainer),
    );

    // OpenAI-compatible catalog of configured models. Clients use either
    // ``{origin}/v1`` or ``{origin}/api/v1`` as the base URL.
    this.app.use(
      '/v1',
      createOpenAIModelsRouter(this.configurationManagerContainer),
    );
    // OpenAI-compatible chat (models = configured chat LLMs); base URL `{origin}/api/v1/openai`.
    this.app.use(
      '/api/v1/openai',
      createOpenAICompatRouter(this.esAgentContainer),
    );
    this.app.use(
      '/api/v1',
      createOpenAIModelsRouter(this.configurationManagerContainer),
    );

    // toolsets routes
    this.app.use(
      '/api/v1/toolsets',
      createToolsetsRouter(this.toolsetsContainer),
    );

    // skills routes (Personal Settings > Skills -> Python query service)
    this.app.use('/api/v1/skills', createSkillsRouter(this.skillsContainer));

    // prompt library routes; they need only the AuthMiddleware a container holds
    this.app.use(
      '/api/v1/prompt-library',
      createPromptLibraryRouter(this.skillsContainer),
    );

    // saved dashboards; a build or an organisation without them answers as for an unknown address
    this.app.use(
      DASHBOARDS_API_PREFIX,
      whenDashboardsAreOn(createDashboardsRouter(this.skillsContainer)),
    );

    // what a person has pinned: dashboards and files
    this.app.use(
      PINS_API_PREFIX,
      whenDashboardsAreOn(createPinsRouter(this.skillsContainer)),
    );

    // oauth-apps routes — thin proxy to Python connector service
    this.app.use(
      '/api/v1/oauth-apps',
      createOAuthAppsRouter(this.oauthAppsContainer),
    );

    // MCP servers routes (registry + auth + token management -> Python connectors service)
    this.app.use(
      '/api/v1/mcp-servers',
      createMcpServersRouter(this.mcpServersContainer),
    );

    // API Toolsets routes (tools from an internal API's OpenAPI spec -> Python connectors service)
    this.app.use(
      '/api/v1/api-toolsets',
      createApiToolsetsRouter(this.apiToolsetsContainer),
    );
    // PipesHub's OAuth client id for MCP servers that support Client ID Metadata Documents. Here,
    // ahead of the static files and the SPA fallback, which answer a .json path with 404.
    this.app.get(
      MCP_CLIENT_METADATA_PATH,
      createMcpClientMetadataHandler(
        KeyValueStoreService.getInstance(loadConfigurationManagerConfig()),
      ),
    );

    // Projects — workspaces grouping chat/agent conversations, instructions, files, and scope
    this.app.use(
      '/api/v1/projects',
      createProjectsRouter(this.projectsContainer),
    );

    conversationEdition.mountRoutes(this.app, this.conversationContainers());

    this.app.use(
      '/api/v1/mail',
      createMailServiceRouter(this.mailServiceContainer),
    );

    // Contact support and Send feedback. Imported from `./config`: an edition
    // can serve its own version of either form.
    this.app.use(
      '/api/v1/support',
      createSupportRouter(this.mailServiceContainer),
    );
    this.app.use(
      '/api/v1/feedback',
      createFeedbackRouter(this.mailServiceContainer),
    );

    // crawling manager routes
    this.app.use(
      '/api/v1/crawlingManager',
      createCrawlingManagerRouter(this.crawlingManagerContainer),
    );

    // pipeshub OAuth Provider routes
    this.app.use(
      '/api/v1/oauth2',
      createOAuthProviderRouter(this.oauthProviderContainer),
    );

    // auth.md agent registration (service_auth)
    this.app.use(
      '/api/v1/agent',
      createAgentRegistrationRouter(this.oauthProviderContainer),
    );

    // OAuth Clients routes (OAuth app management)
    this.app.use(
      '/api/v1/oauth-clients',
      createOAuthClientsRouter(this.oauthProviderContainer),
    );

    // Service accounts own the identity; service tokens own the credential,
    // and they live in different containers. Joined here, where both exist,
    // so deleting an account revokes its tokens and restoring one under the
    // same name does not bring old tokens back with it.
    this.entityManagerContainer
      .get<ServiceAccountsService>('ServiceAccountsService')
      .setTokenRevoker(
        this.oauthProviderContainer.get<ServiceTokenService>(
          'ServiceTokenService',
        ),
      );

    // Service accounts (machine identities, admin-managed)
    this.app.use(
      '/api/v1/service-accounts',
      createServiceAccountsRouter(this.entityManagerContainer),
    );

    // Service tokens (the credential a service account authenticates with)
    this.app.use(
      '/api/v1/service-tokens',
      createServiceTokenRouter(this.oauthProviderContainer),
    );

    // Who each service account may act as, and the record of every time one
    // tried (the delegation allow-list and its audit log).
    //
    // Imported from `./config` rather than the module, because this is one of
    // the routers that differs by edition: Community gets a stub that
    // explains the capability is not built in, Enterprise gets the real one.
    this.app.use(
      '/api/v1/service-account-delegations',
      createDelegationRouter(this.oauthProviderContainer),
    );

    this.app.use(
      '/api/v1/personal-access-tokens',
      createPatRouter(this.oauthProviderContainer),
    );

    // MCP (Model Context Protocol) routes
    this.app.use('/mcp', createMCPRouter(this.oauthProviderContainer));

    // OIDC Discovery routes - mounted at root level per RFC 8414 & RFC 9728
    // Exposes: GET /.well-known/openid-configuration
    //          GET /.well-known/oauth-authorization-server
    //          GET /.well-known/oauth-protected-resource
    //          GET /.well-known/jwks.json
    // How an agent gets a credential, for agents that look for /auth.md.
    const authMd = createAuthMdRouter(this.oauthProviderContainer, (origin) =>
      editionBoot.authMdSections(origin),
    );
    this.app.use(['/auth.md', '/.well-known/auth.md'], authMd);
    this.app.use(
      '/.well-known',
      createOIDCDiscoveryRouter(this.oauthProviderContainer),
    );
    // Last, after every router that serves a path in the harness's namespace (editions' included).
    this.app.use(AGENT_HARNESS_API_PREFIX, harnessNamespaceUnmatched);
  }

  private configureErrorHandling(): void {
    this.app.use(ErrorMiddleware.handleError());
  }

  /** Starts Kafka/Redis notification consumer in the background (does not block init). */
  private bootstrapNotificationBrokerConsumer(): void {
    void (async () => {
      try {
        const consumer =
          this.notificationContainer.get<NotificationConsumer>(
            NotificationConsumer,
          );
        await consumer.start();
        await consumer.subscribe(['notification'], false);
        await consumer.consume(async () => {
          /* persist + WebSocket delivery implemented in NotificationConsumer */
        });
      } catch (error) {
        this.logger.error('Notification broker consumer failed to start', {
          error: error instanceof Error ? error.message : String(error),
        });
      }
    })();
  }

  private bootstrapMailBrokerConsumer(): void {
    void (async () => {
      try {
        const consumer =
          this.mailServiceContainer.get<MailConsumer>(MailConsumer);
        await consumer.start();
        // From the start: an invite can be queued before a brand-new group
        // exists, and starting at the tail would skip it. An existing group
        // resumes from its own offsets, so delivered mail is not replayed.
        await consumer.subscribe([BrokerTopic.MAIL_EVENTS], true);
        await consumer.consume(async () => {
          /* delivery, retry and failure notification live in MailConsumer */
        });
      } catch (error) {
        this.logger.error('Mail broker consumer failed to start', {
          error: error instanceof Error ? error.message : String(error),
        });
      }
    })();
  }

  // A new install prints or points at its setup token. Only a preset token that could never be accepted stops
  // start-up. A count or a store that fails or is slow does not: org creation still demands the token, and makes it
  // if this could not.
  private async announceSetupToken(): Promise<void> {
    const bounded = <T>(work: Promise<T>): Promise<T> =>
      withDeadline(work, SETUP_TOKEN_STARTUP_DEADLINE_MS, 'setup token');
    let setupTokens: SetupTokenService;
    try {
      if ((await bounded(getOrgRepository().countLive())) > 0) return;
      setupTokens =
        this.entityManagerContainer.get<SetupTokenService>('SetupTokenService');
    } catch (error) {
      this.logger.warn('Could not prepare the setup token', { error });
      return;
    }
    setupTokens.assertPresetUsable();
    try {
      await bounded(setupTokens.announce());
    } catch (error) {
      this.logger.warn('Could not prepare the setup token', { error });
    }
  }

  async start(): Promise<void> {
    try {
      // Sessions are timed by the document store's clock: read its offset before the first request can start one. If it
      // cannot be read yet, the server still starts; starting or ending a session answers 503 until a read succeeds.
      await ensureSessionClock().catch(() => undefined);
      // Before the server listens, so a sign-up never arrives ahead of the token it needs.
      await this.announceSetupToken();
      // Before the server listens: records that the session-end records are being rewritten (the wait is bounded, and a failure never stops start-up).
      // A record held for retry is dropped, not written, once its organisation has been erased.
      setHeldRecordGuard(erasedByNow);
      await announceSessionEndReplay();
      await new Promise<void>((resolve, reject) => {
        // listen reports a bind failure (port in use, address not available) as an 'error' event, not a throw.
        const onError = (error: Error): void => {
          this.server.off('error', onError);
          reject(error);
        };
        const onListening = (): void => {
          this.server.off('error', onError);
          this.logger.info(`Server started on port ${this.port}`);
          resolve();
        };
        this.server.once('error', onError);
        // Every interface unless told otherwise (right inside a container); a process outside one sets loopback.
        const host = process.env.PIPESHUB_BIND_HOST?.trim();
        if (host) this.server.listen(this.port, host, onListening);
        else this.server.listen(this.port, onListening);
      }).catch(async (error: unknown) => {
        // No replay will follow: the state this start announced is put back unless a later start has replaced it.
        await withdrawSessionEndReplayAnnouncement();
        throw error;
      });
      // Not awaited: the session-end records are rewritten from the stored rows in the background, and a failure there never stops start-up.
      this.sessionEndReplay = startSessionEndReplay();
      const internal = this.internalServer;
      if (internal) {
        const { host, port } = this.internalListener;
        await new Promise<void>((resolve, reject) => {
          internal.once('error', reject);
          internal.listen(port, host, () => {
            internal.off('error', reject);
            this.logger.info(
              `Agent harness internal routes listening on ${host}:${port}`,
            );
            resolve();
          });
        });
        // C9.04: the deployment's own Prometheus reads /metrics with the scraper's own credential (opt-in overlay);
        // SEC-C-10: never the worker credential, which claims runs.
        if (this.esAgentContainer.isBound(AGENT_HARNESS_AUTHORITY)) {
          const authority = this.esAgentContainer.get<HarnessAuthority>(
            AGENT_HARNESS_AUTHORITY,
          );
          startMetricsCredentialFile(
            process.env,
            () => authority.credentialFor('scrape'),
            this.logger,
          );
        }
      }
      const metricsPort = process.env.METRICS_PORT;
      if (metricsPort && isFirstApiProcess()) {
        const metrics = this.keepAlive(createProcessMetricsServer());
        await new Promise<void>((resolve, reject) => {
          metrics.once('error', reject);
          metrics.listen(Number(metricsPort), () => {
            metrics.off('error', reject);
            this.logger.info(`Process metrics on port ${metricsPort}`);
            resolve();
          });
        });
      }
      await editionBoot.afterListen(this.logger, this.editionContainers());
    } catch (error) {
      this.logger.error('Failed to start server', {
        error: error instanceof Error ? error.message : 'Unknown error',
      });
      throw error;
    }
  }

  private editionContainers(): EditionContainers {
    return {
      entityManager: this.entityManagerContainer,
      auth: this.authServiceContainer,
      oauthProvider: this.oauthProviderContainer,
      mcpServers: this.mcpServersContainer,
      skills: this.skillsContainer,
    };
  }

  /** Runs once: every later call waits for the first one's stop. */
  stop(): Promise<void> {
    this.stopping ??= this.stopOnce();
    return this.stopping;
  }

  private async stopOnce(): Promise<void> {
    try {
      this.logger.info('Shutting down application...');
      // the rewrite of session-end records ends with the process: its polls and timers are cleared
      stopSessionEndReplay();
      const drainMs = shutdownDrainMs();
      if (this.scheduleRepairTimer) clearInterval(this.scheduleRepairTimer);
      if (this.holdRepairTimer) clearInterval(this.holdRepairTimer);
      if (this.serviceWatchTimer) clearInterval(this.serviceWatchTimer);
      // A pass still running calls the scheduler: let it end before its services are disposed, but
      // never hold the shutdown longer than the request drain does, nor than `SCHEDULE_REPAIR_WAIT_MS`.
      // The schedule-repair pass and the session-end rewrite (stopped above) each get the same bounded wait, side by side.
      const bound = Math.min(drainMs, SCHEDULE_REPAIR_WAIT_MS);
      const boundedWait = async (pass: Promise<void> | null): Promise<void> => {
        if (!pass) return;
        let waited: NodeJS.Timeout | undefined;
        await Promise.race([
          pass.catch(() => undefined),
          new Promise<void>((resolve) => {
            waited = setTimeout(resolve, bound);
          }),
        ]).finally(() => clearTimeout(waited));
      };
      await Promise.all([
        boundedWait(this.scheduleRepairPass),
        boundedWait(this.holdRepairPasses.changes),
        boundedWait(this.holdRepairPasses.accounts),
        boundedWait(this.sessionEndReplay),
      ]);
      // Leadership first, so another replica takes over now and not when the
      // leases lapse; then the answers this process owes. The stores close
      // after both: a lease is released, and a request answered, through them.
      await EnterpriseSearchAgentContainer.quiesce();
      // Stop accepting first. Requests already in flight get the drain; answers
      // still streaming get it too, and the rest are stopped, saving what they
      // have, before their connections are cut and Mongo closes.
      // The answers' own streams stay open until each has finished or been told
      // the server is restarting; other event streams are cut once they have.
      const runsEnded = drainRuns(drainMs).then(() => stopAllRuns(RUN_STOP_MS));
      const drained = Promise.all(
        this.drains.map((server) =>
          server.drain(drainMs + RUN_STOP_MS, runsEnded),
        ),
      );
      const stopped = await runsEnded;
      if (stopped > 0) {
        this.logger.warn('Stopped answers still running after the drain', {
          stopped,
          drainMs,
        });
      }
      await drained;
      try {
        await editionBoot.stop(this.logger, this.editionContainers());
      } catch (err) {
        this.logger.warn('Edition services did not stop cleanly', {
          error: err instanceof Error ? err.message : String(err),
        });
      }
      try {
        const notificationConsumer =
          this.notificationContainer.get<NotificationConsumer>(
            NotificationConsumer,
          );
        await notificationConsumer.stop();
      } catch (err) {
        this.logger.warn('NotificationConsumer not available during shutdown', {
          error: err instanceof Error ? err.message : String(err),
        });
      }
      try {
        const mailConsumer =
          this.mailServiceContainer.get<MailConsumer>(MailConsumer);
        await mailConsumer.stop();
      } catch (err) {
        this.logger.warn('MailConsumer not available during shutdown', {
          error: err instanceof Error ? err.message : String(err),
        });
      }
      try {
        this.desktopProxySocketGateway?.shutdown();
        this.desktopProxySocketGateway = null;
        registerDesktopPresence(null);
        this.notificationContainer
          .get<NotificationService>(NotificationService)
          .shutdown();
      } catch (err) {
        this.logger.warn('NotificationService not available during shutdown', {
          error: err instanceof Error ? err.message : String(err),
        });
      }
      // After the drain, so the last requests are counted; before the
      // containers go, while a plug-in can still reach what it started with.
      await shutdownPlugins();
      // After the drain: an in-flight /mail/emails/sendEmail request may still be
      // queued on this pool, and close() fails queued messages.
      try {
        this.mailServiceContainer
          .get<MailSenderService>(MailSenderService)
          .close();
      } catch (err) {
        this.logger.warn('MailSenderService not available during shutdown', {
          error: err instanceof Error ? err.message : String(err),
        });
      }
      // Stopped before the containers go, because it holds the message
      // producer one of them owns.
      // Awaited: a pass in flight is publishing through a producer the
      // containers below are about to disconnect.
      await Promise.all([
        this.outboxDispatcher?.stop(),
        this.changeRowsDispatcher?.stop(),
      ]);
      this.outboxDispatcher = null;
      this.changeRowsDispatcher = null;
      await this.janitor?.stop();
      this.janitor = null;

      await NotificationContainer.dispose();
      await StorageContainer.dispose();
      await UserManagerContainer.dispose();
      await AuthServiceContainer.dispose();
      await EnterpriseSearchAgentContainer.dispose();
      await TokenManagerContainer.dispose();
      await KnowledgeBaseContainer.dispose();
      await editionBoot.dispose();
      await ConfigurationManagerContainer.dispose();
      await MailServiceContainer.dispose();
      await CrawlingManagerContainer.dispose();
      await DesktopProxyContainer.dispose();
      await ApiDocsContainer.dispose();
      await OAuthProviderContainer.dispose();

      // Last: the containers above still hand back Redis-backed services
      // while they dispose. Nothing else closes these -- the provider owns
      // every client it handed out (R11), and on cluster that is a socket to
      // every node.
      await closeAllRedisProviders();

      this.logger.info('Application stopped successfully');
    } catch (error) {
      this.logger.error('Error stopping application', {
        error: error instanceof Error ? error.message : 'Unknown error',
      });
      throw error;
    }
  }

  /** Before the first request: see restored-marks.service.ts. A failure stops the start. */
  async forgetMarksAfterRestore(): Promise<void> {
    await runWithRequestContext({ rootId: newSystemRoot() }, () =>
      forgetMarksAfterRestore(
        KeyValueStoreService.getInstance(loadConfigurationManagerConfig()),
      ),
    );
  }

  /** The part of the same service that runs every minute: a note left while the server ran, and what an older release wrote beside it. */
  private repairHolds(): void {
    for (const part of ['changes', 'accounts'] as const) {
      // A slow pass must not overlap the next one, and the long walk over all accounts must not stop the look at the changes.
      this.holdRepairPasses[part] ??= this.repairHoldsOnce(part).finally(() => {
        this.holdRepairPasses[part] = null;
      });
    }
  }

  private async repairHoldsOnce(part: 'changes' | 'accounts'): Promise<void> {
    try {
      const settled = await runWithRequestContext(
        { rootId: newSystemRoot() },
        () => this.holdRepair[part](),
      );
      if (settled > 0)
        this.logger.info('Settled the holds of accounts', { part, settled });
    } catch (error) {
      this.logger.error('Failed to settle the holds of accounts', {
        part,
        error: error instanceof Error ? error.message : 'Unknown error',
      });
    }
  }

  async runMigration(): Promise<void> {
    await this.recordStores();
    // Migrations can take a while (the scheduled-jobs backfill enumerates
    // every org). Defer the body so callers (the startup IIFE) return
    // immediately and the server keeps accepting traffic. Failures here
    // are logged but never crash the process — startup must succeed even
    // if a migration cannot run this boot.
    setImmediate(async () => {
      await runWithRequestContext({ rootId: newSystemRoot() }, async () => {
        try {
          // First, and on its own: custom sources are not told who has an address before it has looked at the organisation.
          this.repairHolds();
          this.holdRepairTimer = setInterval(
            () => this.repairHolds(),
            HOLD_REPAIR_INTERVAL_MS,
          );
          this.holdRepairTimer.unref();
          this.logger.info('Running migration...');
          const scheduler =
            this.crawlingManagerContainer.get<CrawlingSchedulerService>(
              CrawlingSchedulerService,
            );
          const appConfig = await loadAppConfig();
          const migrations =
            this.configurationManagerContainer.get(MigrationService);
          // Before the migration: the repair is the safety net, so a failed migration must not turn it off.
          // A schedule that failed to be written after a save would otherwise stay missing for ever.
          this.scheduleRepairTimer = setInterval(() => {
            if (this.scheduleRepairPass) return; // a slow pass must not overlap the next one
            this.scheduleRepairPass = runWithRequestContext(
              { rootId: newSystemRoot() },
              () => migrations.repairConnectorSchedules(scheduler, appConfig),
            ).finally(() => {
              this.scheduleRepairPass = null;
            });
          }, SCHEDULE_REPAIR_INTERVAL_MS);
          this.scheduleRepairTimer.unref();
          await migrations.runMigration({
            scheduler,
            appConfig,
            dynamicClientOrg: () => dynamicClientOrg(),
          });
          this.logger.info('Migration completed successfully');
        } catch (error) {
          this.logger.error('Failed to run migration', {
            error: error instanceof Error ? error.message : 'Unknown error',
          });
        }
      });
    });
  }

  private setupApiDocs(): void {
    try {
      // Mount the API documentation UI at /api/v1/docs
      this.app.use(
        '/api/v1/docs',
        applyApiDocsCsp(this.requireHeaderPolicy()),
        createApiDocsRouter(this.apiDocsContainer),
      );
      this.logger.info('API documentation initialized at /api/v1/docs');
    } catch (error) {
      this.logger.error('Failed to initialize API documentation', {
        error: error instanceof Error ? error.message : 'Unknown error',
      });
    }
  }

  /** Keeps the store record (libs/config/store-record.ts) once an organisation exists. A failure is only logged. */
  async recordStores(): Promise<void> {
    const warning = await recordStores(
      process.env,
      async () => (await getOrgRepository().countLive()) > 0,
    );
    if (warning) Logger.getInstance(loggerConfig).warn(warning);
  }

  /**
   * Run migration from etcd to Redis BEFORE loading app config.
   * This ensures secrets exist in Redis before we try to read them.
   * Must be called before initialize().
   */
  async preInitMigration(): Promise<void> {
    Object.assign(appStart, { env: process.env, mayMake: false });
    const logger = Logger.getInstance(loggerConfig);
    await loadPlugins();
    // The process monitor makes this check before it starts any service; a direct start of the API has only this one.
    const stores = checkStores(process.env);
    if (stores.warning) logger.warn(stores.warning);
    if (stores.refusal) throw new StoreRecordRefused(stores.refusal);
    const configurationManagerConfig = loadConfigurationManagerConfig();

    if (configurationManagerConfig.storeType !== StoreType.Redis) {
      logger.debug('KV store is not Redis, skipping pre-init migration check');
      return;
    }

    // Everything below reads Redis, which may still be starting: wait for it as the settings store itself does, since a
    // client here gives up after a few quick attempts
    await this.startupRedisProvider();
    await KeyValueStoreService.getInstance(
      configurationManagerConfig,
    ).connect();

    const migrationConfig = {
      etcd: {
        host: configurationManagerConfig.storeConfig.host,
        // `parseInt` reads 2379abc as 2379, where a refusal would then count as "no etcd is there"
        port: process.env.ETCD_PORT
          ? Number(process.env.ETCD_PORT)
          : configurationManagerConfig.storeConfig.port,
        dialTimeout: configurationManagerConfig.storeConfig.dialTimeout,
        tls: configurationManagerConfig.storeConfig.tls,
      },
      redis: {
        host: configurationManagerConfig.redisConfig.host,
        port: configurationManagerConfig.redisConfig.port,
        username: configurationManagerConfig.redisConfig.username || undefined,
        password: configurationManagerConfig.redisConfig.password,
        db: configurationManagerConfig.redisConfig.db,
        keyPrefix: configurationManagerConfig.redisConfig.keyPrefix,
        tls: configurationManagerConfig.redisConfig.tls,
      },
    };
    const migration = new KVStoreMigrationService(migrationConfig);
    // nothing is written, claimed or marked on a Redis whose stamp this build refuses
    await assertOpensDataEdition(
      KeyValueStoreService.getInstance(configurationManagerConfig),
    );

    // An existing install whose Redis lacks its settings (libs/config/empty-redis-guard.ts) starts only after the copy
    // below has brought them, or on a printed code. The move code already accepts Redis as it is.
    const settings = (): KeyValueStoreService =>
      KeyValueStoreService.getInstance(configurationManagerConfig);
    if (!declinesEtcd(process.env))
      await waitForOtherStart(process.env, settings());
    const lost =
      !declinesEtcd(process.env) &&
      (await holdsNoSettings(settings())) &&
      (emptyStartAccepted(process.env) ||
        (await isExistingInstall(process.env)));

    // The code asks for empty settings: nothing is copied, and no later start copies an etcd that comes back over what
    // is saved from now on.
    if (lost && emptyStartAccepted(process.env)) {
      // used before the flag, so that no stop in between leaves a code that counts over a copy that never will
      if (
        await acceptAtStart(
          process.env,
          () => holdsNoSettings(settings()),
          () => migration.markCompleted(),
        )
      ) {
        logger.warn(
          'Starting with empty settings, as PIPESHUB_STORES_CHANGE accepts: enter connectors, AI models and mail settings again.',
        );
      }
      // else another replica has just used it, and the entry is made or refused where it is loaded
      return;
    }
    const notAsked = await this.copyFromEtcd(
      migration,
      migrationConfig,
      lost,
      () => holdsNoSettings(settings()),
    );

    // another replica may have used the code since it was looked at above
    if (lost) await waitForOtherStart(process.env, settings());
    const stillLost = lost && (await holdsNoSettings(settings()));
    const recorded = etcdCopy(process.env) === 'never';
    // Whichever way the step above ended, a part of a copy is not run on: etcd may have gone, or never been asked
    if (await migration.isCopyUnfinished())
      throw this.unfinishedCopyRefusal(
        migration,
        migrationConfig,
        stillLost,
        notAsked,
      );
    if (stillLost) {
      const refusal = emptyInstallRefusal(process.env, {
        recorded,
        ...((await migration.isMigrationCompleted()) && {
          doneFlag: migration.redisNames().key(MIGRATION_FLAG_KEY),
        }),
      });
      throw new StoreRecordRefused(withEtcdReason(refusal.message, notAsked));
    }
    // Last, since the refusals above name a better way on. Only the flag says that another start finished the copy: the
    // mark of an unfinished one may be gone, from a Redis that failed over, while a part of the settings is there.
    if (notAsked && !(await migration.isMigrationCompleted()))
      throw new StoreRecordRefused(
        etcdSilentMessage(notAsked, migration.etcdAddress()),
      );
  }

  /** For a start that finds a part of a copy in Redis. */
  private unfinishedCopyRefusal(
    migration: KVStoreMigrationService,
    migrationConfig: MigrationConfig,
    lost: boolean,
    notAsked?: EtcdLost,
  ): StoreRecordRefused {
    const copy = etcdCopy(process.env);
    return new StoreRecordRefused(
      withEtcdReason(
        unfinishedCopyMessage(
          migration,
          copy === 'never',
          migrationConfig.redis.db,
          lost ? printedCode(process.env) : undefined,
          copy === 'required' ? pendingMoveCode(process.env) : undefined,
        ),
        notAsked,
      ),
    );
  }

  /** Returns why etcd could not be asked, where nothing else has settled whether Redis holds its settings. */
  private async copyFromEtcd(
    migration: KVStoreMigrationService,
    migrationConfig: MigrationConfig,
    lost: boolean,
    stillLost: () => Promise<boolean>,
  ): Promise<EtcdLost | undefined> {
    const logger = Logger.getInstance(loggerConfig);
    // only an install with a namespace can have had its copy made outside it
    const namespaced = Boolean(process.env.REDIS_KEY_NAMESPACE);
    const sayOutside = (found: CopiedOutside): void => {
      if (found === true) logger.warn(copyOutsideNamespaceWarning(migration));
      if (found === 'unknown')
        logger.warn(unreadableOutsideNamespaceWarning(migration));
    };

    // Said on Redis before the record says it (recordStores, once the app is up): a start that dies in between, or a
    // copy made without the namespace, must not lead a later start to copy etcd after all.
    if (declinesEtcd(process.env)) {
      try {
        await acceptAtStart(process.env, stillLost, async () => {
          await this.startupRedisProvider();
          await migration.markCompleted();
        });
      } catch (error) {
        throw new StoreRecordRefused(
          [
            `PIPESHUB_STORES_CHANGE accepts Redis as it is, but the key ${migration.redisNames().key(MIGRATION_FLAG_KEY)},`,
            `which says so, could not be written: ${(error as Error).message}.`,
            'Nothing was changed. Make Redis reachable and writable, then start again with the code still set.',
          ].join('\n'),
        );
      }
      return undefined;
    }

    const copy = etcdCopy(process.env);
    // Once the record names Redis nothing is copied into it: the app only says where an earlier copy may lie.
    if (copy === 'never' || !process.env.ETCD_URL) {
      logger.debug('No copy to make, skipping pre-init migration check');
      if (namespaced) {
        try {
          await this.startupRedisProvider();
          sayOutside(await migration.copiedOutsideNamespace());
        } catch (error) {
          logger.warn('Could not look for a copy outside the namespace', {
            error: (error as Error).message,
          });
        }
      }
      return undefined;
    }

    logger.info('Checking KV store migration status before loading config...');
    // initialize() has not run yet, and the copy's first read already needs the provider
    await this.startupRedisProvider();
    const outside = namespaced
      ? await migration.copiedOutsideNamespace()
      : false;
    // Where the earlier copy went astray and the app has since saved anything in its namespace, what is there is newer
    // than etcd: a copy would bring back what was deleted since. Read before this start writes anything.
    // Not asked over the mark of a copy: what is in the namespace then came from etcd, also where etcd has changed since
    try {
      if (
        copy === 'allowed' &&
        outside !== false &&
        !(await migration.isCopyUnfinished()) &&
        (await migration.isRedisInUse())
      ) {
        sayOutside(outside);
        return undefined;
      }
    } catch (error) {
      if (error instanceof EtcdLost) return error;
      throw error;
    }
    // `required`: the settings are in etcd, so an empty answer is not a copy and the next start tries again
    let notAsked: EtcdLost | undefined;
    let migrationResult: MigrationResult | null = null;
    try {
      migrationResult = await checkAndMigrateIfNeeded(migrationConfig, {
        // nor is it where the copy went astray: an empty or wrong etcd must not end the chance to copy from the right one
        // nor where the install lacks its settings: an empty etcd must not end the chance to copy from the right one
        markEmpty: copy !== 'required' && outside === false && !lost,
        ...(lost && { requires: configPaths.secretKeys }),
        ...(copy === 'required' && { moveCode: pendingMoveCode(process.env) }),
      });
    } catch (error) {
      if (!(error instanceof EtcdLost)) throw error;
      notAsked = error;
    }
    // the same, found during the copy. Not where another start has finished it since, and a difference found before is
    // the operator's to settle.
    if (
      migrationResult?.silent &&
      !migrationResult.success &&
      !migrationResult.conflicts
    ) {
      notAsked = migrationResult.silent;
      migrationResult = null;
    }

    if (migrationResult !== null) {
      if (migrationResult.success) {
        logger.info('KV store migration completed successfully', {
          migratedKeys: migrationResult.migratedKeys.length,
        });
      } else {
        // the operator's to resolve, so it is shown as its own instructions, like the store record's refusal, and
        // only there: index.ts prints what is thrown
        if (migrationResult.conflicts)
          throw new StoreRecordRefused(migrationResult.error ?? '');
        logger.error('KV store migration failed', {
          error: migrationResult.error,
          failedKeys: migrationResult.failedKeys,
        });
        throw new Error(`KV store migration failed: ${migrationResult.error}`);
      }
    } else if (!notAsked) {
      logger.info(
        'KV store migration not needed (already completed or etcd not available)',
      );
    }

    if (!notAsked && (migrationResult?.migratedKeys.length ?? 0) === 0)
      sayOutside(outside);

    if (copy === 'required') {
      // the only way the record moves off etcd by itself, whoever copied or set the flag
      const differences = await migration.differencesFromEtcd();
      const compared = Array.isArray(differences);
      if (
        !(compared && differences.length === 0) &&
        etcdCopy(process.env) !== 'never'
      ) {
        // a flag an earlier start set says nothing about what etcd holds now
        if (!(await migration.isMigrationCompleted())) {
          // Refused here, not by the caller's next look: another start may have set the flag by then, which says that a
          // copy ended and not that Redis holds what etcd holds, or the mark may be gone.
          if (await migration.isCopyUnfinished())
            throw this.unfinishedCopyRefusal(
              migration,
              migrationConfig,
              await stillLost(),
              notAsked,
            );
          throw new StoreRecordRefused(
            withEtcdReason(etcdNotCopied(process.env).message, notAsked),
          );
        }
        const { prefix } = migration.redisNames();
        throw compared
          ? etcdCopiedEarlier(process.env, prefix, differences)
          : new StoreRecordRefused(
              withEtcdReason(
                etcdNotCompared(process.env, prefix).message,
                differences ?? undefined,
              ),
            );
      }
      // the record leaves etcd only once Redis has the entry: it can still be copied from there until then
      if (await stillLost()) return undefined;
      const warning = recordEtcdCopy(process.env);
      if (warning) logger.warn(warning);
      // Redis was found to hold what etcd holds, or another start has recorded it
      return undefined;
    }
    return notAsked;
  }

  private setupSlackEventsProxy(): void {
    const slackBotPort = parseInt(process.env.SLACK_BOT_PORT || '3020', 10);

    this.app.use(
      '/slack/events',
      // Logs name this route's caller slack; usage classification still reads only the client headers.
      // Slack sends no request id: a person's message starts the work, so it gets a user-initiated `web-` id.
      (req: Request, _res: Response, next: NextFunction) => {
        req.headers[HEADER_CHANNEL] = 'slack';
        if (!sanitizeRootId(req.get(HEADER_REQUEST_ID))) {
          req.headers[HEADER_REQUEST_ID] =
            `web-${randomUUID().replace(/-/g, '')}`;
        }
        next();
      },
      // Mounted before the global middleware: binds the request's id here (it reads headers only, not the raw body).
      requestContextMiddleware,
      createSlackEventsRateLimiter(
        this.logger,
        slackEventsRateLimitPerMinute(),
      ),
      (req, res) => {
        let refused = false;
        const refuse = (): void => {
          refused = true;
          this.logger.warn('Slack event refused: body too large', {
            max_body_bytes: MAX_SLACK_EVENT_BODY_BYTES,
          });
          // The bot may have answered before the whole body arrived: then only the connection is left to close.
          if (res.headersSent) req.destroy();
          else refuseOversizedSlackEvent(req, res);
        };
        if (declaresOversizedSlackEvent(req)) {
          refuse();
          return;
        }
        // A reset errors both proxyReq and proxyRes: log and close once.
        const fail = (err: Error): void => {
          // Refusing a body destroys proxyReq, which reports that as an error.
          if (refused || res.destroyed) return;
          this.logger.error('Slack events proxy error', { error: err.message });
          if (res.headersSent) res.destroy();
          else res.status(502).json({ error: 'Slack bot service unavailable' });
        };
        const proxyReq = http.request(
          {
            hostname: 'localhost',
            port: slackBotPort,
            path: '/slack/events',
            method: req.method,
            // The sanitised root id, not the caller's raw header.
            headers: { ...req.headers, ...injectRequestHeaders() },
          },
          (proxyRes) => {
            res.writeHead(proxyRes.statusCode || 502, proxyRes.headers);
            // pipe() leaves `res` open when the bot's answer is cut midway.
            proxyRes.on('error', fail);
            proxyRes.pipe(res);
            // A client that leaves mid-answer must not leave the upstream read open.
            releaseOnClientClose(res, proxyRes);
          },
        );
        proxyReq.on('error', fail);
        // A client that leaves before the bot answers must not leave the upstream request open.
        res.on('close', () => {
          if (!res.writableFinished && !proxyReq.destroyed) proxyReq.destroy();
        });

        // A chunked body declares no length. Counted ahead of the pipe, so the bot never gets more than the limit.
        let received = 0;
        req.on('data', (chunk: Buffer) => {
          received += chunk.length;
          if (refused || received <= MAX_SLACK_EVENT_BODY_BYTES) return;
          req.unpipe(proxyReq);
          proxyReq.destroy();
          refuse();
        });
        req.pipe(proxyReq);
      },
    );
  }

  async addOAuthServicesToAuthMiddleware(): Promise<void> {
    try {
      const oauthTokenService =
        this.oauthProviderContainer.get<OAuthTokenService>('OAuthTokenService');
      registerOAuthTokenService(oauthTokenService);
      this.logger.info(
        'OAuth token service registered for AuthMiddleware factory',
      );
    } catch (error) {
      this.logger.warn('Failed to register OAuth token service', {
        error: error instanceof Error ? error.message : 'Unknown error',
      });
    }
  }
}
