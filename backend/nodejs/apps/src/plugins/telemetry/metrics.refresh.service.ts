import { getOrgMetricsJobRepository } from '../../libs/repositories/org-metrics-job';
import { setOrgsTotal, setOrgAuthMethods } from './modules/org-metrics';
import { setOrgUsers } from './modules/user-metrics';
import { normalizeOrgId } from './identity';
import { isCollecting } from './flag';
import {
  detachedInterval,
  spawnDetached,
  system,
  systemTick,
} from '../../libs/context/orgContext';
import type { KeyValueStoreService } from '../../libs/services/keyValueStore.service';
import { Logger } from '../../libs/services/logger.service';
import { configPaths } from '../../modules/configuration_manager/paths/paths';
import { setInstallInfo } from './modules/install-metrics';
import { refreshMongoMissingIndexes } from './modules/mongo-index-metrics';

const DEFAULT_INTERVAL_MS = 60000 * 5;

export function startOrgMetricsRefresh(
  logger: Logger,
  intervalMs: number = DEFAULT_INTERVAL_MS,
): NodeJS.Timeout {
  const refresh = async (): Promise<void> => {
    if (!isCollecting()) return;
    try {
      // Single org read drives both the per-account-type totals and the
      // org→domain lookup; grouping for the totals happens in Node.
      const jobs = getOrgMetricsJobRepository();
      const [userAgg, orgs] = await Promise.all([
        jobs.countUsersByOrg(),
        jobs.listLiveOrgs(),
      ]);

      const norm = (v: string | null | undefined): string =>
        v == null || v === '' ? 'unknown' : v;

      const orgTotals = new Map<
        string,
        { accountType: string; domain: string; count: number }
      >();
      for (const o of orgs) {
        const accountType = norm(o.accountType);
        const domain = norm(o.domain);
        const key = `${accountType}\u0000${domain}`;
        const row = orgTotals.get(key);
        if (row) {
          row.count += 1;
        } else {
          orgTotals.set(key, { accountType, domain, count: 1 });
        }
      }
      setOrgsTotal([...orgTotals.values()]);

      const domainById = new Map<string, string>(
        orgs.map((o) => [normalizeOrgId(o._id), norm(o.domain)]),
      );
      setOrgUsers(
        userAgg.map((r) => {
          const orgId = normalizeOrgId(r._id);
          const domain = domainById.get(orgId);
          return {
            org: orgId,
            domain: domain == null || domain === '' ? 'unknown' : domain,
            count: r.count,
          };
        }),
      );

      // Enabled auth methods per org (presence only — never credentials).
      const authConfigs = await jobs.listLiveAuthConfigs();
      const authRows: { org: string; method: string }[] = [];
      for (const cfg of authConfigs) {
        const org = normalizeOrgId(cfg.orgId);
        // An auth config without an org is malformed — skip rather than
        // emit auth-method rows under an "unknown" org label.
        if (org === 'unknown') continue;
        const methods = new Set<string>();
        for (const step of cfg.authSteps ?? []) {
          for (const m of step.allowedMethods ?? []) {
            const methodType = m.type;
            if (typeof methodType === 'string' && methodType !== '') {
              methods.add(methodType);
            }
          }
        }
        for (const method of methods) {
          authRows.push({ org, method });
        }
      }
      setOrgAuthMethods(authRows);
    } catch (error) {
      logger.warn('Failed to refresh org metrics gauges', error);
    }
  };

  // Kick off immediately, then on an interval. unref so it never blocks exit.
  // Cross-org aggregation: explicit system scope, and a timer that keeps no caller context.
  const run = systemTick(
    (): void => void system('metrics_refresh', refresh),
    'metrics-refresh',
  );
  const timer = spawnDetached(() => {
    run();
    return setInterval(run, intervalMs);
  });
  timer.unref();
  return timer;
}

const firstNonEmpty = (...values: (string | undefined)[]): string =>
  values.find((value) => value != null && value !== '') ?? '';

/** Sets the install-info gauge from the stored deployment settings. */
export async function refreshInstallInfo(
  kvStore: KeyValueStoreService,
  logger: Logger,
): Promise<void> {
  try {
    let deployment: Record<string, string> = {};
    const raw = await kvStore.get<string>(configPaths.deployment);
    if (raw != null && raw !== '') {
      let parsed: unknown = JSON.parse(raw);
      if (typeof parsed === 'string') {
        parsed = JSON.parse(parsed);
      }
      if (typeof parsed === 'object' && parsed !== null) {
        deployment = parsed as Record<string, string>;
      }
    }
    setInstallInfo({
      graph_db: firstNonEmpty(
        deployment.dataStoreType,
        process.env.DATA_STORE,
        'unknown',
      ),
      vector_db: firstNonEmpty(deployment.vectorDbType, 'qdrant'),
      message_broker: firstNonEmpty(
        deployment.messageBrokerType,
        process.env.MESSAGE_BROKER,
        'redis',
      ),
      kv_store: firstNonEmpty(
        deployment.kvStoreType,
        process.env.KV_STORE_TYPE,
        'redis',
      ),
    });
  } catch (error) {
    logger.warn('Failed to refresh install info:', error);
  }
}

/**
 * Keeps the install-info and missing MongoDB index gauges current, now and on an
 * interval, whatever sends the registry.
 */
export function startInstallMetricsRefresh(
  kvStore: KeyValueStoreService,
  logger: Logger,
  intervalMs: number = DEFAULT_INTERVAL_MS,
): NodeJS.Timeout {
  const refresh = (): void => {
    if (!isCollecting()) return;
    refreshMongoMissingIndexes();
    void refreshInstallInfo(kvStore, logger);
  };
  refresh();
  return detachedInterval(refresh, intervalMs, { name: 'install-info' });
}
