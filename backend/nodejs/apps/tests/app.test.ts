import { editionBoot } from '../src/config';
import { checkStores } from '../src/libs/config/store-record';
import { resetRedisProviderRegistry } from '../src/libs/services/redis/connectionProviderFactory';
import { getOrgRepository } from '../src/libs/repositories/org';
import path from 'path';
import os from 'os';
import fs from 'fs';
import {
  resetSessionEndReplay,
  stopSessionEndReplay,
} from '../src/libs/utils/session-end-replay';
import { setSeatGuard } from '../src/libs/edition/seat-guard';
import { setSignInGate } from '../src/libs/edition/sign-in-gate';
import {
  setStorageReplicaProblemReader,
  storageReplicaProblem,
  type StorageReplicaProblemReader,
} from '../src/modules/storage/utils/replicas';
import { recordOrgHarnessReader } from '../src/modules/agent-harness/config';
import { installOrgLifecycleService } from '../src/modules/user_management/services/org-lifecycle.service';
import { installOrgEraser } from '../src/modules/user_management/janitor/org-purge.task';
import { installOrgEraseHooks } from '../src/libs/services/org-erase/hooks';
import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import * as etcd3 from 'etcd3';
import { GRPCDeadlineExceededError } from 'etcd3';
import express from 'express';
import http from 'http';
import net, { AddressInfo } from 'net';
import { once } from 'events';
import { inspect } from 'util';
import { Container } from 'inversify';
import { Application } from '../src/app';
import {
  isShuttingDown,
  resetActiveRunsForTests,
  trackRun,
} from '../src/modules/enterprise_search/utils/active-runs';
import { createMockLogger, MockLogger } from './helpers/mock-logger';
import { Logger } from '../src/libs/services/logger.service';
import * as telemetryModule from '../src/plugins/telemetry-push/telemetry.service';
import telemetryPushPlugin from '../src/plugins/telemetry-push';
import { plugins as builtPlugins } from '../src/plugins.generated';
import { resetPlugins } from '../src/libs/plugins';
import * as metricsRefreshModule from '../src/plugins/telemetry/metrics.refresh.service';
import { KeyValueStoreFactory } from '../src/libs/keyValueStore/keyValueStoreFactory';
import { KeyValueStoreService } from '../src/libs/services/keyValueStore.service';
import {
  emptyStartCode,
  OTHER_START_WAIT,
} from '../src/libs/config/empty-redis-guard';
import { ConfigService } from '../src/modules/tokens_manager/services/cm.service';
import * as organisationsModule from '../src/libs/config/organisations';
import * as dataEditionModule from '../src/libs/config/data-edition';
import { OutboxDispatcher } from '../src/libs/services/outbox/outbox.dispatcher';
import { MigrationService } from '../src/modules/configuration_manager/services/migration.service';
import { NotificationService } from '../src/modules/notification/service/notification.service';
import * as appConfigModule from '../src/modules/tokens_manager/config/config';
import * as cmConfigModule from '../src/modules/configuration_manager/config/config';
import * as messageBrokerModule from '../src/libs/services/message-broker.factory';
import * as kvMigrationModule from '../src/libs/keyValueStore/migration/kvStoreMigration.service';
import * as oauthProviderModule from '../src/libs/services/oauth-token-service.provider';
import * as rateLimitModule from '../src/libs/middlewares/rate-limit.middleware';
import { ErrorMiddleware } from '../src/libs/middlewares/error.middleware';
import { INVALID_PATH_SEGMENT_MESSAGE } from '../src/libs/middlewares/safe-path-params.middleware';
import * as apiProcessesModule from '../src/libs/services/api-processes';
import {
  entityUserWriteJwtGenerator,
  fetchConfigJwtGenerator,
} from '../src/libs/utils/createJwt';
import { RedisConnectionProviderFactory } from '../src/libs/services/redis/connectionProviderFactory';
import * as redisConnectionProviderFactoryModule from '../src/libs/services/redis/connectionProviderFactory';
import { TokenManagerContainer } from '../src/modules/tokens_manager/container/token-manager.container';
import { ConfigurationManagerContainer } from '../src/modules/configuration_manager/container/cm_container';
import { StorageContainer } from '../src/modules/storage/container/storage.container';
import { UserManagerContainer } from '../src/modules/user_management/container/userManager.container';
import { AuthServiceContainer } from '../src/modules/auth/container/authService.container';
import { EnterpriseSearchAgentContainer } from '../src/modules/enterprise_search/container/es.container';
import { KnowledgeBaseContainer } from '../src/modules/knowledge_base/container/kb_container';
import { MailServiceContainer } from '../src/modules/mail/container/mailService.container';
import { CONVERSATION_TYPES } from '../src/modules/enterprise_search/services/conversation/conversation.types';
import { conversationEdition } from '../src/config';
import * as availability from '../src/modules/dashboards/availability';
import { DASHBOARDS_AVAILABLE } from '../src/modules/dashboards/availability';
import { DashboardsFeature } from '../src/modules/dashboards/feature';
import { NotificationContainer } from '../src/modules/notification/container/notification.container';
import { CrawlingManagerContainer } from '../src/modules/crawling_manager/container/cm_container';
import { OAuthProviderContainer } from '../src/modules/oauth_provider/container/oauth.provider.container';
import { ToolsetsContainer } from '../src/modules/toolsets/container/toolsets.container';
import { ApiDocsContainer } from '../src/modules/api-docs/docs.container';
import { StoreType } from '../src/libs/keyValueStore/constants/KeyValueStoreType';

// Route factory modules — stubbed so configureRoutes() doesn't resolve real DI services
import * as healthRoutes from '../src/modules/tokens_manager/routes/health.routes';
import * as buildInfoRoutes from '../src/modules/tokens_manager/routes/build-info.routes';
import * as userRoutes from '../src/modules/user_management/routes/users.routes';
import * as userGroupRoutes from '../src/modules/user_management/routes/userGroups.routes';
import * as orgRoutes from '../src/modules/user_management/routes/org.routes';
import * as userAccountRoutes from '../src/modules/auth/routes/userAccount.routes';
import * as orgAuthConfigRoutes from '../src/modules/auth/routes/orgAuthConfig.routes';
import * as storageRoutes from '../src/modules/storage/routes/storage.routes';
import * as esRoutes from '../src/modules/enterprise_search/routes/es.routes';
import * as codeGraphRoutes from '../src/modules/enterprise_search/routes/code-graph.routes';
import * as graphViewRoutes from '../src/modules/enterprise_search/routes/graph-view.routes';
import * as connectorRoutes from '../src/modules/tokens_manager/routes/connectors.routes';
import * as oauthRoutes from '../src/modules/tokens_manager/routes/oauth.routes';
import * as kbRoutes from '../src/modules/knowledge_base/routes/kb.routes';
import * as artifactsRoutes from '../src/modules/artifacts/routes/artifacts.routes';
import * as notificationRoutes from '../src/modules/notification/routes/notification.routes';
import * as cmRoutes from '../src/modules/configuration_manager/routes/cm_routes';
import * as openaiModelsRoutes from '../src/modules/configuration_manager/routes/openai_models.routes';
import * as openaiCompatRoutes from '../src/modules/openai_compat/routes/openai_compat.routes';
import * as mailRoutes from '../src/modules/mail/routes/mail.routes';
import * as supportRoutes from '../src/modules/support/support.routes';
import * as crawlingRoutes from '../src/modules/crawling_manager/routes/cm_routes';
import * as oauthProviderRoutes from '../src/modules/oauth_provider/routes/oauth.provider.routes';
import * as agentRegistrationRoutes from '../src/modules/oauth_provider/routes/agent-registration.routes';
import * as oauthClientsRoutes from '../src/modules/oauth_provider/routes/oauth.clients.routes';
import * as patRoutes from '../src/modules/oauth_provider/routes/pat.routes';
import * as mcpRoutes from '../src/modules/mcp/routes/mcp.routes';
import {
  MCP_BODY_TOO_LARGE_MESSAGE,
  MCP_JSON_BODY_LIMIT_BYTES,
} from '../src/modules/mcp/middlewares/mcp-body.middleware';
import * as oidcRoutes from '../src/modules/oauth_provider/routes/oid.provider.routes';
import * as apiDocsRoutes from '../src/modules/api-docs/docs.routes';
import * as toolsetsRoutes from '../src/modules/toolsets/routes/toolsets_routes';
import * as teamsRoutes from '../src/modules/user_management/routes/teams.routes';
import * as serviceAccountsRoutes from '../src/modules/user_management/routes/service-accounts.routes';
import * as serviceTokenRoutes from '../src/modules/oauth_provider/routes/service-token.routes';
import * as agentHarnessRoutes from '../src/modules/agent-harness/transport/internal-routes';
import * as agentHarnessSessionRoutes from '../src/modules/agent-harness/transport/session-routes';
import * as agentHarnessAdminRoutes from '../src/modules/agent-harness/transport/admin-routes';
import * as agentHarnessRunListRoutes from '../src/modules/agent-harness/transport/run-list-routes';
import * as modelAccountRoutes from '../src/modules/agent-harness/transport/model-account-routes';
import * as engineSignInRoutes from '../src/modules/agent-harness/transport/engine-signin-routes';
import * as scheduleRoutes from '../src/modules/agent-harness/transport/schedule-routes';
import * as publicationRoutes from '../src/modules/agent-harness/transport/publication-routes';
import * as agentConfigRoutes from '../src/modules/agent-harness/transport/agent-config-routes';
import * as memoryRoutes from '../src/modules/agent-harness/transport/memory-routes';
import * as inboxRoutes from '../src/modules/agent-harness/transport/inbox-routes';
import * as delegationRoutes from '../src/modules/oauth_provider/routes/delegation.routes';
import * as codingSessionsRoutes from '../src/modules/coding_sessions/routes/coding_sessions.routes';
import * as localReposRoutes from '../src/modules/local_repos/routes/local_repos.routes';
import { MailConsumer } from '../src/modules/mail/services/mail.consumer';
import { BrokerTopic } from '../src/libs/types/messaging.types';
import { envGuard } from './helpers/env-guard';

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

/** Safely restore an env var — handles undefined correctly (delete vs assign) */
function restoreEnv(key: string, original: string | undefined) {
  if (original === undefined) {
    delete process.env[key];
  } else {
    process.env[key] = original;
  }
}

function createMockAppConfig(): appConfigModule.AppConfig {
  return {
    jwtSecret: 'test-jwt-secret',
    scopedJwtSecret: 'test-scoped-jwt-secret',
    cookieSecret: 'test-cookie-secret',
    rsAvailable: 'true',
    communicationBackend: 'http://localhost:3002',
    frontendUrl: 'http://localhost:3001',
    iamBackend: 'http://localhost:3003',
    authBackend: 'http://localhost:3004',
    cmBackend: 'http://localhost:3005',
    kbBackend: 'http://localhost:3006',
    esBackend: 'http://localhost:3007',
    storageBackend: 'http://localhost:3008',
    tokenBackend: 'http://localhost:3009',
    aiBackend: 'http://localhost:8000',
    connectorBackend: 'http://localhost:8088',
    connectorPublicUrl: 'http://localhost:8088',
    indexingBackend: 'http://localhost:8091',
    kafka: { brokers: ['localhost:9092'] },
    redis: { host: 'localhost', port: 6379 },
    mongo: { uri: 'mongodb://localhost:27017', db: 'test' },
    qdrant: { host: 'localhost', port: 6333, apiKey: '', grpcPort: 6334 },
    arango: {
      url: 'http://localhost:8529',
      db: 'test',
      username: 'root',
      password: '',
    },
    etcd: { host: 'http://localhost', port: 2379, dialTimeout: 2000 },
    smtp: null,
    storage: { storageType: 'local', endpoint: '' },
    oauthIssuer: 'http://localhost:3000',
    oauthBackendUrl: 'http://localhost:3000',
    mcpScopes: ['read', 'write'],
    skipDomainCheck: false,
    maxRequestsPerMinute: 1000,
    maxAuthRequestsPerMinute: 10,
    trustProxy: { value: false },
    maxOAuthClientRequestsPerMinute: 1000,
    samlIssuer: 'pipeshub',
    deployment: {
      dataStoreType: 'arangodb',
      messageBrokerType: 'kafka',
      kvStoreType: 'etcd',
      vectorDbType: 'qdrant',
    },
  };
}

function createMockCmConfig(): cmConfigModule.ConfigurationManagerConfig {
  return {
    storeType: StoreType.Redis,
    storeConfig: { host: 'http://localhost', port: 2379, dialTimeout: 2000 },
    redisConfig: {
      host: 'localhost',
      port: 6379,
      password: undefined,
      tls: false,
      db: 0,
      keyPrefix: 'pipeshub:kv:',
    },
    secretKey: 'a'.repeat(64),
    algorithm: 'aes-256-gcm',
  };
}

/**
 * Creates a mock Inversify Container that behaves enough like a real one
 * for the Application class to bind PrometheusService, MigrationService, etc.
 */
function createMockInversifyContainer(): Container {
  const container = new Container();
  return container;
}

/**
 * Stubs all route factory functions so configureRoutes() doesn't try to
 * resolve real services from the mock containers.
 */
function stubAllRouteFactories(sandbox: sinon.SinonSandbox) {
  const dummyRouter = express.Router();

  sandbox.stub(healthRoutes, 'createHealthRouter').returns(dummyRouter);
  // Its probe timer would outlive the test and call real URLs.
  sandbox.stub(healthRoutes, 'watchServiceOutages').returns(undefined as never);
  sandbox.stub(buildInfoRoutes, 'createBuildInfoRouter').returns(dummyRouter);
  sandbox.stub(userRoutes, 'createUserRouter').returns(dummyRouter);
  sandbox.stub(userGroupRoutes, 'createUserGroupRouter').returns(dummyRouter);
  sandbox.stub(orgRoutes, 'createOrgRouter').returns(dummyRouter);
  sandbox
    .stub(userAccountRoutes, 'createUserAccountRouter')
    .returns(dummyRouter);
  sandbox
    .stub(orgAuthConfigRoutes, 'createOrgAuthConfigRouter')
    .returns(dummyRouter);
  sandbox.stub(storageRoutes, 'createStorageRouter').returns(dummyRouter);
  sandbox.stub(esRoutes, 'createConversationalRouter').returns(dummyRouter);
  sandbox.stub(esRoutes, 'createSemanticSearchRouter').returns(dummyRouter);
  sandbox.stub(esRoutes, 'createRetrieveRouter').returns(dummyRouter);
  sandbox
    .stub(esRoutes, 'createAgentConversationalRouter')
    .returns(dummyRouter);
  sandbox.stub(esRoutes, 'createChatSpeechRouter').returns(dummyRouter);
  sandbox.stub(codeGraphRoutes, 'createCodeGraphRouter').returns(dummyRouter);
  sandbox.stub(graphViewRoutes, 'createGraphViewRouter').returns(dummyRouter);
  sandbox.stub(connectorRoutes, 'createConnectorRouter').returns(dummyRouter);
  sandbox.stub(oauthRoutes, 'createOAuthRouter').returns(dummyRouter);
  sandbox.stub(kbRoutes, 'createKnowledgeBaseRouter').returns(dummyRouter);
  sandbox.stub(artifactsRoutes, 'createArtifactsRouter').returns(dummyRouter);
  sandbox.stub(notificationRoutes, 'createNotificationRouter').returns(dummyRouter);
  sandbox.stub(cmRoutes, 'createConfigurationManagerRouter').returns(dummyRouter);
  sandbox.stub(openaiModelsRoutes, 'createOpenAIModelsRouter').returns(dummyRouter);
  sandbox.stub(openaiCompatRoutes, 'createOpenAICompatRouter').returns(dummyRouter);
  sandbox.stub(mailRoutes, 'createMailServiceRouter').returns(dummyRouter);
  sandbox.stub(supportRoutes, 'createSupportRouter').returns(dummyRouter);
  sandbox.stub(supportRoutes, 'createFeedbackRouter').returns(dummyRouter);
  sandbox.stub(crawlingRoutes, 'default').returns(dummyRouter);
  sandbox
    .stub(crawlingRoutes, 'createCrawlingManagerRouter')
    .returns(dummyRouter);
  sandbox
    .stub(oauthProviderRoutes, 'createOAuthProviderRouter')
    .returns(dummyRouter);
  sandbox
    .stub(agentRegistrationRoutes, 'createAgentRegistrationRouter')
    .returns(dummyRouter);
  sandbox
    .stub(oauthClientsRoutes, 'createOAuthClientsRouter')
    .returns(dummyRouter);
  sandbox.stub(patRoutes, 'createPatRouter').returns(dummyRouter);
  sandbox.stub(mcpRoutes, 'createMCPRouter').returns(dummyRouter);
  sandbox.stub(oidcRoutes, 'createOIDCDiscoveryRouter').returns(dummyRouter);
  sandbox.stub(oidcRoutes, 'createAuthMdRouter').returns(dummyRouter);
  sandbox.stub(apiDocsRoutes, 'createApiDocsRouter').returns(dummyRouter);
  sandbox.stub(toolsetsRoutes, 'createToolsetsRouter').returns(dummyRouter);
  sandbox.stub(teamsRoutes, 'createTeamsRouter').returns(dummyRouter);
  sandbox.stub(serviceAccountsRoutes, 'createServiceAccountsRouter').returns(dummyRouter);
  sandbox.stub(serviceTokenRoutes, 'createServiceTokenRouter').returns(dummyRouter);
  sandbox
    .stub(agentHarnessRoutes, 'createAgentHarnessInternalRouter')
    .returns(dummyRouter);
  sandbox
    .stub(agentHarnessSessionRoutes, 'createAgentHarnessSessionRouter')
    .returns(dummyRouter);
  sandbox
    .stub(agentHarnessSessionRoutes, 'createChatHarnessSessionRouter')
    .returns(dummyRouter);
  sandbox
    .stub(agentHarnessAdminRoutes, 'createAgentHarnessAdminRouter')
    .returns(dummyRouter);
  sandbox
    .stub(agentHarnessRunListRoutes, 'createAgentHarnessRunsRouter')
    .returns(dummyRouter);
  sandbox
    .stub(modelAccountRoutes, 'createModelAccountRouter')
    .returns(dummyRouter);
  sandbox
    .stub(engineSignInRoutes, 'createEngineSignInRouter')
    .returns(dummyRouter);
  sandbox.stub(scheduleRoutes, 'createScheduleRouter').returns(dummyRouter);
  sandbox.stub(scheduleRoutes, 'createTriggerRouter').returns(dummyRouter);
  sandbox.stub(publicationRoutes, 'createPublicationRouter').returns(dummyRouter);
  sandbox.stub(agentConfigRoutes, 'createAgentConfigRouter').returns(dummyRouter);
  sandbox.stub(memoryRoutes, 'createMemoryRouter').returns(dummyRouter);
  sandbox.stub(inboxRoutes, 'createInboxRouter').returns(dummyRouter);
  sandbox.stub(delegationRoutes, 'createDelegationRouter').returns(dummyRouter);
  sandbox.stub(codingSessionsRoutes, 'createCodingSessionsRouter').returns(dummyRouter);
  sandbox.stub(localReposRoutes, 'createLocalReposRouter').returns(dummyRouter);
}

/**
 * Sets up stubs for all container initializations so Application.initialize()
 * can run without real databases/services.
 */
function stubListeners(sandbox: sinon.SinonSandbox, app: Application) {
  const server = (app as any).server as http.Server;
  sandbox
    .stub(server, 'listen')
    .callsFake((...args: any[]) => {
      (args[args.length - 1] as () => void)();
      return server;
    });
  const internal = (app as any).internalServer as http.Server;
  sandbox
    .stub(internal, 'listen')
    .callsFake((...args: any[]) => {
      (args[args.length - 1] as () => void)();
      return internal;
    });
}

