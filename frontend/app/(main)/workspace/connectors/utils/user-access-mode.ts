import type { ConnectorConfig } from '../types';

const ACCESS_MODE_FIELD = 'accessMode';
const ACCESS_MODE_PER_USER = 'per_user';

/**
 * Whether the connector's saved sync settings put it in per-user mode, read as the connectors service reads them
 * (`access_mode` in `backend/python/app/connectors/core/base/user_access.py`): the first `accessMode` set on the sync
 * config, its `values` or its `customValues`; none set means workspace mode.
 */
export function isPerUserAccess(config: ConnectorConfig | null | undefined): boolean {
  const sync = config?.config?.sync as Record<string, unknown> | undefined;
  if (!sync) return false;
  for (const source of [sync, sync.values, sync.customValues]) {
    if (source && typeof source === 'object' && !Array.isArray(source)) {
      const mode = (source as Record<string, unknown>)[ACCESS_MODE_FIELD];
      if (mode) return String(mode) === ACCESS_MODE_PER_USER;
    }
  }
  return false;
}
