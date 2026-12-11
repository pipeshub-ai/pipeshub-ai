import type { AccessExplanationCode, ConnectorInstance } from '../../types';

/** The i18n keys of a result's reason and next step, by code, where an edition words them its own way. */
export type AccessCheckKeys = Partial<Record<AccessExplanationCode, { reason: string; next: string }>>;

const NONE: AccessCheckKeys = {};

/** How the access check words this connector's results; none means the dialog's own. Editions plug in via config.ts. */
export function useAccessCheckKeys(_instance: Pick<ConnectorInstance, 'type' | 'scope'>): AccessCheckKeys {
  return NONE;
}
