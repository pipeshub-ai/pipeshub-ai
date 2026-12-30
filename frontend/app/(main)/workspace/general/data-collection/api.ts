import { mutate } from 'swr';
import { apiClient } from '@/lib/api';
import { SWR_NS } from '@/lib/api/swr-cache';

const METRICS_BASE_URL = '/api/v1/configurationManager/metricsCollection';
const METRICS_URL = `${METRICS_BASE_URL}/toggle`;

export interface MetricsConfig {
  /** "true" or "false" when a write route stored it; an older config may hold another type, and nothing stored is absent. */
  enableMetricCollection?: unknown;
  /** False when the deployment runs no telemetry; the General page then hides Data Collection. */
  telemetryEnabled?: boolean;
}

/**
 * What the stored switch means to the services that send usage data. On when any of them sends:
 * the Python services (`_as_bool` in `telemetry_push/pusher.py`) also take "1", "yes" and "on",
 * and any value that is neither text nor empty. `unknown` is never to be shown as off.
 */
export function storedSwitch(metrics: MetricsConfig): 'on' | 'off' | 'unknown' {
  const stored = metrics.enableMetricCollection;
  if (typeof stored === 'boolean') return stored ? 'on' : 'off';
  if (typeof stored === 'string' && stored.trim() !== '') {
    const word = stored.trim().toLowerCase();
    if (['true', '1', 'yes', 'on'].includes(word)) return 'on';
    return ['false', '0', 'no', 'off'].includes(word) ? 'off' : 'unknown';
  }
  if (stored != null && typeof stored !== 'string') return 'on';
  // Never set: a server that does not report `telemetryEnabled` collects until it is switched off.
  // For one that does, the default is not in the answer.
  return metrics.telemetryEnabled === undefined ? 'on' : 'unknown';
}

/** SWR key of the metrics-collection setting; it is cleared with the rest of the org's reads. */
export const METRICS_KEY = [SWR_NS.org, 'metrics'] as const;

export const MetricsApi = {
  /** GET /api/v1/configurationManager/metricsCollection */
  async getMetricsCollection(): Promise<MetricsConfig> {
    const { data } = await apiClient.get<MetricsConfig>(METRICS_BASE_URL);
    return data;
  },

  /** PUT /api/v1/configurationManager/metricsCollection/toggle */
  async toggleMetricsCollection(enabled: boolean): Promise<void> {
    await apiClient.put(METRICS_URL, { enableMetricCollection: enabled });
    void mutate(METRICS_KEY);
  },
};
