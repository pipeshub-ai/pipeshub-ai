import type { TFunction } from 'i18next';

/** Whose dashboard somebody reads. The server gives no name for an owner who is no member any more. */
export const sharedBy = (name: string | null | undefined, t: TFunction): string =>
  name ? t('dashboards.shared.by', { name }) : t('dashboards.shared.bySomebody');

/** The code of a refusal; empty when there is none. */
export const reasonOf = (error: unknown): string => {
  const { reasonCode, details } = (error ?? {}) as { reasonCode?: unknown; details?: { reasonCode?: unknown } };
  return String(reasonCode ?? details?.reasonCode ?? '');
};
