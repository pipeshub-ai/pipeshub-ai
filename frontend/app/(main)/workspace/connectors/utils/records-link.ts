import type { IndexingStatus } from '@/app/(main)/knowledge-base/types';

/**
 * Every record still to index, all of it indexed without another sync: what the progress answer counts as
 * indexing (`recordCounts.indexing`), so a figure read from that count opens these.
 */
export const UNFINISHED: IndexingStatus[] = ['NOT_STARTED', 'QUEUED', 'PAUSED', 'IN_PROGRESS'];
/** Finished with, and neither searchable nor failed: what a figure of the rest opens. */
export const LEFT_OUT: IndexingStatus[] = [
  'EMPTY', 'FILE_TYPE_NOT_SUPPORTED', 'PASSWORD_PROTECTED', 'AUTO_INDEX_OFF', 'SKIPPED', 'ENABLE_MULTIMODAL_MODELS',
];

// The connector overview's Records cells split every status between them, so they add up to the total and
// each click opens exactly the records its number counts.
/** "Being indexed": queued, or indexing now. */
export const BEING_INDEXED: IndexingStatus[] = ['QUEUED', 'IN_PROGRESS'];
/** "Not indexed": not yet, but it can be: by itself, by Manual index, or once a model that reads images is added. */
export const NOT_INDEXED: IndexingStatus[] = ['NOT_STARTED', 'PAUSED', 'AUTO_INDEX_OFF', 'ENABLE_MULTIMODAL_MODELS'];
/** "Not supported": cannot be indexed as the file is; only a new version of it changes that. */
export const NOT_SUPPORTED: IndexingStatus[] = ['EMPTY', 'FILE_TYPE_NOT_SUPPORTED', 'PASSWORD_PROTECTED', 'SKIPPED'];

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
