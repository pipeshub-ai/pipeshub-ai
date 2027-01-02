import type { TFunction } from 'i18next';
import type { ReadersAsked } from './types';

/** Whose dashboard somebody reads. The server gives no name for an owner who is no member any more. */
export const sharedBy = (name: string | null | undefined, t: TFunction): string =>
  name ? t('dashboards.shared.by', { name }) : t('dashboards.shared.bySomebody');

/** The code of a refusal; empty when there is none. */
export const reasonOf = (error: unknown): string => {
  const { reasonCode, details } = (error ?? {}) as { reasonCode?: unknown; details?: { reasonCode?: unknown } };
  return String(reasonCode ?? details?.reasonCode ?? '');
};

/** Whether the session or the right to this dashboard has ended, or the dashboard is gone: the server does not say which. */
export const accessEnded = (error: unknown): boolean => [401, 403, 404].includes((error as { statusCode?: number } | undefined)?.statusCode ?? 0);

/** What the server wants to be told before it saves something that other people read; null when it refused for another reason. */
export const readersAsked = (error: unknown): ReadersAsked | null => {
  if (reasonOf(error) !== 'readers_see_changes') return null;
  const { readers, shareRevision, changes } = ((error as { details?: Partial<ReadersAsked> }).details ?? {});
  return typeof readers === 'number' && typeof shareRevision === 'number' && Array.isArray(changes) ? { readers, shareRevision, changes } : null;
};
