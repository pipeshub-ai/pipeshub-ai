import { Request, RequestHandler, Response, Router } from 'express';
import { serviceHealthChecks } from '../../agent-harness/ops/service-health-checks';
import { Container } from 'inversify';
import { readStoreEpoch } from '../../../libs/db/boot';
import { pgRuntime } from '../../../libs/db/uow';
import { MongoService } from '../../../libs/services/mongo.service';
import { defaultRedisMode } from '../../../libs/services/redis/connectionProviderFactory';
import { ICacheService } from '../../../libs/services/cache/cacheService.interface';
import { TokenEventProducer } from '../services/token-event.producer';
import { Logger } from '../../../libs/services/logger.service';
import { classifyError } from '../../../libs/utils/error-class';
import { OutageLevel } from '../../../libs/utils/outage-level';
import { detachedInterval } from '../../../libs/context/orgContext';
import { probeServiceHealth, SERVING_STATUSES } from './health-ready.route';
import { safeCause } from '../../../libs/errors/backend-error';
import { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import axios from 'axios';
import { AppConfig } from '../config/config';
import { ConfigService } from '../services/cm.service';
import {
  AgentHarnessHealth,
  agentHarnessHealth,
} from '../../agent-harness/config';
import { BuildInfo, getBuildInfo } from '../../../libs/utils/build-info.utils';
import { AuthMiddleware } from '../../../libs/middlewares/auth.middleware';
import { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import { requireScopes } from '../../../libs/middlewares/require-scopes.middleware';
import { OAuthScopeNames } from '../../../libs/enums/oauth-scopes.enum';
import { platformAdminCheck } from '../../../config';
import { buildProxyHeaders } from '../controllers/connector.controllers';
import {
  storageReplicaProblem,
  type StorageWarningAudience,
} from '../../storage/utils/replicas';
import { isUserOrgAdmin } from '../../user_management/services/user-admin.service';
import { updateChecker } from '../../../libs/utils/update-check.utils';
import {
  oneClickUpgrade,
  requestUpgrade,
} from '../../../libs/utils/update-helper.utils';
import {
  BadRequestError,
  ConflictError,
} from '../../../libs/errors/http.errors';
import { ValidationMiddleware } from '../../../libs/middlewares/validation.middleware';
import { requireSessionAuth } from '../../../libs/middlewares/require-session-auth.middleware';
import { z } from 'zod';

// "Upgrade now" names a release, nothing else; the handler then checks it is the one on offer.
const upgradeRequestSchema = z.object({
  body: z.object({ version: z.string().regex(/^\d+\.\d+\.\d+$/) }).strict(),
});
import {
  hardenedProfile,
  SecurityProfile,
  securityProfile,
} from '../../../libs/utils/security-profile';
import { precisionWaitWarningFromStore } from '../utils/precision-warning';
import { withDeadline } from '../../storage/utils/call-deadline';
import {
  makeOrgContext,
  runWithOrgContext,
} from '../../../libs/context/orgContext';

/** What the health page calls the session cache: PostgreSQL, this process's memory or the Redis server. */
function cacheDisplayName(redisMode: string): string {
  if (redisMode === 'postgres') return 'PostgreSQL cache';
  if (redisMode === 'inprocess') return 'In-process cache';
  if (redisMode === 'cluster') return 'Redis (Cluster)';
  if (redisMode === 'memorydb') return 'Redis (MemoryDB)';
  return 'Redis';
}

const STORAGE_WARNING_TIMEOUT_MS = 2000;

// Each store check on GET /. A Redis client keeps a command queued while it
// reconnects, so a stopped Redis would otherwise hold the answer for good.
// The deployment read plus one round of checks stays under the 5s Helm probe.
const STORE_CHECK_TIMEOUT_MS = 2000;

// GET / answers within this, inside the 5s Helm probe timeout. The connector
// probes get what the deployment read left of it, never less than the floor.
const RESPONSE_BUDGET_MS = 4500;
const MIN_CONNECTOR_PROBE_MS = 250;

// GET /services: each Python /health answers from memory, so a slow answer
// means that service's event loop is busy, not down. 3s marked busy services
// unhealthy under load. Kept under the 10s docker-compose healthcheck timeout,
// which calls this route; no Helm probe does (they call GET /).
const SERVICE_HEALTH_TIMEOUT_MS = 8000;

// The memory report reads every vector collection's configuration and Qdrant's
// own usage report, which took about 12s on a loaded instance. Not a probe target.
const VECTOR_MEMORY_TIMEOUT_MS = 20000;

// The graph and vector stores are probed through the connector service. When
// that service refuses the connection (it is still starting, or it is down) the
// store was never asked, so its state is unknown rather than unhealthy; the
// connector service itself is reported by GET /services.
const connectorRefused = (error: unknown): boolean =>
  (error as { code?: string } | null)?.code === 'ECONNREFUSED';

/** What a dependency probe's line says about an answer, or about no answer. */
const probeAnswer = (status: number): Record<string, unknown> =>
  status === 200 ? { status } : { status, error_class: classifyError(status) };
const probeFailure = (error: unknown): Record<string, unknown> =>
  connectorRefused(error)
    ? { reason: 'connector_refused' }
    : {
        reason:
          (error as { code?: string } | null)?.code === 'ECONNABORTED'
            ? 'timeout'
            : 'request_failed',
        error_class: classifyError(error),
        error,
      };

/** What a store check's line says when the check threw or did not answer in time. */
const storeFailure = (error: unknown): Record<string, unknown> => {
  const errorClass = classifyError(error);
  return {
    reason: errorClass === 'timeout' ? 'timeout' : 'check_failed',
    error_class: errorClass,
    error,
  };
};

/** The same for a store client that answers false instead of throwing. */
const storeAnswer = (healthy: boolean): Record<string, unknown> =>
  healthy ? {} : { reason: 'check_failed' };

/** What a service's line on GET /services says. Of an answer only its status and a fixed reason, never its body. */
const serviceProbeFields = (
  result: PromiseSettledResult<{ status: number; data?: unknown }>,
): Record<string, unknown> => {
  if (result.status === 'fulfilled') {
    const { status, data } = result.value;
    if (status !== 200) return probeAnswer(status);
    const said = (data as { status?: unknown } | null | undefined)?.status;
    if (said === 'healthy') return { status };
    return {
      status,
      reason: said === 'degraded' ? 'degraded' : 'unexpected_answer',
    };
  }
  const error: unknown = result.reason;
  // axios rejects an answer that is not a 2xx: the service did answer.
  const answered = (error as { response?: { status?: unknown } } | null)
    ?.response?.status;
  if (typeof answered === 'number') return probeAnswer(answered);
  // Not probeFailure's `connector_refused`: here the service itself was asked.
  return connectorRefused(error)
    ? { reason: 'connection_refused', error_class: classifyError(error) }
    : probeFailure(error);
};

const logger = Logger.getInstance({
  service: 'HealthStatus',
});

// The services the container's own health check requires. One down this long (as long as the container's start period,
// so a normal start never alerts) is one ERROR: its own outage lines are warnings, so nothing else would page.
const ALERTING_SERVICES = new Set([
  'query',
  'connector',
  'indexing',
  'docling',
]);
const SERVICE_DOWN_ALERT_MS = 5 * 60_000;

/** One ERROR per outage of an alerting service, once it has stayed down `SERVICE_DOWN_ALERT_MS`. */
const downAlerter = () => {
  const outages = new Map<string, OutageLevel>();
  return (services: Record<string, string>): void => {
    for (const [service, state] of Object.entries(services)) {
      if (!ALERTING_SERVICES.has(service)) continue;
      let outage = outages.get(service);
      if (!outage) {
        outage = new OutageLevel(SERVICE_DOWN_ALERT_MS, { seesRecovery: true });
        outages.set(service, outage);
      }
      if (state === 'healthy') outage.recovered();
      else if (outage.failed() === 'error') {
        logger.error('health.service.down', {
          service,
          state,
          down_s: Math.round(outage.downMs() / 1000),
        });
      }
    }
  };
};

// How often the Node process asks the alerting services for their health itself: no probe is relied on to call a route
// (Helm probes other paths, and the dashboard asks only while a tab is open).
export const SERVICE_WATCH_INTERVAL_MS = 30_000;

/** Probes query, connector, indexing and docling every `intervalMs`, and writes one ERROR per outage that lasts
 * `SERVICE_DOWN_ALERT_MS`. The timer does not keep the process alive; stop it with `clearInterval`. */
export function watchServiceOutages(
  appConfig: AppConfig,
  intervalMs = SERVICE_WATCH_INTERVAL_MS,
): NodeJS.Timeout {
  const note = downAlerter();
  const doclingBackend = process.env.DOCLING_BACKEND;
  const urls: Record<string, string> = {
    query: `${appConfig.aiBackend}/health`,
    connector: `${appConfig.connectorBackend}/health`,
    indexing: `${appConfig.indexingBackend}/health`,
    docling: `${doclingBackend !== undefined && doclingBackend !== '' ? doclingBackend : 'http://localhost:8081'}/health`,
  };
  let running = false;
  return detachedInterval(
    () => {
      if (running) return; // a probe slower than the interval: never two at once
      running = true;
      void Promise.all(
        Object.entries(urls).map(async ([service, url]) => {
          // Readiness's probe: no proxy, no redirect, no retry, and serving includes a connector service answering 200
          // `degraded` while it syncs.
          const serving = await probeServiceHealth(
            url,
            SERVICE_HEALTH_TIMEOUT_MS,
          );
          return [service, serving ? 'healthy' : 'unhealthy'] as const;
        }),
      )
        .then((states) => {
          note(Object.fromEntries(states));
        })
        .finally(() => {
          running = false;
        });
    },
    intervalMs,
    { name: 'service-outage-watch' },
  );
}

type CheckState = 'healthy' | 'unhealthy' | 'unknown';

/**
 * One line when a dependency's state changes: WARN when it turns unhealthy or unknown, INFO when it
 * recovers, DEBUG while a probe finds what the last one found. The first probe of a healthy
 * dependency is DEBUG too. Probes run every few seconds, so a line per probe would flood the log.
 */
const stateLogger = () => {
  const last = new Map<string, CheckState>();
  return (
    check: string,
    state: CheckState,
    fields: Record<string, unknown> = {},
  ): void => {
    const before = last.get(check);
    last.set(check, state);
    const unchanged =
      state === before || (before === undefined && state === 'healthy');
    const level = unchanged ? 'debug' : state === 'healthy' ? 'info' : 'warn';
    logger[level]('health.check.changed', {
      check,
      state,
      previous: before ?? 'none',
      ...fields,
    });
  };
};

const TYPES = {
  MongoService: 'MongoService',
  RedisService: 'RedisService',
  TokenEventProducer: 'KafkaService',
  KeyValueStoreService: 'KeyValueStoreService',
};

export interface HealthStatus {
  status: 'healthy' | 'unhealthy';
  timestamp: string;
  services: Record<string, string>;
  serviceNames: Record<string, string>;
  /** Reported, never counted in `status`: the rest of PipesHub serves while the harness is unavailable. */
  agentHarness: AgentHarnessHealth;
  deployment: {
    kvStoreType: string;
    messageBrokerType: string;
    graphDbType: string;
    vectorDbType: string;
    // The cache mode this process runs (defaultRedisMode): REDIS_MODE, else
    // `postgres` when KV_STORE_TYPE and MESSAGE_BROKER are both postgres.
    // Read from the process env, not the KV deployment config.
    redisMode: string;
    // PIPESHUB_HARDENED as this process reads it: `compatibility` keeps the defaults of a release before it.
    securityProfile: SecurityProfile;
  };
  build: BuildInfo;
  // Configuration that works but loses data or misbehaves; status stays healthy.
  warnings?: string[];
}

/**
 * What an unauthenticated caller learns (R41OPS-FU-8, ADR-WEB-01 D8): whether
 * the app is healthy and whether durable runs are ready, which probes and lanes
 * wait on. The stores, their modes, the build and the warnings are for an admin.
 */
export interface PublicHealthStatus {
  status: HealthStatus['status'];
  agentHarness: {
    status: AgentHarnessHealth['status'];
    capabilities?: 'settled' | 'settling';
  };
}

export function publicHealth(health: HealthStatus): PublicHealthStatus {
  const harness = health.agentHarness;
  return {
    status: health.status,
    agentHarness:
      harness.status === 'available' && harness.capabilities !== undefined
        ? { status: harness.status, capabilities: harness.capabilities }
        : { status: harness.status },
  };
}

/** The product's own services, by the names every installer and healthcheck reads; nothing a check adds. */
export const PUBLIC_SERVICE_NAMES = [
  'query',
  'connector',
  'indexing',
  'docling',
  'embedding',
  'parsing',
  'extraction',
] as const;

export function publicServicesHealth(body: {
  status: string;
  services: Record<string, string>;
}): { status: string; services: Record<string, string> } {
  const services: Record<string, string> = {};
  for (const name of PUBLIC_SERVICE_NAMES) {
    if (body.services[name] !== undefined) services[name] = body.services[name];
  }
  return { status: body.status, services };
}

const HEALTH_DETAIL = 'healthDetail';
/** Who the storage warning may speak to: set by `healthAudience`, read when the report is built. */
const HEALTH_STORAGE_AUDIENCE = 'healthStorageAudience';

const passes = (
  handler: RequestHandler,
  req: Request,
  res: Response,
): Promise<boolean> =>
  new Promise((resolve) => {
    try {
      const result = handler(req, res, (error?: unknown) => resolve(!error));
      void Promise.resolve(result).catch(() => resolve(false));
    } catch {
      resolve(false);
    }
  });

/**
 * Marks the request for the full report when it carries an org admin's token, and says who the storage warning may
 * speak to: an instance admin (`platformAdmin`, the check the instance-wide routes use) hears about the whole
 * install, any other org admin about their own org only, everyone else not at all.
 * Never refuses: a probe sends no token, and a token that does not pass gets the public answer, as a caller with
 * none does. On the compatibility profile (ADR-OPS-07) every caller gets the full report, as a release without
 * ADR-WEB-01 D8 answered, so a monitor that parses it keeps working; a token still says who is asking, but an
 * anonymous caller there is told nothing about an org.
 */
export function healthAudience(
  authMiddleware: AuthMiddleware,
  isAdmin: (userId: string, orgId: string) => Promise<boolean> = isUserOrgAdmin,
  env: NodeJS.ProcessEnv = process.env,
  platformAdmin: RequestHandler = platformAdminCheck as RequestHandler,
): RequestHandler {
  const authenticate = authMiddleware.authenticate.bind(
    authMiddleware,
  ) as RequestHandler;
  const configRead = requireScopes(
    OAuthScopeNames.CONFIG_READ,
  ) as RequestHandler;
  return async (req, res, next) => {
    const hardened = hardenedProfile(env);
    res.locals[HEALTH_DETAIL] = !hardened;
    res.locals[HEALTH_STORAGE_AUDIENCE] = {
      scope: 'anonymous',
    } satisfies StorageWarningAudience;
    if (req.headers.authorization) {
      try {
        if (
          (await passes(authenticate, req, res)) &&
          (await passes(configRead, req, res))
        ) {
          const user = (req as AuthenticatedUserRequest).user;
          // ids from the verified token payload, which are strings
          const caller: unknown = user?.userId;
          const org: unknown = user?.orgId;
          if (
            typeof caller === 'string' &&
            caller &&
            typeof org === 'string' &&
            org
          ) {
            // The admin lookups read the org's records, which are bound to an org context. The context the auth
            // middleware binds covers only its own `next`, not this function after the await, so bind the token's org.
            const audience = await runWithOrgContext(
              makeOrgContext({
                orgId: org,
                userId: caller,
                kind: 'user',
                source: 'jwt',
              }),
              async (): Promise<StorageWarningAudience | null> => {
                if (!(await isAdmin(caller, org))) return null;
                return (await passes(platformAdmin, req, res))
                  ? { scope: 'install' }
                  : { scope: 'org', orgId: org };
              },
            );
            if (audience) {
              res.locals[HEALTH_DETAIL] = true;
              res.locals[HEALTH_STORAGE_AUDIENCE] = audience;
            }
          }
        }
      } catch (error) {
        logger.debug('health detail not granted', {
          error: error instanceof Error ? error.message : String(error),
        });
      }
    }
    next();
  };
}

const storageAudience = (res: Response): StorageWarningAudience => {
  const response: { locals?: Record<string, unknown> } = res;
  const audience = response.locals?.[HEALTH_STORAGE_AUDIENCE] as
    StorageWarningAudience | undefined;
  return audience ?? { scope: 'anonymous' };
};

const wantsDetail = (res: Response): boolean => {
  // A hand-built response (an internal caller, a test) may come without locals.
  const response: { locals?: Record<string, unknown> } = res;
  return response.locals?.[HEALTH_DETAIL] === true;
};

export function createHealthRouter(
  container: Container,
  configurationManagerContainer: Container,
): Router {
  const router = Router();
  const redis = container.get<ICacheService>(TYPES.RedisService);
  const tokenEventProducer = container.get<TokenEventProducer>(
    TYPES.TokenEventProducer,
  );
  // Not bound when the document store is PostgreSQL.
  const mongooseService = container.isBound(TYPES.MongoService)
    ? container.get<MongoService>(TYPES.MongoService)
    : null;
  const keyValueStoreService =
    configurationManagerContainer.get<KeyValueStoreService>(
      TYPES.KeyValueStoreService,
    );

  const appConfig = container.get<AppConfig>('AppConfig');
  const authMiddleware = container.get<AuthMiddleware>('AuthMiddleware');
  const configService = ConfigService.getInstance();
  // Resolved here, at startup: from source it shells out to git once.
  const build = getBuildInfo();
  const noteCheck = stateLogger();
  // Warning sources whose last read failed: probes call this route every few seconds, so warn once, then debug.
  const failingWarningSources = new Set<string>();

  async function getDeploymentConfig() {
    let readFailed = false;
    try {
      const fresh = await withDeadline(
        configService.readDeploymentConfig(),
        STORE_CHECK_TIMEOUT_MS,
        'deployment config',
      );
      if (fresh && Object.keys(fresh).length > 0) {
        return {
          dataStoreType: fresh.dataStoreType || undefined,
          messageBrokerType:
            fresh.messageBrokerType || appConfig.deployment.messageBrokerType,
          kvStoreType: fresh.kvStoreType || appConfig.deployment.kvStoreType,
          vectorDbType: fresh.vectorDbType || undefined,
          readFailed,
        };
      }
    } catch (error) {
      // Answered from the boot config: degraded, not down.
      logger.warn('Failed to refresh deployment config', {
        error: safeCause(error),
      });
      readFailed = true;
    }
    return {
      dataStoreType: undefined as string | undefined,
      messageBrokerType: appConfig.deployment.messageBrokerType,
      kvStoreType: appConfig.deployment.kvStoreType,
      vectorDbType: undefined as string | undefined,
      readFailed,
    };
  }

  const audience = healthAudience(authMiddleware);

  // Whether a newer release is out, for the admin's update notice. Asks GitHub at most once a day; UPDATE_CHECK=off stops it.
  router.get(
    '/updates',
    authMiddleware.authenticate.bind(authMiddleware),
    requireScopes(OAuthScopeNames.CONFIG_READ),
    platformAdminCheck,
    async (_req, res, next) => {
      try {
        res.set('Cache-Control', 'no-store');
        const status = await updateChecker.status(build.version);
        const oneClick = status.enabled
          ? await oneClickUpgrade()
          : { available: false, requested: false, report: null };
        res.status(200).json({ ...status, oneClick });
      } catch (error) {
        next(error);
      }
    },
  );

  // "Upgrade now": leaves the release for the host helper (scripts/pipeshub-updater.sh), which checks it again and
  // runs ./install.sh --upgrade. Only the release the notice offers is accepted.
  router.post(
    '/updates/upgrade',
    authMiddleware.authenticate.bind(authMiddleware),
    // It runs install.sh on the host: a signed-in admin only, never a token.
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    platformAdminCheck,
    ValidationMiddleware.validate(upgradeRequestSchema),
    async (req, res, next) => {
      try {
        const body: unknown = req.body;
        const version =
          body !== null &&
          typeof body === 'object' &&
          'version' in body &&
          typeof body.version === 'string'
            ? body.version
            : '';
        const status = await updateChecker.status(build.version);
        if (!status.updateAvailable || status.latest?.version !== version) {
          throw new BadRequestError(
            'Only the release the update notice offers can be installed.',
          );
        }
        const oneClick = await oneClickUpgrade();
        if (!oneClick.available) {
          throw new ConflictError(
            'One-click upgrades are not set up on this install. Run the upgrade command instead.',
          );
        }
        if (oneClick.requested || oneClick.report?.state === 'running') {
          throw new ConflictError('An upgrade is already under way.');
        }
        // Another admin's request landed between the check above and this exclusive create.
        try {
          await requestUpgrade(version);
        } catch (error) {
          if ((error as NodeJS.ErrnoException).code === 'EEXIST') {
            throw new ConflictError('An upgrade is already under way.');
          }
          throw error;
        }
        res.status(202).json({ requested: version });
      } catch (error) {
        next(error);
      }
    },
  );

  router.get('/', audience, async (_req, res, next) => {
    try {
      const respondBy = performance.now() + RESPONSE_BUDGET_MS;
      const connectorProbeTimeout = (): number =>
        Math.min(
          5000,
          Math.max(MIN_CONNECTOR_PROBE_MS, respondBy - performance.now()),
        );
      const deployment = await getDeploymentConfig();
      const services: Record<string, string> = {
        redis: 'unknown',
        messageBroker: 'unknown',
        mongodb: 'unknown',
        graphDb: 'unknown',
        vectorDb: 'unknown',
      };

      const brokerName =
        deployment.messageBrokerType === 'redis'
          ? 'Redis Streams'
          : deployment.messageBrokerType === 'postgres'
            ? 'PostgreSQL queue'
            : 'Kafka';
      const graphDbName =
        deployment.dataStoreType === 'arangodb'
          ? 'ArangoDB'
          : deployment.dataStoreType === 'postgres'
            ? 'PostgreSQL'
            : 'Neo4j';
      const vectorDbNames: Record<string, string> = {
        qdrant: 'Qdrant',
        opensearch: 'OpenSearch',
        redis: 'Redis',
        pgvector: 'pgvector',
      };
      const vectorDbName =
        vectorDbNames[deployment.vectorDbType || ''] || 'VectorDB';

      // One value for the row name and the published mode the page draws its logo from.
      const redisMode = defaultRedisMode().toLowerCase();
      const redisDisplayName = cacheDisplayName(redisMode);

      const serviceNames: Record<string, string> = {
        redis: redisDisplayName,
        messageBroker: brokerName,
        mongodb: 'MongoDB',
        graphDb: graphDbName,
        vectorDb: vectorDbName,
      };

      // When KV store uses etcd, add it as a separate service
      if (deployment.kvStoreType === 'etcd') {
        services.KVStoreservice = 'unknown';
        serviceNames.KVStoreservice = 'etcd';
      }

      const within = <T>(call: Promise<T>, label: string): Promise<T> =>
        withDeadline(call, STORE_CHECK_TIMEOUT_MS, label);

      // Each check records its service's state and answers whether it is healthy.
      const checkRedis = async (): Promise<boolean> => {
        try {
          await within(redis.get('health-check'), 'redis');
          services.redis = 'healthy';
          noteCheck('redis', 'healthy');
          return true;
        } catch (error) {
          services.redis = 'unhealthy';
          noteCheck('redis', 'unhealthy', storeFailure(error));
          return false;
        }
      };

      const checkBroker = async (): Promise<boolean> => {
        try {
          // The producers answer false, not an error, when the broker is down.
          const isBrokerHealthy = await within(
            tokenEventProducer.healthCheck(),
            'message broker',
          );
          const state: CheckState = isBrokerHealthy ? 'healthy' : 'unhealthy';
          services.messageBroker = state;
          noteCheck('message_broker', state, storeAnswer(isBrokerHealthy));
          return isBrokerHealthy;
        } catch (error) {
          services.messageBroker = 'unhealthy';
          noteCheck('message_broker', 'unhealthy', storeFailure(error));
          return false;
        }
      };

      const checkDocumentStore = async (): Promise<boolean> => {
        if (mongooseService) {
          try {
            const isMongoHealthy = await within(
              mongooseService.healthCheck(),
              'mongodb',
            );
            const state: CheckState = isMongoHealthy ? 'healthy' : 'unhealthy';
            services.mongodb = state;
            noteCheck('mongodb', state, storeAnswer(isMongoHealthy));
            return isMongoHealthy;
          } catch (error) {
            services.mongodb = 'unhealthy';
            noteCheck('mongodb', 'unhealthy', storeFailure(error));
            return false;
          }
        }
        delete services.mongodb;
        delete serviceNames.mongodb;
        // The document store is PostgreSQL: report it in the place MongoDB would have been.
        serviceNames.postgres = 'PostgreSQL';
        try {
          await within(readStoreEpoch(pgRuntime()), 'postgres');
          services.postgres = 'healthy';
          noteCheck('postgres', 'healthy');
          return true;
        } catch (error) {
          services.postgres = 'unhealthy';
          noteCheck('postgres', 'unhealthy', storeFailure(error));
          return false;
        }
      };

      // KV Store — only check separately when using etcd
      const checkKVStore = async (): Promise<boolean> => {
        if (deployment.kvStoreType !== 'etcd') return true;
        try {
          const isKVServiceHealthy = await within(
            keyValueStoreService.healthCheck(),
            'kv store',
          );
          const state: CheckState = isKVServiceHealthy
            ? 'healthy'
            : 'unhealthy';
          services.KVStoreservice = state;
          noteCheck('kv_store', state, storeAnswer(isKVServiceHealthy));
          return isKVServiceHealthy;
        } catch (error) {
          services.KVStoreservice = 'unhealthy';
          noteCheck('kv_store', 'unhealthy', storeFailure(error));
          return false;
        }
      };

      // Graph DB — check the one actually deployed
      const checkGraphDb = async (): Promise<boolean> => {
        // A failed read never probed the store: unknown, not "not written yet".
        if (deployment.readFailed) {
          services.graphDb = 'unknown';
          return false;
        }
        if (!deployment.dataStoreType) {
          // Python backend hasn't written dataStoreType to KV store yet
          services.graphDb = 'pending';
          logger.debug(
            'dataStoreType not yet available in deployment config — Python backend may not have started',
          );
          return true;
        }
        if (
          deployment.dataStoreType !== 'neo4j' &&
          deployment.dataStoreType !== 'arangodb' &&
          deployment.dataStoreType !== 'postgres'
        ) {
          return true;
        }
        try {
          // Delegate to the Python connector service which probes the graph DB
          // using the same driver the application uses (Bolt for Neo4j,
          // python-arango for ArangoDB, the graph provider for PostgreSQL). This avoids the Node.js layer having
          // to manage DB credentials or knowing which HTTP ports to probe —
          // both of which break for managed cloud deployments (e.g. Neo4j Aura
          // doesn't expose the HTTP discovery ports 7474/7473).
          // At most 5s, and only what is left of the route's window: Helm
          // startup, readiness, and liveness probes call this route with
          // timeoutSeconds 5; a longer wait fails the probe and restarts the pod.
          const graphDbResp = await axios.get(
            `${appConfig.connectorBackend}/health/graph-db`,
            { timeout: connectorProbeTimeout(), validateStatus: () => true },
          );
          const state: CheckState =
            graphDbResp.status === 200 ? 'healthy' : 'unhealthy';
          services.graphDb = state;
          noteCheck('graph_db', state, probeAnswer(graphDbResp.status));
          return state === 'healthy';
        } catch (error: unknown) {
          const state: CheckState = connectorRefused(error)
            ? 'unknown'
            : 'unhealthy';
          services.graphDb = state;
          noteCheck('graph_db', state, probeFailure(error));
          return false;
        }
      };

      // Vector DB — delegate to the Python connector service which knows the
      // configured provider (Qdrant, OpenSearch, or Redis) via VECTOR_DB_TYPE.
      const checkVectorDb = async (): Promise<boolean> => {
        if (deployment.readFailed) {
          services.vectorDb = 'unknown';
          return false;
        }
        if (!deployment.vectorDbType) {
          services.vectorDb = 'pending';
          logger.debug(
            'vectorDbType not yet available in deployment config — Python backend may not have started',
          );
          return true;
        }
        try {
          const vectorDbResp = await axios.get(
            `${appConfig.connectorBackend}/health/vector-db`,
            { timeout: connectorProbeTimeout(), validateStatus: () => true },
          );
          const state: CheckState =
            vectorDbResp.status === 200 ? 'healthy' : 'unhealthy';
          services.vectorDb = state;
          noteCheck('vector_db', state, probeAnswer(vectorDbResp.status));
          return state === 'healthy';
        } catch (error) {
          const state: CheckState = connectorRefused(error)
            ? 'unknown'
            : 'unhealthy';
          services.vectorDb = state;
          noteCheck('vector_db', state, probeFailure(error));
          return false;
        }
      };

      // Warnings only: a stalled store must not hold the health answer.
      const warningWithin = async (
        read: Promise<string | null>,
        what: string,
      ): Promise<string | null> => {
        let timer: NodeJS.Timeout | undefined;
        try {
          return await Promise.race([
            read.then((warning) => {
              // Only a read that answered clears the failing state; a stall says nothing.
              failingWarningSources.delete(what);
              return warning;
            }),
            new Promise<null>((resolve) => {
              timer = setTimeout(() => {
                resolve(null);
              }, STORAGE_WARNING_TIMEOUT_MS);
            }),
          ]);
        } catch (error) {
          const level = failingWarningSources.has(what) ? 'debug' : 'warn';
          failingWarningSources.add(what);
          logger[level]('Could not read a health warning source', {
            source: what,
            error,
          });
          return null;
        } finally {
          clearTimeout(timer);
        }
      };

      // Run together: one stalled store costs its own deadline, not the sum of all of them.
      const [healthy, readWarnings] = await Promise.all([
        Promise.all([
          checkRedis(),
          checkBroker(),
          checkDocumentStore(),
          checkKVStore(),
          checkGraphDb(),
          checkVectorDb(),
        ]),
        Promise.all([
          // Only the full report carries warnings: a probe or an anonymous caller costs no storage read.
          wantsDetail(res)
            ? warningWithin(
                storageReplicaProblem(
                  keyValueStoreService,
                  process.env,
                  storageAudience(res),
                ),
                'the storage configuration',
              )
            : Promise.resolve(null),
          warningWithin(
            precisionWaitWarningFromStore(keyValueStoreService),
            'the weight-precision state',
          ),
        ]),
      ]);
      const overallHealthy = healthy.every(Boolean);
      const warnings = readWarnings.filter(
        (warning): warning is string => warning !== null,
      );

      const health: HealthStatus = {
        status: overallHealthy ? 'healthy' : 'unhealthy',
        timestamp: new Date().toISOString(),
        services,
        serviceNames,
        agentHarness: agentHarnessHealth(),
        deployment: {
          kvStoreType: deployment.kvStoreType,
          messageBrokerType: deployment.messageBrokerType,
          graphDbType: deployment.dataStoreType || 'pending',
          vectorDbType: deployment.vectorDbType || 'pending',
          redisMode,
          securityProfile: securityProfile(),
        },
        build,
        ...(warnings.length > 0 ? { warnings } : {}),
      };

      res.status(200).json(wantsDetail(res) ? health : publicHealth(health));
    } catch (exception: unknown) {
      // The error middleware logs it once and answers 500.
      next(exception);
    }
  });

  // Combined services health check (Python query + connector + indexing + docling + embedding,
  // plus parsing + extraction when USE_PARSING_SERVICE=true)
  router.get('/services', audience, async (_req, res, _next) => {
    try {
      const aiHealthUrl = `${appConfig.aiBackend}/health`;
      const connectorHealthUrl = `${appConfig.connectorBackend}/health`;
      const indexingHealthUrl = `${appConfig.indexingBackend}/health`;
      const doclingBackend =
        process.env.DOCLING_BACKEND || 'http://localhost:8081';
      const doclingHealthUrl = `${doclingBackend}/health`;
      const embeddingBackend = (
        process.env.EMBEDDING_SERVER_URL || 'http://localhost:8002'
      ).replace(/\/v1\/?$/, '');
      const embeddingHealthUrl = `${embeddingBackend}/health`;
      const parsingServicesEnabled =
        (process.env.USE_PARSING_SERVICE || '').toLowerCase() === 'true';
      const parsingBackend =
        process.env.PARSING_SERVICE_URL || 'http://localhost:8092';
      const extractionBackend =
        process.env.EXTRACTION_SERVICE_URL || 'http://localhost:8093';

      const probe = { timeout: SERVICE_HEALTH_TIMEOUT_MS };
      const baseSettled = Promise.allSettled([
        axios.get(aiHealthUrl, probe),
        axios.get(connectorHealthUrl, probe),
        axios.get(indexingHealthUrl, probe),
        axios.get(doclingHealthUrl, probe),
        axios.get(embeddingHealthUrl, probe),
      ]);
      const parsingSettled = parsingServicesEnabled
        ? Promise.allSettled([
            axios.get(`${parsingBackend}/health`, probe),
            axios.get(`${extractionBackend}/health`, probe),
          ])
        : null;

      const [aiResp, connectorResp, indexingResp, doclingResp, embeddingResp] =
        await baseSettled;

      const isServiceHealthy = (
        res: PromiseSettledResult<any>,
        upStatuses: readonly string[] = ['healthy'],
      ) =>
        res.status === 'fulfilled' &&
        res.value.status === 200 &&
        upStatuses.some((up) => up === res.value.data?.status);

      const aiOk = isServiceHealthy(aiResp);
      // It answers 200 `degraded` while an optional part is down or syncs resume, and still serves.
      const connectorOk = isServiceHealthy(connectorResp, SERVING_STATUSES);
      const indexingOk = isServiceHealthy(indexingResp);
      const doclingOk = isServiceHealthy(doclingResp);
      const embeddingOk = isServiceHealthy(embeddingResp);

      // The two services whose failure makes this answer unhealthy: the log says which one, and why.
      noteCheck(
        'query',
        aiOk ? 'healthy' : 'unhealthy',
        serviceProbeFields(aiResp),
      );
      noteCheck(
        'connector',
        connectorOk ? 'healthy' : 'unhealthy',
        serviceProbeFields(connectorResp),
      );

      // Only critical added checks: the rest are an admin's, at GET /services/extra.
      const extra = serviceHealthChecks()
        .filter((check) => check.critical)
        .map((check) => ({
          check,
          view: check.view(),
        }));
      // Critical services: query + connector (required for core functionality), and any critical added check
      const overallHealthy =
        aiOk &&
        connectorOk &&
        extra.every(
          ({ check, view }) => !check.critical || view.status === 'ok',
        );

      const services: Record<string, string> = {
        query: aiOk ? 'healthy' : 'unhealthy',
        connector: connectorOk ? 'healthy' : 'unhealthy',
        indexing: indexingOk ? 'healthy' : 'unhealthy',
        docling: doclingOk ? 'healthy' : 'unhealthy',
        embedding: embeddingOk ? 'healthy' : 'unhealthy',
      };
      if (parsingSettled) {
        const [parsingResp, extractionResp] = await parsingSettled;
        services.parsing = isServiceHealthy(parsingResp)
          ? 'healthy'
          : 'unhealthy';
        services.extraction = isServiceHealthy(extractionResp)
          ? 'healthy'
          : 'unhealthy';
      }

      const details: Record<string, string> = {};
      for (const { check, view } of extra) {
        services[check.name] = view.status === 'ok' ? 'healthy' : 'unhealthy';
        if (view.detail !== undefined) details[check.name] = view.detail;
      }
      const report = {
        status: overallHealthy ? 'healthy' : 'unhealthy',
        timestamp: new Date().toISOString(),
        services,
        ...(Object.keys(details).length > 0 ? { details } : {}),
      };
      res
        .status(200)
        .json(wantsDetail(res) ? report : publicServicesHealth(report));
    } catch (error: unknown) {
      logger.error('Combined services health check failed', { error });
      const services: Record<string, string> = {
        query: 'unknown',
        connector: 'unknown',
        indexing: 'unknown',
        docling: 'unknown',
        embedding: 'unknown',
      };
      if ((process.env.USE_PARSING_SERVICE || '').toLowerCase() === 'true') {
        services.parsing = 'unknown';
        services.extraction = 'unknown';
      }
      const report = {
        status: 'unhealthy',
        timestamp: new Date().toISOString(),
        services,
      };
      res
        .status(200)
        .json(wantsDetail(res) ? report : publicServicesHealth(report));
    }
  });

  // Added checks that are not critical, for an admin on the Services page. Kept
  // out of GET /services, which probes, installers and the app's health gates
  // read, so one of these never blocks or warns anyone else.
  router.get(
    '/services/extra',
    authMiddleware.authenticate.bind(authMiddleware),
    requireScopes(OAuthScopeNames.CONFIG_READ),
    platformAdminCheck,
    (_req, res) => {
      const services: Record<string, string> = {};
      const details: Record<string, string> = {};
      const reasons: Record<string, string> = {};
      for (const check of serviceHealthChecks()) {
        if (check.critical) continue;
        const view = check.view();
        services[check.name] = view.status === 'ok' ? 'healthy' : 'unhealthy';
        if (view.detail !== undefined) details[check.name] = view.detail;
        if (view.reason !== undefined) reasons[check.name] = view.reason;
      }
      res.setHeader('Cache-Control', 'no-store');
      res.status(200).json({
        services,
        ...(Object.keys(details).length > 0 ? { details } : {}),
        ...(Object.keys(reasons).length > 0 ? { reasons } : {}),
      });
    },
  );

  // Whether the vector database has the memory to keep search fast. Kept off
  // GET / because that route is the Helm probe target (5s timeout) and this one
  // reads every collection's configuration. Its sizes and vector count cover the
  // whole instance, so only an instance admin may read it (platformAdminCheck).
  // Advisory: it never changes any service's status.
  router.get(
    '/vector-db/memory',
    authMiddleware.authenticate.bind(authMiddleware),
    requireScopes(OAuthScopeNames.CONFIG_READ),
    platformAdminCheck,
    async (req: AuthenticatedUserRequest, res) => {
      try {
        const resp = await axios.get(
          `${appConfig.connectorBackend}/health/vector-db/memory`,
          {
            headers: buildProxyHeaders(req),
            timeout: VECTOR_MEMORY_TIMEOUT_MS,
            validateStatus: () => true,
          },
        );
        const data: unknown = resp.data;
        if (resp.status === 200 && typeof data === 'object' && data !== null) {
          res.status(200).json(data);
          return;
        }
        logger.warn('vector-db memory report returned non-200', {
          status: resp.status,
        });
      } catch (error: unknown) {
        logger.warn('vector-db memory report failed', { error });
      }
      res.status(502).json({ status: 'unknown' });
    },
  );

  return router;
}
