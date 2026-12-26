import axios, { AxiosRequestConfig } from 'axios';
import type { RequestHandler } from 'express';
import { Logger } from '../../../libs/services/logger.service';
import type { AppConfig } from '../config/config';

export const HEALTH_READY_PATH = '/api/v1/health/ready';

// Each service is asked at once, so the answer takes about one of these: inside
// the 5 s Helm probe timeout with room for a busy event loop.
export const LOCAL_SERVICE_CHECK_TIMEOUT_MS = 2000;

// A normal start opens the gate in about a minute. Past this the pod is stuck,
// and the 503 access line is at debug, so the gate says so itself.
export const STILL_WAITING_FIRST_WARN_MS = 120_000;
export const STILL_WAITING_WARN_EVERY_MS = 300_000;

const logger = Logger.getInstance({ service: 'HealthStatus' });

/** A Python service that runs beside this process and that Node sends requests to. */
export interface LocalService {
  name: string;
  healthUrl: string;
}

const LOOPBACK_HOSTS = new Set(['localhost', '::1', '[::1]']);

/** Whether `base` names this host. A service elsewhere is shared, and is not this pod's to wait for. */
export function onThisHost(base: string): boolean {
  try {
    const name = new URL(base).hostname.toLowerCase();
    // `localhost.` is the fully qualified spelling of the same name; one trailing dot only.
    const host =
      name.endsWith('.') && !name.endsWith('..') ? name.slice(0, -1) : name;
    return LOOPBACK_HOSTS.has(host) || /^127\.\d+\.\d+\.\d+$/.test(host);
  } catch {
    return false;
  }
}

/**
 * The services readiness waits for: the ones Node proxies to (query, connector,
 * the Knowledge Hub read service when one is configured) and indexing, whose
 * start also means the process monitor saw the embedding service healthy.
 * Only those configured on this host count: a disabled service has no URL, and
 * one moved to its own pods is not on this host.
 */
export function localServices(
  config: Pick<
    AppConfig,
    'aiBackend' | 'connectorBackend' | 'indexingBackend' | 'khReadBackend'
  >,
): LocalService[] {
  const candidates: Array<[string, string | undefined]> = [
    ['query', config.aiBackend],
    ['connector', config.connectorBackend],
    ['indexing', config.indexingBackend],
    ['kh_read', config.khReadBackend],
  ];
  return candidates.flatMap(([name, base]) => {
    const trimmed = base?.trim() ?? '';
    if (trimmed === '' || !onThisHost(trimmed)) return [];
    return [{ name, healthUrl: `${trimmed.replace(/\/+$/, '')}/health` }];
  });
}

/** True when the service at `url` answered that it is up within `timeoutMs`. Never throws. */
export type ServiceProbe = (url: string, timeoutMs: number) => Promise<boolean>;

/**
 * The `status` values a service's /health answers with a 2xx. Every one of
 * query, connectors, indexing and Knowledge Hub read answers a failure with a
 * 5xx; the connectors service answers 200 `degraded` when an optional part is
 * down and it still serves, which the process monitor (`curl -f`) also counts
 * as up. Any other 2xx body is not one of these services answering.
 */
export const SERVING_STATUSES: readonly string[] = ['healthy', 'degraded'];

export const probeServiceHealth: ServiceProbe = async (url, timeoutMs) => {
  // No retry: the default instance retries a refused read with backoff, which
  // would hold the answer past the probe's timeout. The signal bounds a service
  // that takes the connection and never answers. Every target is one of this
  // install's own services (on this host for readiness, possibly elsewhere in
  // the cluster for the outage watcher), never reached through an egress proxy
  // the pod sets, and a redirect is not followed: only the service's own
  // /health answer counts.
  const config: AxiosRequestConfig & { 'axios-retry': { retries: number } } = {
    timeout: timeoutMs,
    signal: AbortSignal.timeout(timeoutMs),
    proxy: false,
    maxRedirects: 0,
    validateStatus: () => true,
    'axios-retry': { retries: 0 },
  };
  try {
    const response = await axios.get(url, config);
    const body: unknown = response.data;
    const status: unknown =
      typeof body === 'object' && body !== null
        ? (body as { status?: unknown }).status
        : undefined;
    return (
      response.status >= 200 &&
      response.status < 300 &&
      typeof status === 'string' &&
      SERVING_STATUSES.includes(status)
    );
  } catch {
    return false;
  }
};

export interface ReadinessAnswer {
  ready: boolean;
  /** The services that have not answered that they are up yet. */
  waitingFor: string[];
}

export interface ReadinessGate {
  check(): Promise<ReadinessAnswer>;
}

/**
 * A startup gate: the pod turns ready once each local service has answered
 * that it is up once since the gate was set up, and stays ready after that without
 * asking again. Checking continuously was rejected: a shared store or a busy
 * event loop slows every pod's services at the same moment, and readiness would
 * then take every pod out of the Service together, the UI and sign-in with them,
 * where today they keep serving. A service that dies later is restarted by the
 * process monitor; liveness and the deep /api/v1/health report the rest.
 */
export function createReadinessGate(
  services: readonly LocalService[],
  probe: ServiceProbe = probeServiceHealth,
  timeoutMs: number = LOCAL_SERVICE_CHECK_TIMEOUT_MS,
): ReadinessGate {
  const startedAt = performance.now();
  const waiting = new Map(services.map((service) => [service.name, service]));
  let round: Promise<ReadinessAnswer> | null = null;
  let lastWarnedAt: number | null = null;

  const answer = (): ReadinessAnswer => ({
    ready: waiting.size === 0,
    waitingFor: [...waiting.keys()],
  });

  const askWaiting = async (): Promise<ReadinessAnswer> => {
    await Promise.all(
      [...waiting.values()].map(async (service) => {
        const healthy = await Promise.resolve()
          .then(() => probe(service.healthUrl, timeoutMs))
          .catch(() => false);
        if (!healthy) return;
        waiting.delete(service.name);
        logger.info('health.ready.service_up', {
          service: service.name,
          waited_ms: Math.round(performance.now() - startedAt),
        });
      }),
    );
    const waited = performance.now() - startedAt;
    if (waiting.size === 0) {
      logger.info('health.ready.open', { waited_ms: Math.round(waited) });
    } else if (
      waited >= STILL_WAITING_FIRST_WARN_MS &&
      (lastWarnedAt === null ||
        waited - lastWarnedAt >= STILL_WAITING_WARN_EVERY_MS)
    ) {
      lastWarnedAt = waited;
      logger.warn('health.ready.still_waiting', {
        waiting_for: [...waiting.keys()].join(','),
        waited_ms: Math.round(waited),
      });
    }
    return answer();
  };

  return {
    check(): Promise<ReadinessAnswer> {
      if (waiting.size === 0) return Promise.resolve(answer());
      // Probes that overlap share one round rather than stacking calls on a slow service.
      round ??= askWaiting().finally(() => {
        round = null;
      });
      return round;
    },
  };
}

/** 200 once the gate is open; 503 with the services still awaited before. */
export function readinessHandler(gate: ReadinessGate): RequestHandler {
  return (_req, res, next) => {
    gate
      .check()
      .then(({ ready, waitingFor }) => {
        res.set('Cache-Control', 'no-store');
        if (ready) {
          res.status(200).json({ status: 'ready' });
        } else {
          res.status(503).json({ status: 'starting', waitingFor });
        }
      })
      .catch(next);
  };
}
