import type { IndexingStatus } from '@/app/(main)/knowledge-base/types';

/** The statuses behind the "being indexed" figure of a connector's records. */
export const BEING_INDEXED: IndexingStatus[] = ['NOT_STARTED', 'QUEUED', 'PAUSED', 'IN_PROGRESS'];
/** The statuses behind the "not indexed" figure: finished with, and neither searchable nor failed. */
export const NOT_INDEXED: IndexingStatus[] = [
  'EMPTY', 'FILE_TYPE_NOT_SUPPORTED', 'PASSWORD_PROTECTED', 'AUTO_INDEX_OFF', 'SKIPPED', 'ENABLE_MULTIMODAL_MODELS',
];

/**
 * All Records, filtered to one connector and, for a figure that counts some statuses, to those.
 * `expected` is the clicked figure, so the list can say why it holds fewer.
 */
export function recordsHref(connectorId: string, statuses?: IndexingStatus[], expected?: number): string {
  const params = new URLSearchParams({ view: 'all-records', connectorIds: connectorId });
  if (statuses && statuses.length > 0) params.set('indexingStatus', statuses.join(','));
  if (expected) params.set('expected', String(expected));
  return `/knowledge-base?${params.toString()}`;
}