function stubAllContainers(sandbox: sinon.SinonSandbox) {
  // Stub route factories so configureRoutes() doesn't blow up
  stubAllRouteFactories(sandbox);

  // Telemetry — never start the real push loop / Mongo-backed gauge refresh
  sandbox.stub(telemetryModule, 'startTelemetry');
  sandbox.stub(metricsRefreshModule, 'startOrgMetricsRefresh');
  // Its timer would outlive the test and write the shared gauges.
  sandbox.stub(metricsRefreshModule, 'startInstallMetricsRefresh');
  // OutboxDispatcher.start is stubbed for every case in the suite's beforeEach.
  sandbox.stub(KeyValueStoreService, 'getInstance').returns({} as any);
  // A build without the push plug-in reads and watches the stored Data Collection setting.
  const kv = KeyValueStoreService.getInstance(undefined as any) as any;
  kv.get = async () => null;
  kv.watchKey = async () => undefined;

  const containers: Record<string, Container> = {};
  const containerClasses = [
    { cls: TokenManagerContainer, name: 'token' },
    { cls: ConfigurationManagerContainer, name: 'cm' },
    { cls: StorageContainer, name: 'storage' },
    { cls: UserManagerContainer, name: 'userManager' },
    { cls: AuthServiceContainer, name: 'auth' },
    { cls: EnterpriseSearchAgentContainer, name: 'es' },
    { cls: KnowledgeBaseContainer, name: 'kb' },
    { cls: MailServiceContainer, name: 'mail' },
    { cls: NotificationContainer, name: 'notification' },
    { cls: CrawlingManagerContainer, name: 'crawling' },
    { cls: OAuthProviderContainer, name: 'oauth' },
    { cls: ToolsetsContainer, name: 'toolsets' },
    { cls: ApiDocsContainer, name: 'apiDocs' },
  ];

  for (const { cls, name } of containerClasses) {
    const c = createMockInversifyContainer();
    // configureRoutes reads it to start the service watcher.
    if (name === 'token')
      c.bind('AppConfig').toConstantValue(createMockAppConfig());
    containers[name] = c;
    sandbox.stub(cls, 'initialize').resolves(c);
  }

  // initialize() builds the outbox dispatcher, which takes the message
  // producer from the user-manager container. Unlike the routers, that is not
  // behind a factory the harness can stub, so the binding has to resolve here
  // as it does in production.
  containers.userManager!.bind('MessageProducer').toConstantValue({
    isConnected: () => true,
    connect: sandbox.stub().resolves(),
    disconnect: sandbox.stub().resolves(),
    publish: sandbox.stub().resolves(),
    publishBatch: sandbox.stub().resolves(),
    healthCheck: sandbox.stub().resolves(true),
  } as any);

  // configureRoutes joins the service-account and service-token services, which
  // live in different containers, so both have to resolve here as they do in
  // production. Unlike the routers, this wiring is not behind a factory the
  // harness can stub.
  containers.userManager!.bind('ServiceAccountsService').toConstantValue({
    setTokenRevoker: sandbox.stub(),
  } as any);
  containers.oauth!.bind('ServiceTokenService').toConstantValue({
    revokeAllForServiceAccount: sandbox.stub().resolves(),
    revokeDelegatedTokensForServiceAccount: sandbox.stub().resolves(),
  } as any);

  // configureRoutes shares the ES container's guards with the projects
  // container, so the binding has to resolve here as it does in production.
  containers.es!.bind(CONVERSATION_TYPES.ConversationGuards).toConstantValue({
    authorize: () => (_req: unknown, _res: unknown, next: () => void) => next(),
    listScope: () => (_req: unknown, _res: unknown, next: () => void) => next(),
    caller: () => (_req: unknown, _res: unknown, next: () => void) => next(),
    runLease: () => (_req: unknown, _res: unknown, next: () => void) => next(),
  } as any);
  containers.es!.bind(CONVERSATION_TYPES.ConversationTurnDeps).toConstantValue({} as any);
  // The application wiring is tested with the default conversation edition.
  sandbox.stub(conversationEdition, 'bind');
  sandbox.stub(conversationEdition, 'mountRoutes');

  // NotificationService mock — needed for initialize() to call .initialize(server)
  const mockNotificationService = {
    initialize: sandbox.stub(),
    shutdown: sandbox.stub(),
  };
  containers['notification']!
    .bind<any>(NotificationService)
    .toConstantValue(mockNotificationService);

  // OAuthTokenService mock — needed for addOAuthServicesToAuthMiddleware
  const mockOAuthTokenService = { validateToken: sandbox.stub() };
  containers['oauth']!
    .bind<any>('OAuthTokenService')
    .toConstantValue(mockOAuthTokenService);

  // CrawlingSchedulerService mock — needed for configureRoutes() and
  // runMigration() which both pull the singleton from the container.
  const {
    CrawlingSchedulerService,
  } = require('../src/modules/crawling_manager/services/crawling_service');
  const mockCrawlingScheduler = {
    scheduleJob: sandbox.stub().resolves({ id: 'mock-job' }),
    removeJob: sandbox.stub().resolves(),
    getJobStatus: sandbox.stub().resolves(null),
  };
  containers['crawling']!
    .bind<any>(CrawlingSchedulerService)
    .toConstantValue(mockCrawlingScheduler);

  return { containers, mockNotificationService, mockOAuthTokenService };
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

/**
 * etcd as the client shows it: a listing of names, and one key with its value and lease. A listing with the values is
 * refused, as one above 4 MiB is.
 */
const fakeEtcd = (keys: Record<string, string>, leased: ReadonlySet<string> = new Set()) => ({
  getAll: () => ({
    options() {
      return this;
    },
    keys: async () => Object.keys(keys),
    exec: async () => {
      throw new Error('8 RESOURCE_EXHAUSTED: Received message larger than max');
    },
  }),
  get: (k: string) => ({
    string: async () => keys[k] ?? null,
    exec: async () => {
      const value = keys[k];
      return { kvs: value === undefined ? [] : [{ value: Buffer.from(value), lease: leased.has(k) ? '7587' : '0' }] };
    },
  }),
  close: async () => {},
});

describe('Application', () => {
  let sandbox: sinon.SinonSandbox;
  let mockLogger: MockLogger;

  beforeEach(() => {
    // Each case loads the build's plug-ins afresh, under its own environment.
    resetPlugins();
    sandbox = sinon.createSandbox();
    mockLogger = createMockLogger();
    sandbox.stub(Logger, 'getInstance').returns(mockLogger as any);
    sandbox.stub(Logger.prototype, 'info');
    sandbox.stub(Logger.prototype, 'error');
    sandbox.stub(Logger.prototype, 'warn');
    sandbox.stub(Logger.prototype, 'debug');
    sandbox.stub(dataEditionModule, 'enforceDataEdition').resolves();
    // A started dispatcher polls the outbox every 2 s for the rest of the worker's life and would
    // claim the rows of a later real-Mongo test file in the same mocha worker.
    sandbox.stub(OutboxDispatcher.prototype, 'start');
    // initialize() starts the licence check: one run at once, then one every 5 minutes, which would log into a later
    // test file in the same mocha worker.
    sandbox.stub(editionBoot, 'startWorkers');
    // start() begins the rewrite of session-end records, which polls the store for the rest of the worker's life; it may start
    // again for each case and is stopped after it.
    resetSessionEndReplay();
  });

  afterEach(() => {
    stopSessionEndReplay();
    sandbox.restore();
    resetPlugins();
    // initialize() installs the edition's seat and sign-in gates; later tests in this worker expect the no-op ones.
    setSeatGuard();
    setSignInGate();
    setStorageReplicaProblemReader();
    // and the per-org harness reader and the org erase services, which reach the live stores; later tests in this
    // worker expect none
    recordOrgHarnessReader(null);
    installOrgLifecycleService(null);
    installOrgEraser(null);
    installOrgEraseHooks(null);
  });

  // =========================================================================
  // Constructor
  // =========================================================================
  describe('constructor', () => {
    it('should create an Application instance', () => {
      const app = new Application();
      expect(app).to.be.instanceOf(Application);
    });

    it('should default port to 3000 when PORT is not set', () => {
      const original = process.env.PORT;
      delete process.env.PORT;
      try {
        const app = new Application();
        // Access private port via cast
        expect((app as any).port).to.equal(3000);
      } finally {
        restoreEnv('PORT', original);
      }
    });

    it('should use PORT from environment variable', () => {
      const original = process.env.PORT;
      process.env.PORT = '4000';
      try {
        const app = new Application();
        expect((app as any).port).to.equal(4000);
      } finally {
        restoreEnv('PORT', original);
      }
    });

    it('should create an Express app and HTTP server', () => {
      const app = new Application();
      expect((app as any).app).to.be.a('function');
      expect((app as any).server).to.be.instanceOf(http.Server);
    });
  });

  // =========================================================================
  // initialize()
  // =========================================================================
  describe('initialize()', () => {
    let mockAppConfig: appConfigModule.AppConfig;
    let mockCmConfig: cmConfigModule.ConfigurationManagerConfig;

    beforeEach(() => {
      mockAppConfig = createMockAppConfig();
      mockCmConfig = createMockCmConfig();

      sandbox.stub(appConfigModule, 'loadAppConfig').resolves(mockAppConfig);
      sandbox
        .stub(cmConfigModule, 'loadConfigurationManagerConfig')
        .returns(mockCmConfig);
      sandbox.stub(messageBrokerModule, 'ensureMessageTopicsExist').resolves();
    });

    it('runs the edition boot hooks while initializing', async () => {
      const app = new Application();
      stubAllContainers(sandbox);
      sandbox.stub(oauthProviderModule, 'registerOAuthTokenService');
      const initialize = sandbox.stub(editionBoot, 'initialize').resolves();
      const mountRawRoutes = sandbox.stub(editionBoot, 'mountRawRoutes');
      const mountRoutes = sandbox.stub(editionBoot, 'mountRoutes');
      const startWorkers = editionBoot.startWorkers as sinon.SinonStub;

      await app.initialize();

      expect(initialize.calledOnce).to.be.true;
      expect(mountRawRoutes.calledOnce).to.be.true;
      expect(mountRawRoutes.calledBefore(mountRoutes)).to.be.true;
      expect(mountRoutes.calledOnce).to.be.true;
      expect(startWorkers.calledOnce).to.be.true;
    });

    it("installs the boot hooks' storage replica reader before the storage container's start-up check", async () => {
      const app = new Application();
      stubAllContainers(sandbox);
      sandbox.stub(oauthProviderModule, 'registerOAuthTokenService');
      const reader = sinon.stub<
        Parameters<StorageReplicaProblemReader>,
        ReturnType<StorageReplicaProblemReader>
      >().resolves('the boot hooks reader answered');
      // The container's start-up log asks the shared check, as StorageContainer.initialize does.
      let startUpAnswer: string | null = null;
      (StorageContainer.initialize as sinon.SinonStub).callsFake(async () => {
        startUpAnswer = await storageReplicaProblem({} as never);
        return createMockInversifyContainer();
      });
      const boot = editionBoot as { storageReplicaProblemReader?: StorageReplicaProblemReader };
      boot.storageReplicaProblemReader = reader;
      try {
        await app.initialize();
      } finally {
        delete boot.storageReplicaProblemReader;
      }

      expect(startUpAnswer).to.equal('the boot hooks reader answered');
      expect(reader.calledOnce).to.be.true;
    });

    it('should initialize all containers and configure the app', async () => {
      const app = new Application();
      const { mockNotificationService } =
        stubAllContainers(sandbox);

      sandbox.stub(oauthProviderModule, 'registerOAuthTokenService');

      await app.initialize();

      // All containers should have been initialized
      expect((TokenManagerContainer.initialize as sinon.SinonStub).calledOnce)
        .to.be.true;
      expect(
        (ConfigurationManagerContainer.initialize as sinon.SinonStub)
          .calledOnce,
      ).to.be.true;
      expect((StorageContainer.initialize as sinon.SinonStub).calledOnce).to.be
        .true;
      expect((UserManagerContainer.initialize as sinon.SinonStub).calledOnce).to
        .be.true;
      expect((AuthServiceContainer.initialize as sinon.SinonStub).calledOnce).to
        .be.true;
      expect(
        (EnterpriseSearchAgentContainer.initialize as sinon.SinonStub)
          .calledOnce,
      ).to.be.true;
      expect((KnowledgeBaseContainer.initialize as sinon.SinonStub).calledOnce)
        .to.be.true;
      expect((MailServiceContainer.initialize as sinon.SinonStub).calledOnce).to
        .be.true;
      expect((NotificationContainer.initialize as sinon.SinonStub).calledOnce)
        .to.be.true;
      expect(
        (CrawlingManagerContainer.initialize as sinon.SinonStub).calledOnce,
      ).to.be.true;
      expect((OAuthProviderContainer.initialize as sinon.SinonStub).calledOnce)
        .to.be.true;
      expect((ToolsetsContainer.initialize as sinon.SinonStub).calledOnce).to.be
        .true;
      expect((ApiDocsContainer.initialize as sinon.SinonStub).calledOnce).to.be
        .true;

      // NotificationService.initialize should have been called with the http server
      expect(mockNotificationService.initialize.calledOnce).to.be.true;
      expect(
        mockNotificationService.initialize.firstCall.args[0],
      ).to.be.instanceOf(http.Server);
    });

    it('should call ensureMessageTopicsExist during initialization', async () => {
      const app = new Application();
      stubAllContainers(sandbox);
      sandbox.stub(oauthProviderModule, 'registerOAuthTokenService');

      await app.initialize();

      const stub =
        messageBrokerModule.ensureMessageTopicsExist as sinon.SinonStub;
      expect(stub.calledOnce).to.be.true;
    });

    it('imports REDIS_PROVIDER_MODULE (R10) before any container or Redis client is built', async () => {
      const app = new Application();
      stubAllContainers(sandbox);
      sandbox.stub(oauthProviderModule, 'registerOAuthTokenService');
      const loadStub = sandbox
        .stub(RedisConnectionProviderFactory, 'ensureProviderModuleLoaded')
        .resolves();

      await app.initialize();

      expect(loadStub.calledOnce).to.be.true;
      // Must run before the broker config (and therefore any Redis client
      // construction) is resolved, or an EE `memorydb` provider that
      // self-registers on import would never be loaded in time.
      const ensureTopicsStub =
        messageBrokerModule.ensureMessageTopicsExist as sinon.SinonStub;
      expect(loadStub.calledBefore(ensureTopicsStub)).to.be.true;
    });

    it('prepares the Redis connection provider (F1) before loadConfigurationManagerConfig builds the bootstrap KV client (T5)', async () => {
      const app = new Application();
      stubAllContainers(sandbox);
      sandbox.stub(oauthProviderModule, 'registerOAuthTokenService');
      const prepareStub = sandbox
        .stub(redisConnectionProviderFactoryModule, 'getPreparedRedisProvider')
        .resolves({} as any);

      await app.initialize();

      expect(prepareStub.calledOnce).to.be.true;
      // An EE MemoryDB provider's `prepare()` resolves rotating IAM
      // credentials (R21); it must run before this call builds the
      // bootstrap KV store's Redis client, or that client is built with a
      // stale/absent credential.
      const loadConfigStub =
        cmConfigModule.loadConfigurationManagerConfig as sinon.SinonStub;
      expect(prepareStub.calledBefore(loadConfigStub)).to.be.true;
    });

    it('should continue initialization even if Kafka topic creation fails', async () => {
      const app = new Application();
      stubAllContainers(sandbox);
      sandbox.stub(oauthProviderModule, 'registerOAuthTokenService');

      (messageBrokerModule.ensureMessageTopicsExist as sinon.SinonStub).rejects(
        new Error('Kafka broker unavailable'),
      );

      // Should NOT throw
      await app.initialize();

      // All containers still initialized
      expect((TokenManagerContainer.initialize as sinon.SinonStub).calledOnce)
        .to.be.true;
    });

    it('should register OAuthTokenService into auth middleware', async () => {
      const app = new Application();
      const { mockOAuthTokenService } = stubAllContainers(sandbox);
      const registerStub = sandbox.stub(
        oauthProviderModule,
        'registerOAuthTokenService',
      );

      await app.initialize();

      expect(registerStub.calledOnce).to.be.true;
      expect(registerStub.firstCall.args[0]).to.equal(mockOAuthTokenService);
    });

    it('RS-11: the internal routes listen on their own host and port, never the public one', async () => {
      const saved = {
        port: process.env.AGENT_HARNESS_INTERNAL_PORT,
        host: process.env.AGENT_HARNESS_INTERNAL_HOST,
      };
      process.env.AGENT_HARNESS_INTERNAL_PORT = '3999';
      process.env.AGENT_HARNESS_INTERNAL_HOST = '127.0.0.1';
      try {
        const app = new Application();
        stubAllContainers(sandbox);
        sandbox.stub(oauthProviderModule, 'registerOAuthTokenService');
        await app.initialize();
        stubListeners(sandbox, app);
        await app.start();
        const internal = (app as any).internalServer as http.Server;
        const listen = internal.listen as unknown as sinon.SinonStub;
        expect(listen.firstCall.args.slice(0, 2)).to.deep.equal([3999, '127.0.0.1']);
        expect(internal).to.not.equal((app as any).server);
      } finally {
        for (const [name, value] of [
          ['AGENT_HARNESS_INTERNAL_PORT', saved.port],
          ['AGENT_HARNESS_INTERNAL_HOST', saved.host],
        ] as const) {
          if (value === undefined) delete process.env[name];
          else process.env[name] = value;
        }
      }
    });

    it('should start telemetry and the org metrics refresh loop', async () => {
      const app = new Application();
      stubAllContainers(sandbox);
      sandbox.stub(oauthProviderModule, 'registerOAuthTokenService');

      await app.initialize();

      // The push plug-in starts it, in a build that has the plug-in.
      expect(
        (telemetryModule.startTelemetry as sinon.SinonStub).callCount,
        'startTelemetry should be called once during initialize',
      ).to.equal(builtPlugins.includes(telemetryPushPlugin) ? 1 : 0);
      expect(
        (metricsRefreshModule.startOrgMetricsRefresh as sinon.SinonStub)
          .calledOnce,
        'startOrgMetricsRefresh should be called once during initialize',
      ).to.be.true;
    });

    it('should not start telemetry when TELEMETRY_COLLECTION_FLAG is off', async () => {
      const previous = process.env.TELEMETRY_COLLECTION_FLAG;
      process.env.TELEMETRY_COLLECTION_FLAG = 'false';
      try {
        const app = new Application();
        stubAllContainers(sandbox);
        sandbox.stub(oauthProviderModule, 'registerOAuthTokenService');

        await app.initialize();

        expect((telemetryModule.startTelemetry as sinon.SinonStub).called).to.be
          .false;
        expect(
          (metricsRefreshModule.startOrgMetricsRefresh as sinon.SinonStub).called,
        ).to.be.false;
      } finally {
        if (previous === undefined) delete process.env.TELEMETRY_COLLECTION_FLAG;
        else process.env.TELEMETRY_COLLECTION_FLAG = previous;
      }
    });

    it('should bind MigrationService to configuration manager container', async () => {
      const app = new Application();
      const { containers } = stubAllContainers(sandbox);
      sandbox.stub(oauthProviderModule, 'registerOAuthTokenService');

      await app.initialize();

      expect(containers['cm']!.isBound(MigrationService)).to.be.true;
    });

    it('should throw and log error if a container initialization fails', async () => {
      const app = new Application();
      const initError = new Error('MongoDB connection refused');
      sandbox.stub(TokenManagerContainer, 'initialize').rejects(initError);

      try {
        await app.initialize();
        expect.fail('Should have thrown');
      } catch (err: any) {
        expect(err.message).to.equal('MongoDB connection refused');
      }
    });

    it('should pass configurationManagerConfig to container initializations', async () => {
      const app = new Application();
      stubAllContainers(sandbox);
      sandbox.stub(oauthProviderModule, 'registerOAuthTokenService');

      await app.initialize();

      // TokenManagerContainer.initialize gets only cmConfig
      const tmStub = TokenManagerContainer.initialize as sinon.SinonStub;
      expect(tmStub.firstCall.args[0]).to.deep.equal(mockCmConfig);

      // ConfigurationManagerContainer.initialize gets cmConfig + appConfig
      const cmStub =
        ConfigurationManagerContainer.initialize as sinon.SinonStub;
      expect(cmStub.firstCall.args[0]).to.deep.equal(mockCmConfig);
      expect(cmStub.firstCall.args[1]).to.deep.equal(mockAppConfig);
    });

    it('should handle OAuthTokenService registration failure gracefully', async () => {
      const app = new Application();
      stubAllContainers(sandbox);

      // Stub registerOAuthTokenService to throw
      sandbox
        .stub(oauthProviderModule, 'registerOAuthTokenService')
        .throws(new Error('Registration failed'));

      // The app overrides this with a try/catch in addOAuthServicesToAuthMiddleware
      // so it should NOT throw
      await app.initialize();
    });
  });

  // =========================================================================
  // configureMiddleware() — tested via HTTP requests to the initialized app
  // =========================================================================
  describe('middleware configuration', () => {
    let app: Application;
    let mockAppConfig: appConfigModule.AppConfig;

    beforeEach(async () => {
      mockAppConfig = createMockAppConfig();
      sandbox.stub(appConfigModule, 'loadAppConfig').resolves(mockAppConfig);
      sandbox
        .stub(cmConfigModule, 'loadConfigurationManagerConfig')
        .returns(createMockCmConfig());
      sandbox.stub(messageBrokerModule, 'ensureMessageTopicsExist').resolves();
      sandbox.stub(oauthProviderModule, 'registerOAuthTokenService');

      app = new Application();
      stubAllContainers(sandbox);
      await app.initialize();
    });

    it('should parse JSON request bodies', async () => {
      // The express app is configured — verify by checking the internal stack
      const expressApp = (app as any).app as express.Express;
      const layerNames = (expressApp as any)._router.stack
        .map((layer: any) => layer.name)
        .filter(Boolean);
      expect(layerNames).to.include('jsonParser');
    });

    it('should parse URL-encoded request bodies', async () => {
      const expressApp = (app as any).app as express.Express;
      const layerNames = (expressApp as any)._router.stack
        .map((layer: any) => layer.name)
        .filter(Boolean);
      expect(layerNames).to.include('urlencodedParser');
    });

    it('should include CORS middleware', async () => {
      const expressApp = (app as any).app as express.Express;
      const layerNames = (expressApp as any)._router.stack
        .map((layer: any) => layer.name)
        .filter(Boolean);
      expect(layerNames).to.include('corsMiddleware');
    });

    // SEC-D-07: the headers are on whatever STRICT_MODE says; an old .env's STRICT_MODE=false relaxes nothing.
    for (const strictMode of [undefined, 'false', 'true']) {
      it(`sends the security headers and no X-Powered-By with STRICT_MODE=${strictMode}`, async () => {
        const original = process.env.STRICT_MODE;
        if (strictMode === undefined) delete process.env.STRICT_MODE;
        else process.env.STRICT_MODE = strictMode;
        try {
          const headerApp = new Application();
          await headerApp.initialize();
          const expressApp = (headerApp as unknown as { app: express.Express }).app;
          const server = expressApp.listen(0);
          try {
            const { port } = server.address() as import('net').AddressInfo;
            for (const page of ['/', '/chat/', '/no-such-page', '/_next/static/missing.js']) {
              const h = (await fetch(`http://127.0.0.1:${port}${page}`)).headers;
              expect(h.get('x-powered-by'), page).to.equal(null);
              expect(h.get('x-frame-options'), page).to.equal('DENY');
              expect(h.get('x-content-type-options'), page).to.equal('nosniff');
              // Without a built UI these end in Express's own error page, which sets its own CSP; X-Frame-Options still holds.
              expect(h.get('content-security-policy'), page).to.be.a('string');
            }
          } finally {
            server.close();
          }
        } finally {
          restoreEnv('STRICT_MODE', original);
        }
      });
    }

    // Raw-body routes (the Slack events proxy, the routes mountRawRoutes adds) answer before the body parsers; their replies carry the headers too.
    it('sends the security headers on raw-body routes', async () => {
      // Reuse the stub when the file's setup has already stubbed it.
      const mountRawRoutes =
        'callsFake' in editionBoot.mountRawRoutes
          ? (editionBoot.mountRawRoutes as sinon.SinonStub)
          : sandbox.stub(editionBoot, 'mountRawRoutes');
      mountRawRoutes.callsFake((target: express.Express) => {
        target.post('/raw-route-probe', (_req, res) => {
          res.status(204).end();
        });
      });
      const rawApp = new Application();
      await rawApp.initialize();
      const expressApp = (rawApp as unknown as { app: express.Express }).app;
      const layerNames: string[] = (expressApp as any)._router.stack.map((layer: any) => layer.name);
      expect(layerNames.indexOf('helmetMiddleware')).to.equal(layerNames.indexOf('expressInit') + 1);

      const server = expressApp.listen(0);
      try {
        const { port } = server.address() as import('net').AddressInfo;
        const res = await fetch(`http://127.0.0.1:${port}/raw-route-probe`, { method: 'POST' });
        expect(res.status).to.equal(204);
        expect(res.headers.get('x-powered-by')).to.equal(null);
        expect(res.headers.get('x-content-type-options')).to.equal('nosniff');
        // Enforced or report-only, depending on the profile; either way the policy is sent.
        expect(
          res.headers.get('content-security-policy') ?? res.headers.get('content-security-policy-report-only'),
        ).to.be.a('string');
      } finally {
        server.close();
      }
    });

    it('runs the operator-key guard after the global rate limiter, so rejected requests still count', async () => {
      const globalRateLimiter: express.RequestHandler = (_req, _res, next) => next();
      sandbox.stub(rateLimitModule, 'createGlobalRateLimiter').returns(globalRateLimiter);
      const orderedApp = new Application();
      await orderedApp.initialize();

      const expressApp = (orderedApp as any).app as express.Express;
      const layerNames: string[] = (expressApp as any)._router.stack.map((layer: any) => layer.name);
      const limiterAt = layerNames.indexOf('globalRateLimiter');
      const guardAt = layerNames.indexOf('operatorKeyGuardMiddleware');
      expect(limiterAt).to.be.greaterThan(-1);
      expect(guardAt).to.be.greaterThan(limiterAt);
    });

    it('has a settings reload repeated in the other API processes only for a token its route accepts', async () => {
      const reload = sandbox.spy(apiProcessesModule, 'reloadInOtherProcesses');
      await new Application().initialize();
      const [verify] = reload.firstCall.args;
      const answer = (token: string) =>
        verify(token).then(() => 'repeated', () => 'left to the route');

      const { jwtSecret, scopedJwtSecret } = mockAppConfig;
      expect(await answer(fetchConfigJwtGenerator('user', 'org', scopedJwtSecret))).to.equal('repeated');
      for (const [what, token] of [
        ['none', ''],
        ['another secret', fetchConfigJwtGenerator('user', 'org', jwtSecret)],
        ['another scope', entityUserWriteJwtGenerator('user', 'org', scopedJwtSecret)],
      ]) {
        expect(await answer(token!), what).to.equal('left to the route');
      }
    });

    it('writes an access-log line for API requests in any letter case, and none for pages', async () => {
      const expressApp = (app as any).app as express.Express;
      const server = http.createServer(expressApp);
      await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
      const { port } = server.address() as AddressInfo;
      const get = (path: string) =>
        new Promise<void>((resolve, reject) => {
          http
            .get({ host: '127.0.0.1', port, path }, (res) => {
              res.resume();
              res.on('end', resolve);
            })
            .on('error', reject);
        });
      try {
        for (const path of ['/api/v1/access-log-probe', '/API/v1/access-log-probe-upper', '/access-log-probe-page']) {
          await get(path);
        }
      } finally {
        await new Promise<void>((resolve) => server.close(() => resolve()));
      }

      const accessLines = (mockLogger.info as sinon.SinonStub).getCalls()
        .filter((call) => call.args[0] === 'http.request.end')
        .map((call) => call.args[1])
      // Two API requests (any case), none for the page; the raw path is never on the line.
      expect(accessLines).to.have.length(2)
      for (const fields of accessLines) {
        // The app's catch-all API 404 route answers them.
        expect(fields).to.include({ method: 'GET', route: '*', status: 404, error_class: 'not_found' })
        expect(JSON.stringify(fields)).to.not.include('access-log-probe')
      }
    });

    it('answers for dashboards as for an unknown address while either of their two switches is off', async () => {
      // The constant of the build is off: then not even an organisation whose flag is on has them. Once it is on: the flag is off.
      sandbox.stub(DashboardsFeature, 'isOn').resolves(!DASHBOARDS_AVAILABLE);
      const served = (app as any).app as express.Express;
      const server = http.createServer((req, res) => void served(req, res));
      await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
      const { port } = server.address() as AddressInfo;
      const ownToEachRequest = new Set(['date', 'x-request-id', 'etag', 'ratelimit-remaining', 'ratelimit-reset']);
      const ask = (method: string, path: string, headers: Record<string, string>, body?: string): Promise<string> =>
        new Promise((resolve, reject) => {
          const req = http.request(
            { host: '127.0.0.1', port, method, path, agent: false, headers: { ...(body === undefined ? {} : { 'content-type': 'application/json' }), 'x-request-id': 'same', ...headers } },
            (res) => {
              const chunks: Buffer[] = [];
              res.on('data', (c: Buffer) => chunks.push(c));
              res.on('end', () => {
                const said = Object.entries(res.headers).filter(([name]) => !ownToEachRequest.has(name));
                resolve(JSON.stringify([res.statusCode, said.sort(), Buffer.concat(chunks).toString()]).replace(/dashboardz/g, 'dashboards'));
              });
            },
          );
          req.on('error', reject);
          req.end(body);
        });
      const claims = Buffer.from(JSON.stringify({ orgId: '64f0c0ffee0000000000000a', userId: '64f0c0ffee0000000000000b' })).toString('base64url');
      const id = '/64f0c0ffee0000000000000d';
      const addresses = ['', '/', '//', '/capabilities', '/preview', id, `/${id}`, `${id}/results`, '?search=x', '/%zz', ...(DASHBOARDS_AVAILABLE ? [] : ['?search=%3Cscript%3Ealert(1)%3C/script%3E'])];
      // A build that serves them leaves markup to the routes, whose own checks tell it from script.
      const bodies = ['{"definition":{}}', '{"a":', '[1]', ...(DASHBOARDS_AVAILABLE ? [] : ['{"definition":{"title":"<script>alert(1)</script>"}}'])];
      try {
        for (const headers of [{}, { authorization: `Bearer eyJhbGciOiJIUzI1NiJ9.${claims}.x` }] as Record<string, string>[])
          for (const address of addresses)
            for (const [method, body] of [['GET'], ['HEAD'], ['DELETE'], ['OPTIONS'], ...bodies.flatMap((b) => [['POST', b], ['PUT', b]])] as [string, string?][])
              expect(await ask(method, `/api/v1/dashboards${address}`, headers, body), `${method} ${address} ${body ?? ''}`).to.equal(
                await ask(method, `/api/v1/dashboardz${address}`, headers, body),
              );
      } finally {
        server.closeAllConnections();
        await new Promise<void>((resolve) => server.close(() => resolve()));
      }
    });

    it('keeps no refusal of a body it cannot read where dashboards are served, and changes nothing where they are not', async () => {
      const post = async (served: express.Express, path: string, body: string): Promise<[number, string | undefined, string]> => {
        const server = http.createServer((req, res) => void served(req, res));
        await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
        try {
          return await new Promise((resolve, reject) => {
            const req = http.request(
              { host: '127.0.0.1', port: (server.address() as AddressInfo).port, method: 'POST', path, agent: false, headers: { 'content-type': 'application/json', 'x-request-id': 'same' } },
              (res) => {
                const chunks: Buffer[] = [];
                res.on('data', (c: Buffer) => chunks.push(c));
                res.on('end', () => resolve([res.statusCode ?? 0, res.headers['cache-control'], Buffer.concat(chunks).toString()]));
              },
            );
            req.on('error', reject);
            req.end(body);
          });
        } finally {
          server.closeAllConnections();
          await new Promise<void>((resolve) => server.close(() => resolve()));
        }
      };
      sandbox.stub(availability, 'DASHBOARDS_AVAILABLE').value(true);
      const flag = sandbox.stub(DashboardsFeature, 'isOn');
      const serving = new Application();
      await serving.initialize();
      const bodies = [['{"a":', 400], [JSON.stringify('x'.repeat(10 * 1024 * 1024)), 413]] as const;
      for (const [body, status] of bodies) {
        const unknown = await post((serving as any).app, '/api/v1/dashboardz', body);
        expect(unknown[0]).to.equal(status);
        flag.resolves(true);
        expect(await post((serving as any).app, '/api/v1/dashboards', body)).to.deep.equal([status, 'no-store', unknown[2]]);
        flag.resolves(false);
        expect(await post((serving as any).app, '/api/v1/dashboards', body), 'switched off').to.deep.equal(unknown);
      }
    });

    it('writes an access-log line for an API request a mounted router answers', async () => {
      // A mounted router sees req.path relative to its mount point ("/"), and the
      // log line is written after it answers: the API check must use the full URL.
      const healthRouter = express.Router();
      healthRouter.get('/', (_req, res) => {
        res.json({ status: 'healthy' });
      });
      (healthRoutes.createHealthRouter as sinon.SinonStub).returns(healthRouter);
      const mountedApp = new Application();
      await mountedApp.initialize();
      const server = http.createServer((mountedApp as any).app as express.Express);
      await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
      const { port } = server.address() as AddressInfo;
      let status = 0;
      try {
        await new Promise<void>((resolve, reject) => {
          http
            .get({ host: '127.0.0.1', port, path: '/api/v1/health?probe=mounted-router' }, (res) => {
              status = res.statusCode ?? 0;
              res.resume();
              res.on('end', resolve);
            })
            .on('error', reject);
        });
      } finally {
        await new Promise<void>((resolve) => server.close(() => resolve()));
      }

      expect(status).to.equal(200);
      // A health poll is a debug line, with the mount kept and the query left out.
      const accessLines = (mockLogger.debug as sinon.SinonStub).getCalls()
        .filter((call) => call.args[0] === 'http.request.end')
        .map((call) => call.args[1])
      expect(accessLines).to.have.length(1);
      expect(accessLines[0]).to.include({ method: 'GET', route: '/api/v1/health/', status: 200, outcome: 'success' });
      expect(JSON.stringify(accessLines[0])).to.not.include('mounted-router');
      expect((mockLogger.info as sinon.SinonStub).getCalls().some((call) => call.args[0] === 'http.request.end')).to.equal(false);
    });
  });

  // =========================================================================
  // /mcp body limit — sent through the real middleware stack
  // =========================================================================
  describe('/mcp body limit', () => {
    let server: http.Server;
    let origin: string;

    /**
     * A tools/call body of exactly `bytes` bytes, made of 1,000-character ids:
     * the XSS check refuses any single string over 100,000 characters.
     */
    const toolCallOfSize = (bytes: number): string => {
      const shape = (apps: string[]) =>
        JSON.stringify({
          jsonrpc: '2.0',
          id: 1,
          method: 'tools/call',
          params: { name: 'pipeshub_search', arguments: { query: 'q', apps } },
        });
      const id = 'a'.repeat(1000);
      // Each id after the first adds its quotes and a comma.
      const apps = new Array<string>(
        Math.floor((bytes - shape([]).length) / (id.length + 3)),
      ).fill(id);
      const rest = bytes - shape(apps).length;
      if (rest >= 3) apps.push('a'.repeat(rest - 3));
      else apps[apps.length - 1] += 'a'.repeat(rest);
      const body = shape(apps);
      expect(body.length).to.equal(bytes);
      return body;
    };

    const post = (path: string, body: string) =>
      fetch(`${origin}${path}`, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body,
      });

    beforeEach(async () => {
      sandbox.stub(appConfigModule, 'loadAppConfig').resolves(createMockAppConfig());
      sandbox.stub(cmConfigModule, 'loadConfigurationManagerConfig').returns(createMockCmConfig());
      sandbox.stub(messageBrokerModule, 'ensureMessageTopicsExist').resolves();
      sandbox.stub(oauthProviderModule, 'registerOAuthTokenService');
      stubAllContainers(sandbox);

      const bodySize = (req: express.Request, res: express.Response) => {
        res.json({ receivedBytes: JSON.stringify(req.body).length });
      };
      const mcpRouter = express.Router();
      mcpRouter.post('/', bodySize);
      const healthRouter = express.Router();
      healthRouter.post('/', bodySize);
      (mcpRoutes.createMCPRouter as sinon.SinonStub).returns(mcpRouter);
      (healthRoutes.createHealthRouter as sinon.SinonStub).returns(healthRouter);

      const app = new Application();
      await app.initialize();
      server = http.createServer((app as any).app as express.Express);
      await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
      origin = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
    });

    afterEach(async () => {
      await new Promise<void>((resolve) => server.close(() => resolve()));
    });

    it('answers a body one byte over 5 MB with a 413 JSON-RPC error that says what to do', async () => {
      const res = await post('/mcp', toolCallOfSize(MCP_JSON_BODY_LIMIT_BYTES + 1));

      expect(res.status).to.equal(413);
      const body = await res.json();
      expect(body).to.deep.include({ jsonrpc: '2.0', id: null });
      expect(body.error.code).to.equal(-32000);
      expect(body.error.message).to.equal(MCP_BODY_TOO_LARGE_MESSAGE);
      expect(body.error.message).to.include('5 MB');
      expect(body.error.message).to.include('try again');
    });

    it('passes a normal MCP request', async () => {
      const body = JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'tools/list' });
      const res = await post('/mcp', body);

      expect(res.status).to.equal(200);
      expect((await res.json()).receivedBytes).to.equal(body.length);
    });

    it('passes a request of about 1 MB', async () => {
      const res = await post('/mcp', toolCallOfSize(1024 * 1024));

      expect(res.status).to.equal(200);
      expect((await res.json()).receivedBytes).to.equal(1024 * 1024);
    });

    it('passes a request of exactly 5 MB', async () => {
      const res = await post('/mcp', toolCallOfSize(MCP_JSON_BODY_LIMIT_BYTES));

      expect(res.status).to.equal(200);
      expect((await res.json()).receivedBytes).to.equal(MCP_JSON_BODY_LIMIT_BYTES);
    });

    it('leaves the shared 10 MB limit on other routes', async () => {
      const res = await post('/api/v1/health', toolCallOfSize(6 * 1024 * 1024));

      expect(res.status).to.equal(200);
      expect((await res.json()).receivedBytes).to.equal(6 * 1024 * 1024);
    });
  });

  // =========================================================================
  // configureRoutes() — verify all API routes are mounted
  // =========================================================================
  describe('route configuration', () => {
    let expressApp: express.Express;

    beforeEach(async () => {
      sandbox
        .stub(appConfigModule, 'loadAppConfig')
        .resolves(createMockAppConfig());
      sandbox
        .stub(cmConfigModule, 'loadConfigurationManagerConfig')
        .returns(createMockCmConfig());
      sandbox.stub(messageBrokerModule, 'ensureMessageTopicsExist').resolves();
      sandbox.stub(oauthProviderModule, 'registerOAuthTokenService');

      const app = new Application();
      stubAllContainers(sandbox);
      await app.initialize();
      expressApp = (app as any).app;
    });

    const expectedRoutes = [
      '/api/v1/health',
      '/api/v1/users',
      '/api/v1/teams',
      '/api/v1/userGroups',
      '/api/v1/org',
      '/api/v1/userAccount',
      '/api/v1/orgAuthConfig',
      '/api/v1/document',
      '/api/v1/conversations',
      '/api/v1/agents',
      '/api/v1/agents',
      '/api/v1/agent-harness/internal',
      '/api/v1/agent-harness/admin',
      '/api/v1/search',
      '/api/v1/connectors',
      '/api/v1/oauth',
      '/api/v1/knowledgeBase',
      '/api/v1/artifacts',
      '/api/v1/configurationManager',
      '/v1',
      '/api/v1/toolsets',
      '/api/v1/mail',
      '/api/v1/crawlingManager',
      '/api/v1/oauth2',
      '/api/v1/oauth-clients',
      '/mcp',
      '/.well-known',
      '/api/v1/docs',
    ];

    // The catch-all layers (static, SPA, query) match every path, so require a
    // layer that matches the guide's path and not a neighbour.
    it('should mount the agent auth guide at /auth.md and /.well-known/auth.md', () => {
      const stack = (expressApp as any)._router?.stack || [];
      const mountedOnly = (path: string, neighbour: string) =>
        stack.some(
          (layer: any) => layer.regexp?.test(path) && !layer.regexp.test(neighbour),
        );
      expect(mountedOnly('/auth.md', '/not-auth.md')).to.be.true;
      expect(mountedOnly('/.well-known/auth.md', '/.well-known/jwks.json')).to.be.true;
    });

    for (const route of expectedRoutes) {
      it(`should mount route: ${route}`, () => {
        // Walk the Express router stack looking for the mount path
        const stack = (expressApp as any)._router?.stack || [];
        const found = stack.some((layer: any) => {
          if (layer.regexp) {
            // Test if the route's regexp matches the expected path
            return layer.regexp.test(route);
          }
          return false;
        });
        expect(found, `Route ${route} should be mounted`).to.be.true;
      });
    }

    it('should mount Slack events proxy at /slack/events', () => {
      const stack = (expressApp as any)._router?.stack || [];
      const found = stack.some((layer: any) => {
        if (layer.regexp) {
          return layer.regexp.test('/slack/events');
        }
        return false;
      });
      expect(found, 'Slack events proxy should be mounted').to.be.true;
    });

    it('should serve SPA fallback as the last handler', () => {
      const stack = (expressApp as any)._router?.stack || [];
      // The last route layer should be the SPA catch-all GET *
      const lastRouteLayers = stack.filter(
        (l: any) => l.route && l.route.path === '*',
      );
      expect(lastRouteLayers.length).to.be.greaterThan(0);
    });

    describe('SPA fallback for unknown URLs', () => {
      const callFallback = (reqPath: string) => {
        const stack = (expressApp as any)._router?.stack || [];
        const layer = stack.filter((l: any) => l.route && l.route.path === '*').pop();
        const res: any = {
          statusCode: 200,
          status: sinon.stub().callsFake((code: number) => {
            res.statusCode = code;
            return res;
          }),
          sendFile: sinon.stub(),
          setHeader: sinon.stub(),
          type: sinon.stub().returnsThis(),
          send: sinon.stub(),
          json: sinon.stub(),
        };
        layer.route.stack[0].handle({ method: 'GET', path: reqPath }, res, () => {});
        return res;
      };

      for (const reqPath of [
        '/workspace/does-not-exist',
        '/workspace/does-not-exist/',
        '/workspace/developer-settings/does-not-exist',
      ]) {
        it(`serves the not-found page with 404 for ${reqPath}`, () => {
          const res = callFallback(reqPath);
          expect(res.statusCode).to.equal(404);
          expect(res.sendFile.firstCall.args[0]).to.match(/[\\/]public[\\/]404\.html$/);
        });
      }

      for (const reqPath of [
        '/api',
        '/api/v1/does-not-exist',
        '/api/v1/oauth2/token',
        '/.well-known/nope',
        '/.well-known/oauth-protected-resource',
        '/.well-known/missing.json',
        '/api/v1/missing.json',
        '/mcp',
        '/mcp/nope',
        '/MCP/nope',
        '/API/v1/does-not-exist',
      ]) {
        it(`answers a JSON 404, not the shell, for ${reqPath}`, () => {
          const res = callFallback(reqPath);
          expect(res.statusCode).to.equal(404);
          expect(res.sendFile.called).to.be.false;
          expect(res.json.firstCall.args[0]).to.deep.equal({
            error: { code: 'NOT_FOUND', message: `Cannot GET ${reqPath}` },
          });
        });
      }

      it('answers JSON for every method on an unknown path and for a path that cannot be decoded', async () => {
        const server = expressApp.listen(0, '127.0.0.1');
        try {
          await new Promise((resolve) => server.once('listening', resolve));
          const origin = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
          for (const [method, path, status] of [
            ['POST', '/api/v1/does-not-exist', 404],
            ['PUT', '/mcp/nope', 404],
            ['DELETE', '/.well-known/nope', 404],
            ['GET', '/api/v1/%', 400],
            ['POST', '/api/v1/%', 400],
          ] as const) {
            const res = await fetch(origin + path, { method });
            expect(res.status, `${method} ${path}`).to.equal(status);
            expect(res.headers.get('content-type'), `${method} ${path}`).to.match(/application\/json/);
            expect((await res.json()).error, `${method} ${path}`).to.have.property('message');
          }
        } finally {
          server.close();
        }
      });

      for (const [method, path] of [
        ['GET', '/..%c0%af..%c0%af.env'],
        ['GET', '/record/%ZZ'],
        ['POST', '/%ZZ'],
      ] as const) {
        it(`answers 400 and logs one warning without the path for ${method} ${path}, a page path that cannot be decoded`, async () => {
          const errorLogger = createMockLogger();
          sandbox.stub(ErrorMiddleware as any, 'logger').value(errorLogger);
          const printed = sandbox.stub(console, 'error');
          const server = expressApp.listen(0, '127.0.0.1');
          try {
            await new Promise((resolve) => server.once('listening', resolve));
            const res = await fetch(`http://127.0.0.1:${(server.address() as AddressInfo).port}${path}`, { method });
            const body = await res.text();

            expect(res.status).to.equal(400);
            expect(res.headers.get('content-type')).to.match(/application\/json/);
            expect(JSON.parse(body).error).to.include({
              code: 'HTTP_BAD_REQUEST',
              message: INVALID_PATH_SEGMENT_MESSAGE,
            });
            expect(body).to.not.include(path);

            const warnings = (errorLogger.warn as sinon.SinonStub).getCalls();
            expect(warnings).to.have.length(1);
            expect(warnings[0]!.args[0]).to.equal('http.request.error');
            expect(warnings[0]!.args[1]).to.include({ status: 400, error_class: 'bad_request' });
            expect(inspect(warnings[0]!.args, { depth: 5 })).to.not.include(path);
            expect((errorLogger.error as sinon.SinonStub).called).to.equal(false);
            // Express's final handler prints the error itself.
            expect(inspect(printed.args)).to.not.include('Failed to decode param');
          } finally {
            server.close();
          }
        });
      }

      it("sends a browser that opens a page's data address to the page", async () => {
        const server = expressApp.listen(0, '127.0.0.1');
        try {
          await new Promise((resolve) => server.once('listening', resolve));
          const res = await fetch(`http://127.0.0.1:${(server.address() as AddressInfo).port}/login/index.txt`, {
            headers: { Accept: 'text/html,application/xhtml+xml' },
            redirect: 'manual',
          });
          expect(res.status).to.equal(302);
          expect(res.headers.get('location')).to.equal('./');
        } finally {
          server.close();
        }
      });

      for (const reqPath of ['/sign-in', '/mcp-servers', '/MCP-servers', '/api-toolsets', '/apiary']) {
        it(`still serves the root shell for ${reqPath}`, () => {
          const res = callFallback(reqPath);
          expect(res.statusCode).to.equal(200);
          expect(res.sendFile.firstCall.args[0]).to.match(/[\\/]public[\\/]index\.html$/);
        });
      }
    });
  });

  // =========================================================================
  // start()
  // =========================================================================
  describe('start()', () => {
    it('should prepare the setup token before it listens', async () => {
      const app = new Application();
      (app as any).logger = mockLogger;
      const announce = sandbox.stub(app as any, 'announceSetupToken').resolves();
      const server = (app as any).server as http.Server;
      const listen = sandbox.stub(server, 'listen').callsFake((...args: any[]) => {
        args[args.length - 1]();
        return server;
      });

      await app.start();

      expect(announce.calledOnce).to.be.true;
      expect(announce.calledBefore(listen)).to.be.true;
    });

    it('should start the server on the configured port', async () => {
      const app = new Application();
      // Stub the logger on the instance
      (app as any).logger = mockLogger;

      const server = (app as any).server as http.Server;
      const listenStub = sandbox.stub(server, 'listen').callsFake(
        (...args: any[]) => {
          args[args.length - 1]();
          return server;
        });

      await app.start();

      expect(listenStub.calledOnce).to.be.true;
      expect(listenStub.firstCall.args[0]).to.equal(3000);
    });

    it('should start on custom port from environment', async () => {
      const original = process.env.PORT;
      process.env.PORT = '5555';
      try {
        const app = new Application();
        (app as any).logger = mockLogger;

        const server = (app as any).server as http.Server;
        const listenStub = sandbox.stub(server, 'listen').callsFake(
          (...args: any[]) => {
            args[args.length - 1]();
            return server;
          });

        await app.start();
        expect(listenStub.firstCall.args[0]).to.equal(5555);
      } finally {
        restoreEnv('PORT', original);
      }
    });

    it('should listen on PIPESHUB_BIND_HOST when it is set, and on every interface when it is not', async () => {
      const original = process.env.PIPESHUB_BIND_HOST;
      const originalPort = process.env.PORT;
      process.env.PIPESHUB_BIND_HOST = '127.0.0.1';
      process.env.PORT = '3000';
      try {
        const app = new Application();
        (app as any).logger = mockLogger;

        const server = (app as any).server as http.Server;
        const listenStub = sandbox.stub(server, 'listen').callsFake((...args: any[]) => {
          args[args.length - 1]();
          return server;
        });

        await app.start();
        expect(listenStub.firstCall.args.slice(0, 2)).to.deep.equal([3000, '127.0.0.1']);
      } finally {
        restoreEnv('PIPESHUB_BIND_HOST', original);
        restoreEnv('PORT', originalPort);
      }
    });

    it('should reject when the server cannot bind (address not available, port in use)', async () => {
      const app = new Application();
      (app as any).logger = mockLogger;

      const server = (app as any).server as http.Server;
      sandbox.stub(server, 'listen').callsFake(() => {
        setImmediate(() => server.emit('error', Object.assign(new Error('listen EADDRNOTAVAIL'), { code: 'EADDRNOTAVAIL' })));
        return server;
      });

      try {
        await app.start();
        expect.fail('Should have rejected');
      } catch (err: any) {
        expect(err.code).to.equal('EADDRNOTAVAIL');
      }
      expect(server.listenerCount('error')).to.equal(0);
    });

    it('should throw if server.listen fails', async () => {
      const app = new Application();
      (app as any).logger = mockLogger;

      const server = (app as any).server as http.Server;
      sandbox.stub(server, 'listen').callsFake(() => {
        throw new Error('EADDRINUSE');
      });

      try {
        await app.start();
        expect.fail('Should have thrown');
      } catch (err: any) {
        expect(err.message).to.equal('EADDRINUSE');
      }
    });
  });

  // =========================================================================
  // stop()
  // =========================================================================
  describe('stop()', () => {
    let app: Application;

    beforeEach(() => {
      app = new Application();
      (app as any).logger = mockLogger;

      // Stub all container dispose methods
      sandbox.stub(NotificationContainer, 'dispose').resolves();
      sandbox.stub(StorageContainer, 'dispose').resolves();
      sandbox.stub(UserManagerContainer, 'dispose').resolves();
      sandbox.stub(AuthServiceContainer, 'dispose').resolves();
      sandbox.stub(EnterpriseSearchAgentContainer, 'dispose').resolves();
      sandbox.stub(TokenManagerContainer, 'dispose').resolves();
      sandbox.stub(KnowledgeBaseContainer, 'dispose').resolves();
      sandbox.stub(ConfigurationManagerContainer, 'dispose').resolves();
      sandbox.stub(MailServiceContainer, 'dispose').resolves();
      sandbox.stub(CrawlingManagerContainer, 'dispose').resolves();
      sandbox.stub(ApiDocsContainer, 'dispose').resolves();
      sandbox.stub(OAuthProviderContainer, 'dispose').resolves();
    });

    afterEach(() => {
      resetActiveRunsForTests();
      delete process.env.SHUTDOWN_DRAIN_MS;
    });

    it('refuses new runs, gives running answers the drain, then stops the rest before the edition and Mongo stop', async () => {
      (app as any).notificationContainer = new Container();
      process.env.SHUTDOWN_DRAIN_MS = '30';
      const order: string[] = [];
      const finishes = trackRun(async () => { order.push('stopped early'); });
      trackRun(async () => {
        expect(isShuttingDown(), 'new runs are refused by then').to.equal(true);
        order.push('run stopped');
      });
      sandbox.stub(editionBoot, 'stop').callsFake(async () => { order.push('edition stopped'); });
      (TokenManagerContainer.dispose as sinon.SinonStub).callsFake(async () => { order.push('mongo closed'); });
      // This one ends within the drain, so it is never stopped.
      setTimeout(finishes, 5);

      await app.stop();

      expect(order).to.deep.equal(['run stopped', 'edition stopped', 'mongo closed']);
      expect(mockLogger.warn.calledWithMatch('Stopped answers still running after the drain', { stopped: 1, drainMs: 30 })).to.be.true;
    });

    it('j16: keeps the answers\' event streams open until each run has finished or been stopped', async () => {
      (app as any).notificationContainer = new Container();
      process.env.SHUTDOWN_DRAIN_MS = '30';
      const order: string[] = [];
      (app as any).drains.splice(0, Infinity, {
        drain: async (_deadlineMs: number, streamsUntil?: Promise<unknown>) => {
          order.push('listener closed');
          await streamsUntil;
          order.push('streams cut');
        },
      });
      const finishes = trackRun(async () => { order.push('stopped early'); });
      trackRun(async () => { order.push('run stopped'); });
      sandbox.stub(editionBoot, 'stop').callsFake(async () => { order.push('edition stopped'); });
      // This one ends within the drain: its last frame is written on a stream still open.
      setTimeout(() => {
        order.push('run finished');
        finishes();
      }, 5);

      await app.stop();

      // Cutting the streams first would lose both runs' last frames (RUN_FINISHED, and the stopped run's RUN_ERROR).
      expect(order).to.deep.equal(['listener closed', 'run finished', 'run stopped', 'streams cut', 'edition stopped']);
    });

    it('waits at most 10 s for a schedule-repair pass, however long the drain (Helm drains 240 s of a 300 s grace)', async () => {
      (app as any).notificationContainer = new Container();
      process.env.SHUTDOWN_DRAIN_MS = '240000';
      (app as any).scheduleRepairPass = new Promise<void>(() => undefined);
      const clock = sandbox.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
      let done = false;
      const stopping = app.stop().then(() => { done = true; });
      await clock.tickAsync(9_999);
      expect(done, 'still waiting for the pass').to.equal(false);
      await clock.tickAsync(1);
      await stopping;
      expect(done).to.equal(true);
      expect(isShuttingDown()).to.equal(true);
    });

    it('a pass over the holds that is still running keeps its own next one out, not the other part, and one that failed does not', async () => {
      let end: (error?: Error) => void = () => undefined;
      const minute = sandbox.stub((app as any).holdRepair, 'changes').resolves(0);
      const start = sandbox.stub((app as any).holdRepair, 'accounts').callsFake(() => new Promise<void>((resolve, reject) => {
        end = (error) => (error ? reject(error) : resolve());
      }));
      (app as any).repairHolds();
      await (app as any).holdRepairPasses.changes;
      (app as any).repairHolds();
      expect([start.callCount, minute.callCount], 'the walk is still running, the changes were looked at again').to.deep.equal([1, 2]);
      const pass = (app as any).holdRepairPasses.accounts as Promise<void>;
      end(new Error('no database'));
      await pass;
      (app as any).repairHolds();
      expect(start.callCount).to.equal(2);
      const last = (app as any).holdRepairPasses.accounts as Promise<void>;
      end(new Error('no database'));
      await last;
    });

    it('waits at most as long for the session-end rewrite still doing I/O, then goes on', async () => {
      (app as any).notificationContainer = new Container();
      process.env.SHUTDOWN_DRAIN_MS = '240000';
      (app as any).sessionEndReplay = new Promise<void>(() => undefined);
      const clock = sandbox.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
      let done = false;
      const stopping = app.stop().then(() => { done = true; });
      await clock.tickAsync(9_999);
      expect(done, 'still waiting for the rewrite').to.equal(false);
      await clock.tickAsync(1);
      await stopping;
      expect(done).to.equal(true);
    });

    it('does not fail the shutdown when the session-end rewrite rejects', async () => {
      (app as any).notificationContainer = new Container();
      (app as any).sessionEndReplay = Promise.reject(new Error('late failure'));
      await app.stop();
      expect(isShuttingDown()).to.equal(true);
    });

    it('does not wait for the drain when no answer is running', async () => {
      (app as any).notificationContainer = new Container();
      process.env.SHUTDOWN_DRAIN_MS = '60000';
      const started = Date.now();

      await app.stop();

      expect(Date.now() - started).to.be.below(1000);
      expect(isShuttingDown()).to.equal(true);
    });

    it('should dispose all containers', async () => {
      // Set up a mock notification container with NotificationService
      const mockNotifService = { shutdown: sandbox.stub() };
      const notifContainer = new Container();
      notifContainer
        .bind<any>(NotificationService)
        .toConstantValue(mockNotifService);
      (app as any).notificationContainer = notifContainer;

      await app.stop();

      expect((NotificationContainer.dispose as sinon.SinonStub).calledOnce).to
        .be.true;
      expect((StorageContainer.dispose as sinon.SinonStub).calledOnce).to.be
        .true;
      expect((UserManagerContainer.dispose as sinon.SinonStub).calledOnce).to.be
        .true;
      expect((AuthServiceContainer.dispose as sinon.SinonStub).calledOnce).to.be
        .true;
      expect(
        (EnterpriseSearchAgentContainer.dispose as sinon.SinonStub).calledOnce,
      ).to.be.true;
      expect((TokenManagerContainer.dispose as sinon.SinonStub).calledOnce).to
        .be.true;
      expect((KnowledgeBaseContainer.dispose as sinon.SinonStub).calledOnce).to
        .be.true;
      expect(
        (ConfigurationManagerContainer.dispose as sinon.SinonStub).calledOnce,
      ).to.be.true;
      expect((MailServiceContainer.dispose as sinon.SinonStub).calledOnce).to.be
        .true;
      expect((CrawlingManagerContainer.dispose as sinon.SinonStub).calledOnce)
        .to.be.true;
      expect((ApiDocsContainer.dispose as sinon.SinonStub).calledOnce).to.be
        .true;
      expect((OAuthProviderContainer.dispose as sinon.SinonStub).calledOnce).to
        .be.true;
    });

    it('OPS2-3: stops once when called again and again, concurrently or after', async () => {
      await Promise.all([app.stop(), app.stop(), app.stop()]);
      await app.stop();
      expect((NotificationContainer.dispose as sinon.SinonStub).callCount).to.equal(1);
      expect((OAuthProviderContainer.dispose as sinon.SinonStub).callCount).to.equal(1);
      expect(
        mockLogger.info
          .getCalls()
          .filter((c: sinon.SinonSpyCall) => c.args[0] === 'Shutting down application...'),
      ).to.have.length(1);
    });

    it('OPS1-1-9: gives up leadership, then answers what it accepted, and only then closes the stores', async () => {
      const order: string[] = [];
      sandbox
        .stub(EnterpriseSearchAgentContainer, 'quiesce')
        .callsFake(async () => void order.push('leadership released'));
      (app as any).drains.splice(0, Infinity, {
        drain: async () => void order.push('requests answered'),
      });
      for (const container of [
        NotificationContainer,
        EnterpriseSearchAgentContainer,
        TokenManagerContainer,
      ]) {
        (container.dispose as sinon.SinonStub).callsFake(
          async () => void order.push('stores closed'),
        );
      }
      (app as any).notificationContainer = new Container();

      await app.stop();

      expect(order).to.deep.equal([
        'leadership released',
        'requests answered',
        'stores closed',
        'stores closed',
        'stores closed',
      ]);
    });

    it('OPS1-1-9: both listeners are drained', () => {
      expect((app as any).drains).to.have.length(1);
      (app as any).keepAlive(http.createServer());
      expect((app as any).drains).to.have.length(2);
    });

    it('still disposes every container when the edition fails to stop', async () => {
      (app as any).notificationContainer = new Container();
      sandbox.stub(editionBoot, 'stop').rejects(new Error('worker did not stop'));

      await app.stop();

      expect((TokenManagerContainer.dispose as sinon.SinonStub).calledOnce).to.be.true;
      expect((OAuthProviderContainer.dispose as sinon.SinonStub).calledOnce).to.be.true;
    });

    it('should call NotificationService.shutdown()', async () => {
      const mockNotifService = { shutdown: sandbox.stub() };
      const notifContainer = new Container();
      notifContainer
        .bind<any>(NotificationService)
        .toConstantValue(mockNotifService);
      (app as any).notificationContainer = notifContainer;

      await app.stop();

      expect(mockNotifService.shutdown.calledOnce).to.be.true;
    });

    it('should handle NotificationService not available during shutdown', async () => {
      // Set up a container where NotificationService is not bound
      const emptyContainer = new Container();
      (app as any).notificationContainer = emptyContainer;

      // Should NOT throw — stop() has a try/catch for notification shutdown
      await app.stop();
    });

    it('should throw if a container dispose fails', async () => {
      const mockNotifService = { shutdown: sandbox.stub() };
      const notifContainer = new Container();
      notifContainer
        .bind<any>(NotificationService)
        .toConstantValue(mockNotifService);
      (app as any).notificationContainer = notifContainer;

      (StorageContainer.dispose as sinon.SinonStub).rejects(
        new Error('Redis disconnect error'),
      );

      try {
        await app.stop();
        expect.fail('Should have thrown');
      } catch (err: any) {
        expect(err.message).to.equal('Redis disconnect error');
      }
    });
  });

  describe('bootstrapMailBrokerConsumer()', () => {
    it('subscribes from the start so mail queued before a new group exists is delivered', async () => {
      const app = new Application();
      (app as any).logger = mockLogger;
      const consumer = {
        start: sandbox.stub().resolves(),
        subscribe: sandbox.stub().resolves(),
        consume: sandbox.stub().resolves(),
      };
      const mailContainer = new Container();
      mailContainer.bind<any>(MailConsumer).toConstantValue(consumer);
      (app as any).mailServiceContainer = mailContainer;

      (app as any).bootstrapMailBrokerConsumer();
      await new Promise((resolve) => setImmediate(resolve));

      expect(consumer.subscribe.calledOnceWithExactly([BrokerTopic.MAIL_EVENTS], true)).to.be.true;
      expect(consumer.consume.calledOnce).to.be.true;
    });
  });

  // =========================================================================
  // runMigration()
  // =========================================================================
  describe('runMigration()', () => {
    /**
     * Flush one setImmediate tick. Because all stubs in these tests resolve
     * synchronously (as already-resolved Promises), every `await` inside the
     * runMigration setImmediate callback drains as microtasks before the next
     * setImmediate fires. A single flush therefore guarantees the entire
     * deferred body has completed before we assert.
     */
    const flushSetImmediate = () =>
      new Promise<void>((resolve) => setImmediate(resolve));

    const setupContainers = (
      app: Application,
      migrationService: { runMigration: sinon.SinonStub },
    ) => {
      const cmContainer = new Container();
      cmContainer.bind<any>(MigrationService).toConstantValue(migrationService);
      (app as any).configurationManagerContainer = cmContainer;

      const crawlingContainer = new Container();
      const {
        CrawlingSchedulerService,
      } = require('../src/modules/crawling_manager/services/crawling_service');
      crawlingContainer.bind<any>(CrawlingSchedulerService).toConstantValue({});
      (app as any).crawlingManagerContainer = crawlingContainer;

      sandbox
        .stub(appConfigModule, 'loadAppConfig')
        .resolves(createMockAppConfig());
    };

    it('should call MigrationService.runMigration()', async () => {
      const app = new Application();
      (app as any).logger = mockLogger;

      const mockMigrationService = { runMigration: sandbox.stub().resolves() };
      setupContainers(app, mockMigrationService);

      await app.runMigration();
      await flushSetImmediate();

      expect(mockMigrationService.runMigration.calledOnce).to.be.true;
    });

    it('should log (not throw) if migration fails', async () => {
      const app = new Application();
      (app as any).logger = mockLogger;

      const mockMigrationService = {
        runMigration: sandbox
          .stub()
          .rejects(new Error('Migration schema error')),
      };
      setupContainers(app, mockMigrationService);

      // Must NOT throw — startup must succeed even if a migration fails.
      await app.runMigration();
      await flushSetImmediate();

      expect(mockLogger.error.called).to.be.true;
    });
  });

  describe('the store record', () => {
    let dir: string;
    // /services/secretKeys as the settings store answers it (null: not there), and the document store's organisations
    let entry: string | null;
    let orgs: sinon.SinonStub;
    let settings: any;
    let setAside: string[];
    let flagged: sinon.SinonStub | undefined;
    // the copy flag in Redis, read before anything else there
    const flagRead = () =>
      (flagged ??= sandbox
        .stub(kvMigrationModule.KVStoreMigrationService.prototype, 'isMigrationCompleted')
        .resolves(false));
    const env = envGuard();
    const file = () => path.join(dir, 'stores.record');
    const recorded = () => fs.readFileSync(file(), 'utf8');

    beforeEach(() => {
      env.snapshot();
      dir = fs.mkdtempSync(path.join(os.tmpdir(), 'stores-app-'));
      Object.assign(process.env, {
        PIPESHUB_DATA_DIR: dir,
        KV_STORE_TYPE: 'redis',
        ETCD_URL: 'http://etcd:2379',
      });
      delete process.env.PIPESHUB_STORES_CHANGE;
      sandbox.stub(getOrgRepository(), 'countLive').resolves(1);
      sandbox.stub(KeyValueStoreService.prototype, 'connect').resolves();
      entry = 'stored';
      orgs = sandbox.stub(organisationsModule, 'countLiveOrganisations').resolves(1);
      setAside = [];
      settings = {
        // no edition stamp; `entry` stands for every other key
        get: async (key: string) => (key === '/system/dataEdition' ? null : entry),
        listKeysInDirectory: async () => setAside,
        connect: async () => {},
      };
      sandbox.stub(KeyValueStoreService, 'getInstance').returns(settings);
      flagged = undefined;
      const cmConfig = createMockCmConfig();
      cmConfig.storeType = StoreType.Redis;
      sandbox
        .stub(cmConfigModule, 'loadConfigurationManagerConfig')
        .returns(cmConfig);
    });
    afterEach(() => {
      env.restore();
      fs.rmSync(dir, { recursive: true, force: true });
    });

    const etcd = (available: boolean, completed: boolean, exact = false) => {
      const proto = kvMigrationModule.KVStoreMigrationService.prototype;
      sandbox.stub(proto, 'isEtcdAvailable').resolves(available);
      flagRead().resolves(completed);
      // etcd and Redis as the comparison reads them: the same one setting (`exact`), or Redis holding none
      sandbox.stub(proto as any, 'redisProvider').returns({
        keyNamespace: '',
        createClient: () => ({
          get: async (k: string) => (exact && !k.endsWith('etcd_to_redis') ? '1' : null),
          ttl: async () => -1,
          quit: async () => 'OK',
        }),
        async *scanKeys() {
          if (exact) yield 'pipeshub:kv:/a';
        },
      });
      sandbox.stub(proto as any, 'connect').callsFake(async function (this: any) {
        this.redisClient = { get: async () => (exact ? '1' : null), quit: async () => 'OK' };
        this.etcdClient = fakeEtcd({ '/a': '1' });
      });
    };
    const started = async () => {
      const app = new Application();
      await app.preInitMigration();
      await app.recordStores();
    };
    const refused = () =>
      started().then(
        () => '',
        (error: Error) => error.message,
      );

    describe('an existing install on a Redis without its settings', () => {
      const copied = () =>
        sandbox
          .stub(kvMigrationModule.KVStoreMigrationService.prototype, 'migrate')
          .callsFake(async () => {
            entry = 'copied';
            return { success: true, migratedKeys: ['/services/secretKeys'], failedKeys: [], skippedKeys: [] };
          });
      const completed = () =>
        sandbox.stub(kvMigrationModule.KVStoreMigrationService.prototype, 'markCompleted').resolves();
      const noEtcd = () => {
        entry = null;
        delete process.env.ETCD_URL;
        flagRead();
        noMark();
      };
      const noMark = () =>
        sandbox.stub(kvMigrationModule.KVStoreMigrationService.prototype, 'isCopyUnfinished').resolves(false);

      it('starts a new install, which has no organisation', async () => {
        noEtcd();
        orgs.resolves(0);
        expect(await refused()).to.equal('');
      });

      it('asks the document store nothing where the settings are there', async () => {
        delete process.env.ETCD_URL;
        flagRead();
        noMark();
        expect(await refused()).to.equal('');
        expect(orgs.called).to.be.false;
      });

      it('refuses an emptied Redis, or a database restored without it', async () => {
        noEtcd();
        const message = await refused();
        expect(message)
          .to.contain('has an organisation')
          .and.contain('REDIS_DB, REDIS_KV_PREFIX or REDIS_KEY_NAMESPACE')
          .and.contain('PIPESHUB_STORES_CHANGE=empty-');
        expect(fs.existsSync(file())).to.be.false;
      });

      it('says that the document store could not be asked, not that the install lost its settings', async () => {
        noEtcd();
        orgs.rejects(new Error('mongodb://admin:hunter2@mongodb:27017 refused'));
        const message = await refused();
        expect(message)
          .to.contain('document store could not be asked')
          .and.not.contain('has an organisation')
          .and.not.contain('hunter2');
      });

      it('refuses a 1.3 upgrade whose etcd is not reached, leaving the copy to a later start', async () => {
        entry = null;
        etcd(false, false);
        const flag = completed();
        const migrate = sandbox.spy(kvMigrationModule.KVStoreMigrationService.prototype, 'migrate');
        expect(await refused()).to.contain('still in etcd');
        expect(migrate.called).to.be.false;
        expect(flag.called).to.be.false;
      });

      it('does not let an empty etcd end the chance to copy from the right one', async () => {
        entry = null;
        etcd(true, false);
        const migrate = copy();
        expect(await refused()).to.contain('has an organisation');
        expect(migrate.firstCall.args[0]).to.deep.equal({
          markEmpty: false,
          requires: '/services/secretKeys',
        });
      });

      it('starts a 1.3 upgrade once etcd has been copied', async () => {
        entry = null;
        etcd(true, false);
        copied();
        expect(await refused()).to.equal('');
      });

      it('starts empty on the printed code, and marks the copy done', async () => {
        noEtcd();
        const flag = completed();
        process.env.PIPESHUB_STORES_CHANGE = /PIPESHUB_STORES_CHANGE=(empty-[0-9a-f]{10})/.exec(await refused())![1]!;
        expect(await refused()).to.equal('');
        expect(flag.calledOnce).to.be.true;
      });

      // `recover regenerate` leaves an empty entry: a record beside a missing one means the settings are gone
      it('takes a quarantined value for no sign that a missing entry may be made', async () => {
        noEtcd();
        setAside = ['/recovery/quarantine/2026-12-26T10-00-00.000000Z/services/secretKeys'];
        expect(await refused()).to.contain('has an organisation');
      });

      it('writes nothing from an etcd that lacks the entry, and does not count it as copied', async () => {
        entry = null;
        etcd(true, false);
        const written = sandbox.spy();
        const flag = completed();
        (kvMigrationModule.KVStoreMigrationService.prototype as any).connect.callsFake(async function (this: any) {
          this.redisClient = { get: async () => null, set: written, publish: written, quit: async () => 'OK' };
          this.etcdClient = fakeEtcd({ '/a': '1' });
        });
        expect(await refused()).to.contain('has an organisation').and.contain('Nothing was written');
        expect(written.called).to.be.false;
        expect(flag.called).to.be.false;
      });

      it('copies nothing on the printed code, even from an etcd that answers', async () => {
        entry = null;
        etcd(true, false);
        const flag = completed();
        const migrate = copy();
        process.env.PIPESHUB_STORES_CHANGE = emptyStartCode(process.env);
        expect(await refused()).to.equal('');
        expect(migrate.called).to.be.false;
        expect(flag.calledOnce).to.be.true;
      });

      it('accepts a printed code once: the start makes the settings, and an emptied Redis is refused again', async () => {
        noEtcd();
        completed();
        const held = new Map<string, string>();
        Object.assign(settings, {
          get: async (key: string) => held.get(key) ?? null,
          compareAndSet: async (key: string, expected: string | null, value: string) => {
            if ((held.get(key) ?? null) !== expected) return false;
            held.set(key, value);
            return true;
          },
        });
        const accepted = /PIPESHUB_STORES_CHANGE=(empty-[0-9a-f]{10})/.exec(await refused())![1]!;
        process.env.PIPESHUB_STORES_CHANGE = accepted;
        expect(await refused()).to.equal('');
        (ConfigService as any).instance = undefined;
        await ConfigService.getInstance().getJwtSecret();
        (ConfigService as any).instance = undefined;
        expect([...held.keys()]).to.deep.equal(['/services/secretKeys']);

        await new Application().recordStores();

        held.clear();
        sandbox.stub(OTHER_START_WAIT, 'attempts').value(0);
        expect(await refused())
          .to.contain('has an organisation')
          .and.not.contain(accepted);
      });

      it('takes another code for nothing', async () => {
        noEtcd();
        process.env.PIPESHUB_STORES_CHANGE = 'empty-0000000000';
        expect(await refused()).to.contain('has an organisation');
      });

      it('starts on an empty Redis that the move code accepts', async () => {
        fs.writeFileSync(file(), 'format=1\nkey-value=etcd\n');
        entry = null;
        etcd(false, false);
        completed();
        process.env.PIPESHUB_STORES_CHANGE = code();
        expect(await refused()).to.equal('');
      });

      it('refuses a namespace without settings, where an earlier copy may lie outside it', async () => {
        process.env.REDIS_KEY_NAMESPACE = 'ns';
        fs.writeFileSync(file(), 'format=1\nkey-value=redis\n');
        entry = null;
        etcd(true, false);
        expect(await refused()).to.contain('has an organisation').and.contain('ns:pipeshub:kv:');
      });
    });

    it('is written by the start-up migration step', async () => {
      const app = new Application();
      (app as any).logger = mockLogger;
      const record = sandbox.stub(app, 'recordStores').resolves();
      await app.runMigration();
      expect(record.calledOnce).to.be.true;
    });

    it('is written by the app once an organisation exists', async () => {
      await new Application().recordStores();
      expect(recorded()).to.contain('key-value=redis');
    });

    it('stops the start when etcd cannot be reached, and records nothing', async () => {
      fs.writeFileSync(file(), 'format=1\nkey-value=etcd\n');
      etcd(false, false);
      expect(await refused()).to.contain('etcd could not be reached');
      expect(recorded()).to.equal('format=1\nkey-value=etcd\n');
    });

    it('stops the start when etcd answered but held nothing to copy', async () => {
      fs.writeFileSync(file(), 'format=1\nkey-value=etcd\n');
      etcd(true, false);
      sandbox
        .stub(kvMigrationModule.KVStoreMigrationService.prototype, 'migrate')
        .resolves({ success: true, migratedKeys: [], failedKeys: [], skippedKeys: [] });
      expect(await refused()).to.contain('etcd');
      expect(recorded()).to.contain('key-value=etcd');
    });

    // A mode that only REDIS_PROVIDER_MODULE registers (backend/env.template): the flag read comes before initialize()
    it('loads and prepares the Redis provider before it reads the copy flag', async () => {
      const fixture = require.resolve('./fixtures/fakeRedisProviderModule');
      RedisConnectionProviderFactory.resetForTests(['fake-fixture']);
      resetRedisProviderRegistry();
      delete require.cache[fixture];
      const before = [process.env.REDIS_MODE, process.env.REDIS_PROVIDER_MODULE];
      Object.assign(process.env, {
        REDIS_MODE: 'fake-fixture',
        REDIS_PROVIDER_MODULE: fixture,
      });
      sandbox
        .stub(kvMigrationModule.KVStoreMigrationService.prototype, 'isEtcdAvailable')
        .resolves(false);
      try {
        await new Application().preInitMigration();
      } finally {
        restoreEnv('REDIS_MODE', before[0]);
        restoreEnv('REDIS_PROVIDER_MODULE', before[1]);
        resetRedisProviderRegistry();
        // as the next file to load it expects: not registered, not cached
        RedisConnectionProviderFactory.resetForTests(['fake-fixture']);
        delete require.cache[fixture];
      }
    });

    // an etcd that hangs is not one the operator has stopped: settings only it holds would be left behind for good
    describe('an etcd that takes connections and never answers', () => {
      const hangs = () => {
        etcd(true, false);
        const proto = kvMigrationModule.KVStoreMigrationService.prototype;
        (proto.isEtcdAvailable as sinon.SinonStub).rejects(new kvMigrationModule.EtcdLost('no answer'));
      };

      it('stops a start on a Redis that has settings, and records nothing', async () => {
        hangs();
        const message = await refused();
        expect(message).to.contain('cannot be asked').and.contain('no answer').and.contain('ETCD_URL').and.contain('kv-etcd').and.contain('localhost:2379');
        expect(fs.existsSync(file())).to.equal(false);
      });

      it('stops it where an earlier copy went outside the namespace', async () => {
        process.env.REDIS_KEY_NAMESPACE = 'one';
        etcd(true, false, true);
        const proto = kvMigrationModule.KVStoreMigrationService.prototype;
        (proto.isEtcdAvailable as sinon.SinonStub).rejects(new kvMigrationModule.EtcdLost('no answer'));
        sandbox.stub(proto, 'copiedOutsideNamespace').resolves(true);
        sandbox.stub(proto, 'isCopyUnfinished').resolves(false);
        expect(await refused()).to.contain('cannot be asked');
        expect(fs.existsSync(file())).to.equal(false);
      });

      it('says the same where the copy finds it silent after the first answer, and names the address', async () => {
        etcd(true, false);
        const proto = kvMigrationModule.KVStoreMigrationService.prototype as any;
        sandbox.stub(proto, 'migrate').resolves({ success: false, migratedKeys: [], failedKeys: [], skippedKeys: [], silent: new kvMigrationModule.EtcdLost('no answer') });
        const message = await refused();
        expect(message).to.contain('cannot be asked').and.contain('localhost:2379').and.contain('Restart etcd').and.not.contain('migration failed');
        expect(fs.existsSync(file())).to.equal(false);
      });

      const wentSilent = (more: object = {}) => {
        etcd(true, false);
        const proto = kvMigrationModule.KVStoreMigrationService.prototype as any;
        sandbox.stub(proto, 'migrate').resolves({ success: false, migratedKeys: [], failedKeys: ['/b'], skippedKeys: [], silent: new kvMigrationModule.EtcdLost('no answer'), ...more });
        return proto;
      };

      it('starts where another start finished the copy while this one waited for etcd', async () => {
        wentSilent({ success: true });
        flagRead().onFirstCall().resolves(false).resolves(true);
        expect(await refused()).to.equal('');
      });

      // a Redis that failed over may have lost the mark and kept the settings: only the flag says that the copy is done
      it('does not start on a part of the copy whose mark is gone by the next look', async () => {
        const proto = wentSilent();
        sandbox.stub(proto, 'isCopyUnfinished').onFirstCall().resolves(true).resolves(false);
        expect(await refused()).to.contain('will not start');
        expect(fs.existsSync(file())).to.equal(false);
      });

      it('names ETCD_PORT where it only begins with a number, and asks nothing', async () => {
        flagRead();
        process.env.ETCD_PORT = '2379abc';
        const message = await refused();
        expect(message).to.contain('ETCD_PORT is not a port number');
        expect(fs.existsSync(file())).to.equal(false);
      });

      it('names the keys that differ where the copy found them before etcd went silent', async () => {
        etcd(true, false);
        const proto = kvMigrationModule.KVStoreMigrationService.prototype as any;
        sandbox.stub(proto, 'migrate').resolves({ success: false, migratedKeys: [], failedKeys: ['/b'], skippedKeys: [], conflicts: ['/a'], error: 'Redis already holds other values', silent: new kvMigrationModule.EtcdLost('no answer') });
        expect(await refused()).to.equal('Redis already holds other values');
        expect(fs.existsSync(file())).to.equal(false);
      });

      it('gives the code, not the restart advice, where the record names etcd and the copy finds it silent', async () => {
        fs.writeFileSync(file(), 'format=1\nkey-value=etcd\n');
        etcd(true, false);
        const proto = kvMigrationModule.KVStoreMigrationService.prototype as any;
        sandbox.stub(proto, 'migrate').resolves({ success: false, migratedKeys: [], failedKeys: [], skippedKeys: [], silent: new kvMigrationModule.EtcdLost('no answer') });
        expect(await refused()).to.contain('PIPESHUB_STORES_CHANGE=').and.not.contain('cannot be asked');
        expect(recorded()).to.contain('key-value=etcd');
      });

      it('gives the code that leaves etcd where the record names etcd', async () => {
        fs.writeFileSync(file(), 'format=1\nkey-value=etcd\n');
        hangs();
        expect(await refused()).to.contain('PIPESHUB_STORES_CHANGE=').and.contain('etcd could not be asked: no answer');
        expect(recorded()).to.contain('key-value=etcd');
      });

      it('says that a copy is unfinished where one is', async () => {
        hangs();
        sandbox.stub(kvMigrationModule.KVStoreMigrationService.prototype, 'isCopyUnfinished').resolves(true);
        expect(await refused()).to.contain('started and not finished').and.contain('etcd could not be asked: no answer');
      });

      it('says why etcd could not be asked over the mark of a copy, without the password', async () => {
        flagRead();
        sandbox.stub(kvMigrationModule.KVStoreMigrationService.prototype, 'isCopyUnfinished').resolves(true);
        Object.assign(process.env, { ETCD_HOST: 'http://user:s3cret@localhost', ETCD_PORT: '2379abc' });
        const message = await refused();
        expect(message).to.contain('started and not finished').and.contain('ETCD_PORT is not a port number');
        expect(message).to.not.contain('s3cret');
      });

      // something listens there, so the client's own error is the reason, and it repeats every option the client was given
      it('names the client error as the reason, without the password', async () => {
        flagRead();
        sandbox.stub(kvMigrationModule.KVStoreMigrationService.prototype, 'isCopyUnfinished').resolves(true);
        const listening = net.createServer().listen(0, '127.0.0.1');
        await once(listening, 'listening');
        const { port } = listening.address() as AddressInfo;
        const client = sandbox.stub(etcd3, 'Etcd3').callsFake(
          (options: unknown) =>
            ({
              maintenance: { status: () => Promise.reject(new Error(`no channel for ${JSON.stringify(options)}`)) },
              close: () => undefined,
            }) as any,
        );
        Object.assign(process.env, { ETCD_HOST: 'http://user:s3cret@127.0.0.1', ETCD_PORT: String(port) });
        try {
          const message = await refused();
          expect(client.called).to.equal(true);
          expect(message).to.contain('started and not finished').and.contain('no channel for').and.contain(`localhost:${String(port)}`);
          expect(message).to.not.contain('s3cret');
        } finally {
          listening.close();
        }
      });

      it('says so too where the copy finds etcd silent while writing', async () => {
        etcd(true, false);
        const proto = kvMigrationModule.KVStoreMigrationService.prototype as any;
        sandbox.stub(proto, 'migrate').resolves({ success: false, migratedKeys: [], failedKeys: ['/a'], skippedKeys: [], silent: new kvMigrationModule.EtcdLost('no answer') });
        sandbox.stub(proto, 'isCopyUnfinished').resolves(true);
        expect(await refused()).to.contain('started and not finished');
      });

      it('says that the settings are still in etcd where Redis has none', async () => {
        entry = null;
        hangs();
        expect(await refused()).to.contain('still in etcd').and.contain('etcd could not be asked: no answer');
      });

      // etcd was silent before the copy began, so only the flag, read at the end, shows that another start made it
      it('starts where another start set the flag while this one found etcd silent', async () => {
        hangs();
        flagRead().onFirstCall().resolves(false).resolves(true);
        expect(await refused()).to.equal('');
      });

      it('is not asked once the copy is done', async () => {
        hangs();
        flagRead().resolves(true);
        expect(await refused()).to.equal('');
      });
    });

    it('leaves a conflict to the one message the start stops with', async () => {
      sandbox.stub(kvMigrationModule.KVStoreMigrationService.prototype, 'isEtcdAvailable').resolves(true);
      flagRead();
      sandbox
        .stub(kvMigrationModule.KVStoreMigrationService.prototype as any, 'connect')
        .callsFake(async function (this: any) {
          this.redisClient = { get: async () => 'newer', eval: async () => 1, quit: async () => 'OK' };
          this.etcdClient = fakeEtcd({ '/a': 'older' });
        });
      const error = mockLogger.error as sinon.SinonStub;
      expect(await refused()).to.contain('Redis already holds other values');
      const printed = error.getCalls().filter((c) => JSON.stringify(c.args).includes('Redis already holds'));
      expect(printed).to.have.lengthOf(0);
    });

    it('logs why a record was not compared', async () => {
      fs.writeFileSync(file(), 'graph=neo4j\n');
      etcd(false, false);
      const warn = mockLogger.warn as sinon.SinonStub;
      await new Application().preInitMigration();
      expect(warn.getCalls().some((c) => String(c.args[0]).includes('cannot be read'))).to.equal(true);
    });

    it('stops with the keys named where Redis differs from etcd, and records nothing', async () => {
      fs.writeFileSync(file(), 'format=1\nkey-value=etcd\n');
      etcd(true, false);
      sandbox
        .stub(kvMigrationModule.KVStoreMigrationService.prototype, 'migrate')
        .resolves({
          success: false,
          migratedKeys: [],
          failedKeys: [],
          skippedKeys: [],
          conflicts: ['/a'],
          error: 'Redis already holds other values than etcd for /a',
        });
      let thrown: Error | undefined;
      await started().catch((error: Error) => (thrown = error));
      expect(thrown?.constructor.name).to.equal('StoreRecordRefused');
      expect(thrown?.message).to.equal('Redis already holds other values than etcd for /a');
      expect(recorded()).to.equal('format=1\nkey-value=etcd\n');
    });

    it('records Redis once the copy succeeds', async () => {
      fs.writeFileSync(file(), 'format=1\nkey-value=etcd\n');
      etcd(true, false, true);
      copy();
      await started();
      expect(recorded()).to.contain('key-value=redis');
    });

    const copy = () =>
      sandbox
        .stub(kvMigrationModule.KVStoreMigrationService.prototype, 'migrate')
        .resolves({ success: true, migratedKeys: ['/a'], failedKeys: [], skippedKeys: [] });
    const code = () =>
      /PIPESHUB_STORES_CHANGE=(move-[0-9a-f]{10})/.exec(
        checkStores({ ...process.env, ETCD_URL: '' }).refusal ?? '',
      )![1]!;

    for (const [record, markEmpty] of [
      ['format=1\nkey-value=etcd\n', false],
      ['format=1\n', true],
    ] as const)
      it(`marks an empty etcd as done: ${markEmpty}`, async () => {
        fs.writeFileSync(file(), record);
        const check = sandbox
          .stub(kvMigrationModule, 'checkAndMigrateIfNeeded')
          .resolves({ success: true, migratedKeys: ['/a'], failedKeys: [], skippedKeys: [] });
        etcd(true, false, true);
        await new Application().preInitMigration();
        // only a recorded move from etcd has a code of its own
        const { moveCode, ...options } = check.firstCall.args[1] ?? {};
        expect(options).to.deep.equal({ markEmpty });
        if (markEmpty) expect(moveCode).to.equal(undefined);
        else expect(moveCode).to.match(/^move-/);
      });

    it('takes no completed flag set before this start as proof, and copies nothing', async () => {
      fs.writeFileSync(file(), 'format=1\nkey-value=etcd\n');
      etcd(true, true);
      const migrate = copy();
      const message = await refused();
      expect(message).to.contain('earlier');
      expect(message).to.contain('KV_STORE_TYPE=etcd');
      expect(message).to.contain('PIPESHUB_STORES_CHANGE=move-');
      expect(migrate.called).to.be.false;
      expect(recorded()).to.equal('format=1\nkey-value=etcd\n');
    });

    it('records Redis as soon as a fresh copy is done, before the app has started', async () => {
      fs.writeFileSync(file(), 'format=1\nkey-value=etcd\n');
      etcd(true, false, true);
      copy();
      await new Application().preInitMigration();
      expect(recorded()).to.contain('key-value=redis');
    });

    it('starts on Redis as it is with the code of the move, copying nothing', async () => {
      fs.writeFileSync(file(), 'format=1\nkey-value=etcd\n');
      for (const completed of [true, false]) {
        sandbox.restore();
        sandbox.stub(getOrgRepository(), 'countLive').resolves(1);
        sandbox.stub(KeyValueStoreService, 'getInstance').returns(settings);
        const cmConfig = createMockCmConfig();
        cmConfig.storeType = StoreType.Redis;
        sandbox.stub(cmConfigModule, 'loadConfigurationManagerConfig').returns(cmConfig);
        fs.writeFileSync(file(), 'format=1\nkey-value=etcd\n');
        delete process.env.PIPESHUB_STORES_CHANGE;
        process.env.PIPESHUB_STORES_CHANGE = code();
        etcd(true, completed);
        sandbox.stub(kvMigrationModule.KVStoreMigrationService.prototype, 'markCompleted').resolves();
        const migrate = copy();
        await started();
        expect(migrate.called, String(completed)).to.be.false;
        expect(recorded()).to.contain('key-value=redis');
      }
      delete process.env.PIPESHUB_STORES_CHANGE;
    });

    it('never copies etcd over Redis when the record says redis', async () => {
      fs.writeFileSync(file(), 'format=1\nkey-value=redis\n');
      etcd(true, false);
      const migrate = copy();
      await new Application().preInitMigration();
      expect(migrate.called).to.be.false;
    });

    // the process monitor checks this for the container; `npm start` has only this
    it('stops the API itself on stores other than the recorded ones, before any is read', async () => {
      fs.writeFileSync(file(), 'format=1\nkey-value=postgres\n');
      etcd(true, false);
      const migrate = copy();
      const message = await refused();
      expect(message).to.contain('PIPESHUB_STORES_CHANGE=move-');
      expect(migrate.called).to.be.false;
      expect(recorded()).to.equal('format=1\nkey-value=postgres\n');
    });

    it('asks for the code where ETCD_URL was removed and the record says etcd', async () => {
      fs.writeFileSync(file(), 'format=1\nkey-value=etcd\n');
      etcd(false, false);
      delete process.env.ETCD_URL;
      expect(await refused()).to.contain('PIPESHUB_STORES_CHANGE=move-');
      expect(recorded()).to.equal('format=1\nkey-value=etcd\n');
    });

    for (const namespace of ['', 'ns'])
      describe(`after a copy that stopped part-way${namespace ? ', with REDIS_KEY_NAMESPACE' : ''}`, () => {
        const prefix = `${namespace ? `${namespace}:` : ''}pipeshub:kv:`;
        const flag = `${prefix}/migrations/etcd_to_redis`;
        let data: Map<string, string>;
        let etcdKeys: Record<string, string>;
        // how many more values etcd gives before it goes away
        let reads: number;
        let up: boolean;
        // whether it goes away by not answering, as opposed to failing the call
        let silentWhenGone: boolean;

        beforeEach(() => {
          if (namespace) process.env.REDIS_KEY_NAMESPACE = namespace;
          else delete process.env.REDIS_KEY_NAMESPACE;
          // with a namespace, the flag of an earlier copy that ran without it
          data = new Map(namespace ? [['pipeshub:kv:/migrations/etcd_to_redis', 'true']] : []);
          etcdKeys = { '/a': '1', '/b': '2' };
          reads = Infinity;
          up = true;
          silentWhenGone = false;
          const redis = () => ({
            get: async (k: string) => data.get(k) ?? null,
            set: async (k: string, v: string, ...options: unknown[]) => {
              if (options.includes('NX') && data.has(k)) return null;
              data.set(k, v);
              return 'OK';
            },
            eval: async (script: string, _keys: number, k: string) => {
              expect(script).to.contain("== 'true'");
              if (data.get(k) === 'true') return 0;
              data.set(k, 'copying');
              return 1;
            },
            ttl: async () => -1,
            publish: async () => 0,
            quit: async () => 'OK',
          });
          const proto = kvMigrationModule.KVStoreMigrationService.prototype as any;
          sandbox.stub(proto, 'isEtcdAvailable').callsFake(async () => up);
          sandbox.stub(proto, 'redisProvider').callsFake(() => ({
            keyNamespace: namespace,
            createClient: redis,
            async *scanKeys(pattern: string) {
              for (const k of data.keys()) if (k.startsWith(pattern.slice(0, -1))) yield k;
            },
          }));
          sandbox.stub(proto, 'connect').callsFake(async function (this: any) {
            this.redisClient = redis();
            const etcdNow = fakeEtcd(etcdKeys);
            this.etcdClient = {
              ...etcdNow,
              get: (k: string) => ({
                exec: async () => {
                  if (reads-- <= 0) up = false;
                  if (!up && silentWhenGone) throw new GRPCDeadlineExceededError('4 DEADLINE_EXCEEDED');
                  if (!up) throw new Error('etcd went away');
                  return etcdNow.get(k).exec();
                },
              }),
            };
          });
        });

        const start = () =>
          new Application().preInitMigration().then(
            () => '',
            (error: Error) => error.message,
          );
        // the first pass reads both values, the second writes /a and loses etcd at /b
        const partCopy = async () => {
          reads = 3;
          expect(await start()).not.to.equal('');
          expect(data.get(`${prefix}/a`)).to.equal('1');
          expect(data.has(`${prefix}/b`)).to.be.false;
          reads = Infinity;
        };

        describe('where the record says the settings are in etcd', () => {
          beforeEach(() => fs.writeFileSync(file(), 'format=1\nkey-value=etcd\n'));

          it('says that a part is in Redis, and that the code gives up the rest', async () => {
            await partCopy();
            up = false;
            const message = await start();
            expect(message)
              .to.contain('was started and not finished')
              .and.contain('may hold only a part')
              .and.contain('give up what was not copied')
              .and.contain('PIPESHUB_STORES_CHANGE=move-')
              .and.not.contain('Redis was not used');
            expect(data.get(flag)).to.equal('copying');

            process.env.PIPESHUB_STORES_CHANGE = /PIPESHUB_STORES_CHANGE=(move-[\w-]+)/.exec(message)![1];
            expect(await start()).to.equal('');
            expect(data.get(flag)).to.equal('true');
          });

          it('says the same where etcd goes silent while the settings are being written', async () => {
            reads = 3;
            silentWhenGone = true;
            expect(await start())
              .to.contain('was started and not finished')
              .and.contain('etcd could not be asked: etcd stopped answering at /b')
              .and.not.contain('Redis was not used');
            expect(data.get(`${prefix}/a`)).to.equal('1');
          });

          // the mark is gone before the first look: nothing then shows that a part is there, so the text must allow for it
          it('does not say that Redis is untouched where the mark of the copy was lost', async () => {
            await partCopy();
            up = false;
            sandbox.stub(kvMigrationModule.KVStoreMigrationService.prototype, 'isCopyUnfinished').resolves(false);
            expect(await start())
              .to.contain('it was not copied to Redis')
              .and.contain('may hold a part')
              .and.not.contain('Redis was not used');
          });

          // the flag says that a copy ended, not that Redis holds what etcd holds, which this record asks for
          it('does not start on the flag another start sets after this one saw an unfinished copy', async () => {
            await partCopy();
            up = false;
            const unfinished = sandbox.stub(kvMigrationModule.KVStoreMigrationService.prototype, 'isCopyUnfinished');
            unfinished.onFirstCall().callsFake(async () => {
              data.set(flag, 'true');
              return true;
            });
            unfinished.resolves(false);
            expect(await start()).to.contain('was started and not finished');
          });

          // a Redis that failed over may lose the mark and keep a part of the settings
          it('does not start on the part where the mark is gone by the next look', async () => {
            await partCopy();
            up = false;
            const unfinished = sandbox.stub(kvMigrationModule.KVStoreMigrationService.prototype, 'isCopyUnfinished');
            unfinished.onFirstCall().resolves(true).resolves(false);
            expect(await start()).to.contain('will not start');
          });

          it('says that it was not copied where no part was', async () => {
            up = false;
            expect(await start()).to.contain('it was not copied to Redis');
          });
        });

        it('does not start while etcd stays away, and finishes the copy when it is back', async () => {
          await partCopy();
          expect(await start())
            .to.contain('was started and not finished')
            .and.contain('Stop every other instance first')
            .and.contain('etcd.enabled=true')
            .and.contain(`set the Redis key ${flag} to true`);
          up = true;
          expect(await start()).to.equal('');
          expect(data.get(`${prefix}/b`)).to.equal('2');
          expect(data.get(flag)).to.equal('true');
        });

        it('does not start where ETCD_URL was removed since', async () => {
          await partCopy();
          delete process.env.ETCD_URL;
          expect(await start()).to.contain('was started and not finished');
        });

        it('does not tell a recorded Redis install that etcd will be copied', async () => {
          await partCopy();
          fs.writeFileSync(file(), 'format=1\nkey-value=redis\n');
          up = true;
          expect(await start())
            .to.contain('nothing is copied from etcd again')
            .and.not.contain('ETCD_URL');
        });

        it('starts on what Redis holds once the flag is set to true by hand', async () => {
          await partCopy();
          expect(await start()).to.contain(flag);
          data.set(flag, 'true');
          expect(await start()).to.equal('');
        });

        // a rolling upgrade: the old pod saves /a again between the starts, and etcd comes and goes
        it('never starts on the part, whether it meets a changed key or an etcd that is away', async () => {
          await partCopy();
          up = true;
          etcdKeys['/a'] = 'saved again';
          expect(await start())
            .to.contain('Redis already holds other values')
            .and.contain(`SET '${flag}' true`)
            .and.not.contain('stop etcd');
          up = false;
          expect(await start()).to.contain('was started and not finished');
          expect(data.get(flag)).to.equal('copying');
        });

        it('keeps Redis on a changed key once the flag is set by hand', async () => {
          await partCopy();
          up = true;
          etcdKeys['/a'] = 'saved again';
          expect(await start()).to.contain(flag);
          data.set(flag, 'true');
          up = false;
          expect(await start()).to.equal('');
          expect(data.get(`${prefix}/a`)).to.equal('1');
        });

        // whatever the flag holds that is not `true`, no app runs over it
        for (const value of ['copying', 'conflict', 'false'])
          it(`runs no app while the flag says ${value}: etcd away, ETCD_URL unset, or Redis recorded`, async () => {
            data.set(flag, value);
            up = false;
            expect(await start()).to.contain('was started and not finished');
            delete process.env.ETCD_URL;
            expect(await start()).to.contain('was started and not finished');
            fs.writeFileSync(file(), 'format=1\nkey-value=redis\n');
            expect(await start()).to.contain('was started and not finished');
            expect(data.get(flag)).to.equal(value);
          });

        it('waits for a Redis that is not up yet, as the settings store does', async () => {
          (KeyValueStoreService.prototype.connect as sinon.SinonStub).restore();
          (KeyValueStoreService.getInstance as sinon.SinonStub).restore();
          const before = (KeyValueStoreService as any).instance;
          (KeyValueStoreService as any).instance = undefined;
          let refusals = 2;
          sandbox.stub(KeyValueStoreService.prototype as any, 'sleep').resolves();
          sandbox.stub(KeyValueStoreFactory, 'createStore').returns({
            healthCheck: async () => refusals-- <= 0,
            getKey: async (key: string) => (key === '/system/dataEdition' ? null : 'stored'),
          } as any);
          const proto = kvMigrationModule.KVStoreMigrationService.prototype as any;
          proto.redisProvider.callsFake(() => ({
            keyNamespace: namespace,
            createClient: () => ({
              get: async () => {
                if (refusals >= 0) throw new Error('connect ECONNREFUSED');
                return 'true';
              },
              quit: async () => 'OK',
            }),
          }));
          delete process.env.ETCD_URL;
          try {
            expect(await start()).to.equal('');
            expect(refusals).to.be.below(0);
          } finally {
            (KeyValueStoreService as any).instance = before;
          }
        });

        it('gives one way on where the part has no secretKeys: the empty-store code, not the flag', async () => {
          await partCopy();
          entry = null;
          const message = await start();
          expect(message)
            .to.contain('was started and not finished')
            .and.contain('no /services/secretKeys')
            .and.not.contain('redis-cli');
          process.env.PIPESHUB_STORES_CHANGE = /PIPESHUB_STORES_CHANGE=(empty-[0-9a-f]{10})/.exec(message)![1]!;
          expect(await start()).to.equal('');
          expect(data.get(flag)).to.equal('true');
          expect(data.get(`${prefix}/a`)).to.equal('1');
        });

        it('still refuses a part without secretKeys once the flag is set to true by hand', async () => {
          await partCopy();
          data.set(flag, 'true');
          entry = null;
          up = true;
          expect(await start())
            .to.contain('has an organisation')
            .and.contain(`delete the Redis key ${flag}`);
          expect(data.has(`${prefix}/b`)).to.be.false;
        });

        it('says, on a changed key, that keeping Redis will ask for the code where secretKeys is missing', async () => {
          await partCopy();
          entry = null;
          up = true;
          etcdKeys['/a'] = 'saved again';
          etcdKeys['/services/secretKeys'] = 'sealed';
          expect(await start())
            .to.contain('Redis already holds other values')
            .and.contain('Redis has no /services/secretKeys');
        });

        it('leaves the flag true after any start that completes over a mark', async () => {
          data.set(flag, 'copying');
          data.set(`${prefix}/a`, '1');
          data.set(`${prefix}/b`, '2');
          expect(await start()).to.equal('');
          expect(data.get(flag)).to.equal('true');
        });
      });

    describe('with REDIS_KEY_NAMESPACE, after a copy that ran without it', () => {
      const old = 'pipeshub:kv:/migrations/etcd_to_redis';
      let data: Map<string, string>;
      // etcd keys with a lease, and Redis keys with an expiry
      let leased: Set<string>;
      let expiring: Set<string>;
      let noTtl = false;

      beforeEach(() => {
        leased = new Set();
        expiring = new Set();
        noTtl = false;
        process.env.REDIS_KEY_NAMESPACE = 'ns';
        data = new Map([[old, 'true'], ['pipeshub:kv:/a', 'copied before']]);
        fs.writeFileSync(file(), 'format=1\nkey-value=redis\n');
      });

      const stores = (etcdUp: boolean, keys: Record<string, string> = { '/a': 'in etcd' }) => {
        const redis = () => ({
          get: async (k: string) => data.get(k) ?? null,
          set: async (k: string, v: string, ...options: unknown[]) => {
            if (options.includes('NX') && data.has(k)) return null;
            data.set(k, v);
            return 'OK';
          },
          eval: async (_script: string, _keys: number, k: string) => {
            if (data.get(k) === 'true') return 0;
            data.set(k, 'copying');
            return 1;
          },
          ttl: async (k: string) => {
            if (noTtl) throw new Error("NOPERM this user has no permissions to run the 'ttl' command");
            return expiring.has(k) ? 30 : data.has(k) ? -1 : -2;
          },
          publish: async () => 0,
          quit: async () => 'OK',
        });
        const proto = kvMigrationModule.KVStoreMigrationService.prototype as any;
        sandbox.stub(proto, 'isEtcdAvailable').resolves(etcdUp);
        sandbox.stub(proto, 'redisProvider').callsFake(() => ({
          keyNamespace: process.env.REDIS_KEY_NAMESPACE ?? '',
          createClient: redis,
          async *scanKeys(pattern: string) {
            for (const k of data.keys())
              if (k.startsWith(pattern.slice(0, -1))) yield k;
          },
        }));
        sandbox.stub(proto, 'connect').callsFake(async function (this: any) {
          this.redisClient = redis();
          this.etcdClient = fakeEtcd(keys, leased);
        });
      };
      const start = () => new Application().preInitMigration();
      const warned = () =>
        (mockLogger.warn as sinon.SinonStub).getCalls().map((c) => String(c.args[0])).join('\n');

      // Redis is the recorded store: a copy here would bring back what was deleted since, and nothing tells that
      // apart from an empty or half-made store
      for (const [name, held] of [
        ['the namespace is empty', undefined],
        ['it holds only what etcd holds', 'in etcd'],
      ] as const)
        it(`never copies once the record says redis, although ${name}`, async () => {
          if (held !== undefined) data.set('ns:pipeshub:kv:/a', held);
          const before = [...data];
          stores(true, { '/a': 'in etcd', '/deleted-since': 'in etcd' });
          await start();
          expect([...data]).to.deep.equal(before);
          expect(warned()).to.contain('was not used').and.contain(`ns:${old}`);
        });

      // 1.3 and earlier wrote no record: the upgrade of a hit install, whose admin has entered the settings again
      for (const [name, record] of [
        ['nothing is recorded', undefined],
        ['the record says redis', 'format=1\nkey-value=redis\n'],
      ] as const)
        it(`copies nothing into a namespace in use, and says how to take the old copy, where ${name}`, async () => {
          if (record === undefined) fs.rmSync(file());
          data.set('ns:pipeshub:kv:/a', 'saved since');
          const held = [...data];
          stores(true, { '/a': 'in etcd', '/deleted-since': 'in etcd' });
          await start();
          expect([...data]).to.deep.equal(held);
          expect(warned())
            .to.contain('was not used')
            .and.contain('may come back')
            .and.contain('The copy made without the namespace')
            .and.contain(`ns:${old}`);
        });

      it('completes a copy that stopped part-way, which holds only what etcd holds', async () => {
        fs.rmSync(file());
        data.set('ns:pipeshub:kv:/a', 'in etcd');
        stores(true, { '/a': 'in etcd', '/b': 'in etcd too' });
        await start();
        expect(data.get('ns:pipeshub:kv:/b')).to.equal('in etcd too');
        expect(data.get(`ns:${old}`)).to.equal('true');
      });

      it('takes a key etcd does not hold as saved since', async () => {
        fs.rmSync(file());
        data.set('ns:pipeshub:kv:/a', 'in etcd');
        data.set('ns:pipeshub:kv:/new', 'saved since');
        stores(true, { '/a': 'in etcd', '/b': 'in etcd too' });
        await start();
        expect(data.has('ns:pipeshub:kv:/b')).to.equal(false);
        expect(warned()).to.contain('was not used');
      });

      it('warns, copying nothing, where the namespace holds keys and etcd cannot be asked', async () => {
        fs.rmSync(file());
        data.set('ns:pipeshub:kv:/a', 'in etcd');
        const held = [...data];
        stores(false);
        await start();
        expect([...data]).to.deep.equal(held);
        expect(warned()).to.contain('was not used');
      });

      it('copies where the record says etcd, whatever the namespace holds', async () => {
        fs.writeFileSync(file(), 'format=1\nkey-value=etcd\n');
        data.set('ns:pipeshub:kv:/a', 'in etcd');
        stores(true, { '/a': 'in etcd', '/b': 'in etcd too' });
        await start();
        expect(data.get('ns:pipeshub:kv:/b')).to.equal('in etcd too');
      });

      it('copies nothing where it cannot tell whether the namespace is in use', async () => {
        fs.rmSync(file());
        stores(true);
        sandbox
          .stub(kvMigrationModule.KVStoreMigrationService.prototype, 'isRedisInUse')
          .rejects(new Error('ECONNRESET'));
        expect(await refused()).to.contain('ECONNRESET');
        expect(data.has('ns:pipeshub:kv:/a')).to.equal(false);
      });

      // recorded owner etcd, no code: the record moves only where both stores hold the same, both ways
      const same = { 'ns:pipeshub:kv:/a': '1', 'ns:pipeshub:kv:/b': '2' };
      for (const [flag, redisName, held, etcdUp, moves] of [
        ['unset', 'nothing', {}, true, true],
        ['unset', 'a part of it', { 'ns:pipeshub:kv:/a': '1' }, true, true],
        ['unset', 'another value', { 'ns:pipeshub:kv:/a': 'other' }, true, false],
        ['unset', 'a key etcd no longer has', { 'ns:pipeshub:kv:/gone': '0' }, true, false],
        ['unset', 'nothing and etcd is down', {}, false, false],
        ['set', 'the same', same, true, true],
        ['set', 'a key less', { 'ns:pipeshub:kv:/a': '1' }, true, false],
        ['set', 'another value', { ...same, 'ns:pipeshub:kv:/a': 'other' }, true, false],
        ['set', 'a key etcd no longer has', { ...same, 'ns:pipeshub:kv:/gone': '0' }, true, false],
        ['set', 'the same but etcd is down', same, false, false],
      ] as const)
        it(`${moves ? 'moves' : 'keeps'} the record where the flag is ${flag} and Redis holds ${redisName}`, async () => {
          fs.writeFileSync(file(), 'format=1\nkey-value=etcd\n');
          data = new Map(Object.entries<string>(held as Record<string, string>));
          if (flag === 'set') data.set(`ns:${old}`, 'true');
          stores(etcdUp, { '/a': '1', '/b': '2' });
          const message = await start().then(
            () => '',
            (error: Error) => error.message,
          );
          expect(recorded()).to.contain(moves ? 'key-value=redis' : 'key-value=etcd');
          expect(message === '').to.equal(moves);
        });

      // another start at work: it accepts Redis as it is (the flag) or copies, while this one is between two keys
      for (const [name, held, meanwhile] of [
        ['Redis lacks a key', {}, () => undefined],
        ['a value differs', { '/a': '1', '/b': 'other' }, () => undefined],
        ['a key this start had matched is deleted', { '/a': '1' }, () => {
          data.set('ns:pipeshub:kv:/b', '2');
          data.delete('ns:pipeshub:kv:/a');
        }],
      ] as const)
        it(`keeps the record where another start sets the flag and ${name}`, async () => {
          fs.writeFileSync(file(), 'format=1\nkey-value=etcd\n');
          data = new Map(
            Object.entries<string>(held as Record<string, string>).map(([k, v]) => [`ns:pipeshub:kv:${k}`, v]),
          );
          let done = false;
          stores(true, {
            '/a': '1',
            get '/b'() {
              if (!done) {
                done = true;
                meanwhile();
                data.set(`ns:${old}`, 'true');
              }
              return '2';
            },
          });
          expect(await refused()).to.contain('PIPESHUB_STORES_CHANGE=move-');
          expect(recorded()).to.contain('key-value=etcd');
        });

      for (const [name, arrange] of [
        ['etcd holds a claim with a lease', () => leased.add('/claim')],
        ['a service on Redis holds a lease', () => {
          data.set('ns:pipeshub:kv:/held', '1');
          expiring.add('ns:pipeshub:kv:/held');
          data.set('ns:pipeshub:kv:/claim', 'x');
        }],
      ] as const)
        it(`moves the record although ${name}`, async () => {
          fs.writeFileSync(file(), 'format=1\nkey-value=etcd\n');
          data = new Map();
          arrange();
          stores(true, { '/a': '1', '/claim': 'x' });
          await start();
          expect(recorded()).to.contain('key-value=redis');
          expect(data.has('ns:pipeshub:kv:/claim')).to.equal(!leased.has('/claim'));
        });

      it('moves the record for a Redis user that may not run TTL', async () => {
        fs.writeFileSync(file(), 'format=1\nkey-value=etcd\n');
        data = new Map();
        noTtl = true;
        stores(true, { '/a': '1' });
        await start();
        expect(recorded()).to.contain('key-value=redis');
      });

      // generated at start (the spend guard's key): a parse pod on Redis may have made one before the copy
      const hmac = '/services/indexing/spendGuard/hmacKey';
      for (const [name, onEtcd, onRedis, after] of [
        ['Redis lacks it', 'etcd key', undefined, 'etcd key'],
        ['Redis holds another', 'etcd key', 'made on Redis', 'made on Redis'],
        ['only Redis holds it', undefined, 'made on Redis', 'made on Redis'],
      ] as const)
        it(`moves the record with a generated key where ${name}`, async () => {
          fs.writeFileSync(file(), 'format=1\nkey-value=etcd\n');
          data = new Map(onRedis === undefined ? [] : [[`ns:pipeshub:kv:${hmac}`, onRedis]]);
          stores(true, { '/a': '1', ...(onEtcd === undefined ? {} : { [hmac]: onEtcd }) });
          await start();
          expect(recorded()).to.contain('key-value=redis');
          expect(data.get(`ns:pipeshub:kv:${hmac}`)).to.equal(after);
        });

      // lacking after the copy: it was lost, or the flag says "as it is"; work filed under the old key would be orphaned
      it('keeps the record where the flag is set and Redis lacks a generated key that etcd holds', async () => {
        fs.writeFileSync(file(), 'format=1\nkey-value=etcd\n');
        data = new Map([['ns:pipeshub:kv:/a', '1'], [`ns:${old}`, 'true']]);
        stores(true, { '/a': '1', [hmac]: 'etcd key' });
        expect(await refused()).to.contain('PIPESHUB_STORES_CHANGE=move-');
      });

      it('takes a namespace that holds only a generated key as not in use', async () => {
        fs.rmSync(file());
        data.set(`ns:pipeshub:kv:${hmac}`, 'made on Redis');
        stores(true);
        await start();
        expect(data.get('ns:pipeshub:kv:/a')).to.equal('in etcd');
      });

      it('does not stop a replica whose record another moved and then wrote to', async () => {
        fs.writeFileSync(file(), 'format=1\nkey-value=etcd\n');
        data = new Map([...Object.entries(same), [`ns:${old}`, 'true']]);
        stores(true, {
          '/a': '1',
          // read while this start compares: the other one records Redis, and its app saves another value
          get '/b'() {
            fs.writeFileSync(file(), 'format=1\nkey-value=redis\n');
            return 'as it was';
          },
        });
        await start();
        expect(recorded()).to.equal('format=1\nkey-value=redis\n');
      });

      it('names the keys that differ, and no value', async () => {
        fs.writeFileSync(file(), 'format=1\nkey-value=etcd\n');
        data = new Map([
          ['ns:pipeshub:kv:/a', 'secret-in-redis'],
          ['ns:pipeshub:kv:/only-redis', 'x'],
          [`ns:${old}`, 'true'],
        ]);
        stores(true, { '/a': 'secret-in-etcd', '/only-etcd': 'y' });
        expect(await refused())
          .to.contain('Only etcd holds 1 key(s): /only-etcd')
          .and.contain('Only Redis holds 1 key(s): /only-redis')
          .and.contain('Redis holds another value for 1 key(s): /a')
          .and.not.contain('secret-in');
      });

      it('names twenty keys and counts the rest', async () => {
        fs.writeFileSync(file(), 'format=1\nkey-value=etcd\n');
        data = new Map([[`ns:${old}`, 'true']]);
        stores(true, Object.fromEntries(Array.from({ length: 23 }, (_, i) => [`/k${i}`, 'v'])));
        expect(await refused()).to.contain('Only etcd holds 23 key(s): /k0, ').and.contain('/k19, and 3 more');
      });

      it('says that etcd could not be reached, not that the stores differ', async () => {
        fs.writeFileSync(file(), 'format=1\nkey-value=etcd\n');
        data = new Map([...Object.entries(same), [`ns:${old}`, 'true']]);
        stores(false);
        expect(await refused())
          .to.contain('etcd could not be reached, so the two were not compared')
          .and.not.contain('does not hold exactly');
      });

      it('says why etcd could not be compared where it does not answer', async () => {
        fs.writeFileSync(file(), 'format=1\nkey-value=etcd\n');
        data = new Map([...Object.entries(same), [`ns:${old}`, 'true']]);
        stores(true);
        const available = kvMigrationModule.KVStoreMigrationService.prototype.isEtcdAvailable as sinon.SinonStub;
        available.rejects(new kvMigrationModule.EtcdLost('no answer in time'));
        expect(await refused())
          .to.contain('so the two were not compared')
          .and.contain('etcd could not be asked: no answer in time');
      });

      it('says to stop what still runs on etcd, and how to carry newer etcd settings over', async () => {
        fs.writeFileSync(file(), 'format=1\nkey-value=etcd\n');
        data = new Map([[`ns:${old}`, 'true']]);
        stores(true);
        expect(await refused())
          .to.contain('still runs on etcd')
          .and.contain('To move from etcd a second');
      });

      // nothing recorded, nothing astray: an ordinary first move, as before
      it('copies on a first move although Redis holds a key etcd does not', async () => {
        fs.rmSync(file());
        data = new Map([['ns:pipeshub:kv:/own', 'x']]);
        stores(true);
        await start();
        expect(data.get('ns:pipeshub:kv:/a')).to.equal('in etcd');
      });

      for (const [name, etcdUrl] of [
        ['etcd cannot be reached', 'http://etcd:2379'],
        ['ETCD_URL is not set', ''],
      ] as const)
        it(`goes on and says how to copy when ${name}`, async () => {
          process.env.ETCD_URL = etcdUrl;
          stores(false);
          await start();
          expect(warned()).to.contain(`ns:${old}`).and.contain('pipeshub:kv:').and.contain('etcd');
          expect(data.size).to.equal(2);
        });

      it('copies nothing without the flag of an earlier copy', async () => {
        data.delete(old);
        stores(true);
        await start();
        expect(data.has('ns:pipeshub:kv:/a')).to.equal(false);
      });

      for (const namespace of ['ns', '']) {
        const flag = `${namespace ? 'ns:' : ''}${old}`;
        const where = namespace || 'no namespace';
        const choose = async () => {
          process.env.REDIS_KEY_NAMESPACE = namespace;
          fs.writeFileSync(file(), 'format=1\nkey-value=etcd\n');
          data.delete(flag);
          process.env.PIPESHUB_STORES_CHANGE = code();
        };

        it(`marks the copy done when Redis is accepted as it is (${where})`, async () => {
          stores(true);
          await choose();
          await start();
          expect(data.get(flag)).to.equal('true');
          expect(data.has(`${namespace ? 'ns:' : ''}pipeshub:kv:/a`)).to.equal(namespace === '');
        });

        // the choice is on Redis before the record is: a start that died in between must not copy after all
        it(`copies nothing once the code is gone, record written or not (${where})`, async () => {
          stores(true);
          await choose();
          await start();
          delete process.env.PIPESHUB_STORES_CHANGE;
          const held = [...data];
          expect(await refused()).to.contain('PIPESHUB_STORES_CHANGE=move-');
          expect([...data]).to.deep.equal(held);
          fs.writeFileSync(file(), 'format=1\nkey-value=redis\n');
          await start();
          expect([...data]).to.deep.equal(held);
        });
      }

      it('marks the copy done for an accepted code also where ETCD_URL is not set', async () => {
        process.env.ETCD_URL = '';
        stores(false);
        fs.writeFileSync(file(), 'format=1\nkey-value=etcd\n');
        process.env.PIPESHUB_STORES_CHANGE = code();
        await start();
        expect(data.get(`ns:${old}`)).to.equal('true');
      });

      it('does not start where the choice cannot be written to Redis', async () => {
        stores(true);
        fs.writeFileSync(file(), 'format=1\nkey-value=etcd\n');
        process.env.PIPESHUB_STORES_CHANGE = code();
        const set = sandbox
          .stub(kvMigrationModule.KVStoreMigrationService.prototype, 'markCompleted' as any)
          .rejects(new Error('READONLY'));
        expect(await refused()).to.contain('READONLY');
        expect(set.calledOnce).to.equal(true);
        expect(recorded()).to.equal('format=1\nkey-value=etcd\n');
      });

      it('names the key also for an install that chose Redis as it is', async () => {
        stores(false);
        await start();
        expect(warned()).to.contain('To keep Redis as it is');
      });

      // a fresh or wrong volume answers with nothing: taken as done, the right one would never be asked
      it('takes an empty etcd for no answer, and copies from the right one later', async () => {
        fs.rmSync(file());
        const keys: Record<string, string> = {};
        stores(true, keys);
        await start();
        expect(data.has(`ns:${old}`)).to.equal(false);
        keys['/a'] = 'in etcd';
        await start();
        expect(data.get('ns:pipeshub:kv:/a')).to.equal('in etcd');
      });

      it('stops warning an install that never used etcd once the key it names is set', async () => {
        stores(true, {});
        await start();
        expect(warned()).to.contain(`ns:${old}`);
        data.set(`ns:${old}`, 'true');
        (mockLogger.warn as sinon.SinonStub).resetHistory();
        await start();
        expect(warned()).to.not.contain('REDIS_KEY_NAMESPACE');
      });

      it('says what it was writing when the accepted code cannot be recorded on Redis', async () => {
        stores(true);
        fs.writeFileSync(file(), 'format=1\nkey-value=etcd\n');
        process.env.PIPESHUB_STORES_CHANGE = code();
        sandbox
          .stub(kvMigrationModule.KVStoreMigrationService.prototype, 'markCompleted')
          .rejects(new Error('READONLY'));
        expect(await refused())
          .to.contain('PIPESHUB_STORES_CHANGE')
          .and.contain(`ns:${old}`)
          .and.contain('READONLY')
          .and.contain('start again');
      });

      const forbidden = () => {
        const real = data.get.bind(data);
        data.get = (k: string) => {
          if (!k.startsWith('ns:')) throw new Error('NOPERM no permissions to access a key');
          return real(k);
        };
      };

      for (const [name, etcdUrl] of [
        ['the record says redis', 'http://etcd:2379'],
        ['ETCD_URL is not set', ''],
      ] as const)
        it(`says it cannot tell where the outside flag may not be read and ${name}`, async () => {
          process.env.ETCD_URL = etcdUrl;
          forbidden();
          stores(true);
          await start();
          expect(warned()).to.contain('cannot be told').and.contain(`ns:${old}`);
          expect(data.has('ns:pipeshub:kv:/a')).to.equal(false);
        });

      it('copies nothing into a namespace in use where the outside flag may not be read', async () => {
        fs.rmSync(file());
        data.set('ns:pipeshub:kv:/a', 'saved since');
        forbidden();
        stores(true, { '/a': 'in etcd', '/b': 'in etcd' });
        await start();
        expect(data.has('ns:pipeshub:kv:/b')).to.equal(false);
        expect(warned()).to.contain('cannot be told');
      });

      it('does not take an empty etcd as done where the outside flag may not be read', async () => {
        fs.rmSync(file());
        forbidden();
        stores(true, {});
        await start();
        expect(data.has(`ns:${old}`)).to.equal(false);
        expect(warned()).to.contain('cannot be told');
      });

      it('copies nothing without a namespace', async () => {
        process.env.REDIS_KEY_NAMESPACE = '';
        stores(true);
        await start();
        expect([...data.keys()].sort()).to.deep.equal(['pipeshub:kv:/a', old]);
      });
    });

    it('starts an install that never used etcd but has ETCD_URL', async () => {
      fs.writeFileSync(file(), 'format=1\nkey-value=redis\n');
      etcd(false, false);
      await started();
      expect(recorded()).to.contain('key-value=redis');
    });
  });

  // =========================================================================
  // preInitMigration()
  // =========================================================================
  describe('preInitMigration()', () => {
    beforeEach(() => {
      const proto = kvMigrationModule.KVStoreMigrationService.prototype;
      sandbox.stub(proto, 'isMigrationCompleted').resolves(false);
      sandbox.stub(proto, 'isCopyUnfinished').resolves(false);
      sandbox.stub(KeyValueStoreService, 'getInstance').returns({
        get: async (key: string) => (key === '/system/dataEdition' ? null : 'stored'),
        connect: async () => {},
      } as any);
    });

    it('should skip migration when storeType is not Redis', async () => {
      const app = new Application();
      const cmConfig = createMockCmConfig();
      cmConfig.storeType = StoreType.Etcd3;
      sandbox
        .stub(cmConfigModule, 'loadConfigurationManagerConfig')
        .returns(cmConfig);

      const migrationStub = sandbox.stub(
        kvMigrationModule,
        'checkAndMigrateIfNeeded',
      );

      await app.preInitMigration();

      expect(migrationStub.called).to.be.false;
    });

    it('should skip migration when ETCD_URL is not set', async () => {
      const app = new Application();
      const cmConfig = createMockCmConfig();
      cmConfig.storeType = StoreType.Redis;
      sandbox
        .stub(cmConfigModule, 'loadConfigurationManagerConfig')
        .returns(cmConfig);

      const originalEtcdUrl = process.env.ETCD_URL;
      delete process.env.ETCD_URL;

      const migrationStub = sandbox.stub(
        kvMigrationModule,
        'checkAndMigrateIfNeeded',
      );

      try {
        await app.preInitMigration();
        expect(migrationStub.called).to.be.false;
      } finally {
        restoreEnv('ETCD_URL', originalEtcdUrl);
      }
    });

    it('should run migration when storeType is Redis and ETCD_URL is set', async () => {
      const app = new Application();
      const cmConfig = createMockCmConfig();
      cmConfig.storeType = StoreType.Redis;
      sandbox
        .stub(cmConfigModule, 'loadConfigurationManagerConfig')
        .returns(cmConfig);

      const originalEtcdUrl = process.env.ETCD_URL;
      process.env.ETCD_URL = 'http://localhost:2379';

      const migrationStub = sandbox
        .stub(kvMigrationModule, 'checkAndMigrateIfNeeded')
        .resolves({
          success: true,
          migratedKeys: ['key1', 'key2'],
          failedKeys: [],
          skippedKeys: [],
        });

      try {
        await app.preInitMigration();
        expect(migrationStub.calledOnce).to.be.true;
      } finally {
        restoreEnv('ETCD_URL', originalEtcdUrl);
      }
    });

    it('should handle migration returning null (already completed)', async () => {
      const app = new Application();
      const cmConfig = createMockCmConfig();
      cmConfig.storeType = StoreType.Redis;
      sandbox
        .stub(cmConfigModule, 'loadConfigurationManagerConfig')
        .returns(cmConfig);

      const originalEtcdUrl = process.env.ETCD_URL;
      process.env.ETCD_URL = 'http://localhost:2379';

      sandbox.stub(kvMigrationModule, 'checkAndMigrateIfNeeded').resolves(null);

      try {
        // Should NOT throw
        await app.preInitMigration();
      } finally {
        restoreEnv('ETCD_URL', originalEtcdUrl);
      }
    });

    it('should throw if migration fails', async () => {
      const app = new Application();
      const cmConfig = createMockCmConfig();
      cmConfig.storeType = StoreType.Redis;
      sandbox
        .stub(cmConfigModule, 'loadConfigurationManagerConfig')
        .returns(cmConfig);

      const originalEtcdUrl = process.env.ETCD_URL;
      process.env.ETCD_URL = 'http://localhost:2379';

      sandbox.stub(kvMigrationModule, 'checkAndMigrateIfNeeded').resolves({
        success: false,
        migratedKeys: [],
        failedKeys: ['secretKey'],
        skippedKeys: [],
        error: 'Connection timeout',
      });

      try {
        await app.preInitMigration();
        expect.fail('Should have thrown');
      } catch (err: any) {
        expect(err.message).to.include('KV store migration failed');
        expect(err.message).to.include('Connection timeout');
      } finally {
        restoreEnv('ETCD_URL', originalEtcdUrl);
      }
    });
  });

  // =========================================================================
  // setupSlackEventsProxy()
  // =========================================================================
  describe('setupSlackEventsProxy()', () => {
    it('should use SLACK_BOT_PORT from environment', async () => {
      const original = process.env.SLACK_BOT_PORT;
      process.env.SLACK_BOT_PORT = '4040';

      try {
        sandbox
          .stub(appConfigModule, 'loadAppConfig')
          .resolves(createMockAppConfig());
        sandbox
          .stub(cmConfigModule, 'loadConfigurationManagerConfig')
          .returns(createMockCmConfig());
        sandbox
          .stub(messageBrokerModule, 'ensureMessageTopicsExist')
          .resolves();
        sandbox.stub(oauthProviderModule, 'registerOAuthTokenService');

        const app = new Application();
        stubAllContainers(sandbox);
        await app.initialize();

        // The proxy is registered — we can verify via the router stack
        const expressApp = (app as any).app as express.Express;
        const stack = (expressApp as any)._router?.stack || [];
        const slackLayer = stack.find(
          (layer: any) => layer.regexp && layer.regexp.test('/slack/events'),
        );
        expect(slackLayer).to.exist;
      } finally {
        restoreEnv('SLACK_BOT_PORT', original);
      }
    });

    it('should default SLACK_BOT_PORT to 3020', async () => {
      const original = process.env.SLACK_BOT_PORT;
      delete process.env.SLACK_BOT_PORT;

      try {
        sandbox
          .stub(appConfigModule, 'loadAppConfig')
          .resolves(createMockAppConfig());
        sandbox
          .stub(cmConfigModule, 'loadConfigurationManagerConfig')
          .returns(createMockCmConfig());
        sandbox
          .stub(messageBrokerModule, 'ensureMessageTopicsExist')
          .resolves();
        sandbox.stub(oauthProviderModule, 'registerOAuthTokenService');

        const app = new Application();
        stubAllContainers(sandbox);
        await app.initialize();

        // Proxy should still be registered with default port
        const expressApp = (app as any).app as express.Express;
        const stack = (expressApp as any)._router?.stack || [];
        const slackLayer = stack.find(
          (layer: any) => layer.regexp && layer.regexp.test('/slack/events'),
        );
        expect(slackLayer).to.exist;
      } finally {
        restoreEnv('SLACK_BOT_PORT', original);
      }
    });
  });

  // =========================================================================
  // addOAuthServicesToAuthMiddleware()
  // =========================================================================
  describe('addOAuthServicesToAuthMiddleware()', () => {
    it('should register OAuthTokenService from the oauth provider container', async () => {
      const app = new Application();
      (app as any).logger = mockLogger;

      const mockOAuthTokenService = { validateToken: sandbox.stub() };
      const oauthContainer = new Container();
      oauthContainer
        .bind<any>('OAuthTokenService')
        .toConstantValue(mockOAuthTokenService);
      (app as any).oauthProviderContainer = oauthContainer;

      const registerStub = sandbox.stub(
        oauthProviderModule,
        'registerOAuthTokenService',
      );

      await app.addOAuthServicesToAuthMiddleware();

      expect(registerStub.calledOnce).to.be.true;
      expect(registerStub.firstCall.args[0]).to.equal(mockOAuthTokenService);
    });

    it('should warn but not throw if OAuthTokenService lookup fails', async () => {
      const app = new Application();
      (app as any).logger = mockLogger;

      // Empty container — no OAuthTokenService bound
      const emptyContainer = new Container();
      (app as any).oauthProviderContainer = emptyContainer;

      // Should NOT throw
      await app.addOAuthServicesToAuthMiddleware();

      expect(mockLogger.warn.called).to.be.true;
    });
  });


  // =========================================================================
  // setupApiDocs()
  // =========================================================================
  describe('setupApiDocs()', () => {
    it('should mount API docs at /api/v1/docs after initialization', async () => {
      sandbox
        .stub(appConfigModule, 'loadAppConfig')
        .resolves(createMockAppConfig());
      sandbox
        .stub(cmConfigModule, 'loadConfigurationManagerConfig')
        .returns(createMockCmConfig());
      sandbox.stub(messageBrokerModule, 'ensureMessageTopicsExist').resolves();
      sandbox.stub(oauthProviderModule, 'registerOAuthTokenService');

      const app = new Application();
      stubAllContainers(sandbox);
      await app.initialize();

      const expressApp = (app as any).app as express.Express;
      const stack = (expressApp as any)._router?.stack || [];
      const docsLayer = stack.find(
        (layer: any) => layer.regexp && layer.regexp.test('/api/v1/docs'),
      );
      expect(docsLayer).to.exist;
    });
  });

  // =========================================================================
  // CORS configuration
  // =========================================================================
  describe('CORS configuration', () => {
    it('should use ALLOWED_ORIGINS from environment', async () => {
      const original = process.env.ALLOWED_ORIGINS;
      process.env.ALLOWED_ORIGINS =
        'https://example.com,https://app.example.com';

      try {
        sandbox
          .stub(appConfigModule, 'loadAppConfig')
          .resolves(createMockAppConfig());
        sandbox
          .stub(cmConfigModule, 'loadConfigurationManagerConfig')
          .returns(createMockCmConfig());
        sandbox
          .stub(messageBrokerModule, 'ensureMessageTopicsExist')
          .resolves();
        sandbox.stub(oauthProviderModule, 'registerOAuthTokenService');

        const app = new Application();
        stubAllContainers(sandbox);
        await app.initialize();

        // CORS middleware is registered — check the stack
        const expressApp = (app as any).app as express.Express;
        const stack = (expressApp as any)._router?.stack || [];
        const corsLayer = stack.find((l: any) => l.name === 'corsMiddleware');
        expect(corsLayer).to.exist;
      } finally {
        restoreEnv('ALLOWED_ORIGINS', original);
      }
    });

    it('should default to localhost:3001 when ALLOWED_ORIGINS is not set', async () => {
      const original = process.env.ALLOWED_ORIGINS;
      delete process.env.ALLOWED_ORIGINS;

      try {
        sandbox
          .stub(appConfigModule, 'loadAppConfig')
          .resolves(createMockAppConfig());
        sandbox
          .stub(cmConfigModule, 'loadConfigurationManagerConfig')
          .returns(createMockCmConfig());
        sandbox
          .stub(messageBrokerModule, 'ensureMessageTopicsExist')
          .resolves();
        sandbox.stub(oauthProviderModule, 'registerOAuthTokenService');

        const app = new Application();
        stubAllContainers(sandbox);
        await app.initialize();

        // Just verify CORS is mounted — the default is embedded in the code
        const expressApp = (app as any).app as express.Express;
        const stack = (expressApp as any)._router?.stack || [];
        const corsLayer = stack.find((l: any) => l.name === 'corsMiddleware');
        expect(corsLayer).to.exist;
      } finally {
        restoreEnv('ALLOWED_ORIGINS', original);
      }
    });
  });

  // =========================================================================
  // Error handling middleware
  // =========================================================================
  describe('error handling middleware', () => {
    it('should register error handler as the last middleware before static/SPA', async () => {
      sandbox
        .stub(appConfigModule, 'loadAppConfig')
        .resolves(createMockAppConfig());
      sandbox
        .stub(cmConfigModule, 'loadConfigurationManagerConfig')
        .returns(createMockCmConfig());
      sandbox.stub(messageBrokerModule, 'ensureMessageTopicsExist').resolves();
      sandbox.stub(oauthProviderModule, 'registerOAuthTokenService');

      const app = new Application();
      stubAllContainers(sandbox);
      await app.initialize();

      const expressApp = (app as any).app as express.Express;
      const stack = (expressApp as any)._router?.stack || [];

      // Error middleware layers have 4 parameters (err, req, res, next)
      // Express identifies them by arity
      const errorLayers = stack.filter(
        (layer: any) => layer.handle && layer.handle.length === 4,
      );
      expect(errorLayers.length).to.be.greaterThan(0);
    });
  });

  // =========================================================================
  // Full initialization order
  // =========================================================================
  describe('initialization order', () => {
    it('should initialize containers before configuring middleware and routes', async () => {
      const callOrder: string[] = [];

      sandbox
        .stub(appConfigModule, 'loadAppConfig')
        .resolves(createMockAppConfig());
      sandbox
        .stub(cmConfigModule, 'loadConfigurationManagerConfig')
        .returns(createMockCmConfig());
      sandbox.stub(messageBrokerModule, 'ensureMessageTopicsExist').resolves();
      sandbox.stub(oauthProviderModule, 'registerOAuthTokenService');

      const app = new Application();
      const { containers } = stubAllContainers(sandbox);

      // Track TokenManagerContainer init to verify order
      (TokenManagerContainer.initialize as sinon.SinonStub).callsFake(
        async () => {
          callOrder.push('tokenManagerInit');
          return containers['token'];
        },
      );

      await app.initialize();

      expect(callOrder).to.include('tokenManagerInit');
    });

    it('should set up Slack proxy before body-parsing middleware', async () => {
      sandbox
        .stub(appConfigModule, 'loadAppConfig')
        .resolves(createMockAppConfig());
      sandbox
        .stub(cmConfigModule, 'loadConfigurationManagerConfig')
        .returns(createMockCmConfig());
      sandbox.stub(messageBrokerModule, 'ensureMessageTopicsExist').resolves();
      sandbox.stub(oauthProviderModule, 'registerOAuthTokenService');

      const app = new Application();
      stubAllContainers(sandbox);
      await app.initialize();

      const expressApp = (app as any).app as express.Express;
      const stack = (expressApp as any)._router?.stack || [];
      const layerNames = stack.map((l: any) => l.name || 'anonymous');

      // Slack proxy should appear before jsonParser
      const slackIdx = stack.findIndex(
        (l: any) => l.regexp && l.regexp.test('/slack/events'),
      );
      const jsonIdx = layerNames.indexOf('jsonParser');

      expect(slackIdx).to.be.greaterThan(-1);
      expect(jsonIdx).to.be.greaterThan(-1);
      expect(slackIdx).to.be.lessThan(jsonIdx);
    });
  });

  // =========================================================================
  // GET /api/v1/health/live — liveness, no I/O, ahead of the rate limiter
  // =========================================================================
  describe('liveness route', () => {
    const servers: http.Server[] = [];

    afterEach(async () => {
      await Promise.all(
        servers.splice(0).map(
          (server) => new Promise<void>((resolve) => { server.closeAllConnections(); server.close(() => resolve()); }),
        ),
      );
    });

    async function serve(maxRequestsPerMinute: number, deepHandler: express.RequestHandler): Promise<string> {
      const config = createMockAppConfig();
      config.maxRequestsPerMinute = maxRequestsPerMinute;
      sandbox.stub(appConfigModule, 'loadAppConfig').resolves(config);
      sandbox.stub(cmConfigModule, 'loadConfigurationManagerConfig').returns(createMockCmConfig());
      sandbox.stub(messageBrokerModule, 'ensureMessageTopicsExist').resolves();
      sandbox.stub(oauthProviderModule, 'registerOAuthTokenService');
      stubAllContainers(sandbox);
      const deep = express.Router();
      deep.get('/', deepHandler);
      (healthRoutes.createHealthRouter as sinon.SinonStub).returns(deep);
      const application = new Application();
      await application.initialize();
      const expressApp = (application as unknown as { app: express.Express }).app;
      const server = http.createServer((req, res) => { expressApp(req, res); });
      servers.push(server);
      await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
      return `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
    }

    const hang: express.RequestHandler = () => {
      // The stores and the connector never answer: the deep check never ends.
    };

    it('answers while the stores and connector hang', async () => {
      const origin = await serve(1000, hang);

      // Control: the deep route is the one that waits.
      const deepStarted = Date.now();
      const deep = await fetch(`${origin}/api/v1/health`, { signal: AbortSignal.timeout(1500) }).then(
        () => 'answered',
        () => 'timed out',
      );
      expect(deep).to.equal('timed out');
      expect(Date.now() - deepStarted).to.be.at.least(1400);

      const started = Date.now();
      const res = await fetch(`${origin}/api/v1/health/live`, { signal: AbortSignal.timeout(5000) });
      expect(Date.now() - started).to.be.lessThan(1000);
      expect(res.status).to.equal(200);
      expect(await res.json()).to.deep.equal({ status: 'alive' });
    });

    it('is not rate limited', async () => {
      const origin = await serve(2, (_req, res) => { res.json({ status: 'healthy' }); });

      // Control: a limited route returns 429 once the limit is spent.
      const deepStatuses: number[] = [];
      for (let i = 0; i < 4; i++) deepStatuses.push((await fetch(`${origin}/api/v1/health`)).status);
      expect(deepStatuses).to.include(429);

      for (let i = 0; i < 10; i++) {
        const res = await fetch(`${origin}/api/v1/health/live`);
        expect(res.status, `request ${i + 1}`).to.equal(200);
        await res.text();
      }
    });

    it('renders the same answer to a caller that sends a token or none', async () => {
      const origin = await serve(1000, hang);
      for (const headers of [{}, { authorization: 'Bearer not-a-token' }] as Array<Record<string, string>>) {
        const res = await fetch(`${origin}/api/v1/health/live`, { headers });
        expect(res.status).to.equal(200);
        expect(res.headers.get('content-type')).to.match(/application\/json/);
        expect(await res.json()).to.deep.equal({ status: 'alive' });
      }
    });
  });
});
