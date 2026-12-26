import * as http from 'http';
import { performance, type EventLoopUtilization } from 'perf_hooks';

export const EVENT_LOOP_UTILIZATION_METRIC =
  'pipeshub_nodejs_event_loop_utilization';

export interface ProcessMetricsRegistry {
  readonly contentType: string;
  metrics(): Promise<string>;
}

/**
 * The process's own saturation, for a scraper and the autoscaler (PERF-E).
 * Node serves the API on one thread, so pod CPU against a multi-core request
 * never shows it full; the share of time its event loop was busy does. Kept
 * out of the usage-data registry: an autoscaling signal must not depend on
 * the usage-data switch, and carries no org or user labels.
 */
/** `measure` reads the loop's cumulative idle and active time; tests pass their own so they do not depend on the
 * rest of the process keeping the shared loop quiet. */
export function createProcessMetricsRegistry(
  measure: () => EventLoopUtilization = () =>
    performance.eventLoopUtilization(),
): ProcessMetricsRegistry {
  let last: EventLoopUtilization = measure();
  // One gauge in Prometheus' text format, written here: prom-client belongs to an optional plug-in, and a build
  // without it drops the package while this endpoint must stay.
  return {
    contentType: 'text/plain; version=0.0.4; charset=utf-8',
    metrics() {
      const now = measure();
      const active = now.active - last.active;
      const total = active + (now.idle - last.idle);
      last = now;
      const lines = [
        `# HELP ${EVENT_LOOP_UTILIZATION_METRIC} Share of wall time the event loop was busy since the previous scrape (0 to 1)`,
        `# TYPE ${EVENT_LOOP_UTILIZATION_METRIC} gauge`,
        `${EVENT_LOOP_UTILIZATION_METRIC} ${String(total > 0 ? active / total : 0)}`,
        '',
      ];
      return Promise.resolve(lines.join('\n'));
    },
  };
}

/** `GET /metrics` in Prometheus' text format; nothing else is served. */
export function createProcessMetricsServer(
  registry: ProcessMetricsRegistry = createProcessMetricsRegistry(),
): http.Server {
  return http.createServer((req, res) => {
    if (req.method !== 'GET' || req.url?.split('?')[0] !== '/metrics') {
      res.writeHead(404).end();
      return;
    }
    registry.metrics().then(
      (body) => {
        res.writeHead(200, { 'Content-Type': registry.contentType }).end(body);
      },
      () => {
        res.writeHead(500).end();
      },
    );
  });
}
