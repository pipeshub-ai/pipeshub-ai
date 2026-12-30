import { isRateLimitPause } from '@/lib/utils/rate-limit-pause';
import { isWaitReasonShown, isWaitReasonText } from '@/lib/utils/wait-reason';

const REASON_STATUSES = new Set([
  'FAILED',
  'AUTO_INDEX_OFF',
  'FILE_TYPE_NOT_SUPPORTED',
  'PASSWORD_PROTECTED',
  'NOT_STARTED',
]);

export interface IndexingStatusHint {
  kind: 'reason' | 'note';
  content: string;
}

/**
 * What the info icon next to a record's indexing status shows: the `reason` it is not indexed (or is waiting for a parsing slot), or,
 * on a COMPLETED record, its `indexingNote` (for example, that only part of a large file is
 * indexed). A COMPLETED record's `reason` belongs to a later stage (a skipped classification) and
 * is not shown here.
 */
export function indexingStatusHint(record: {
  indexingStatus?: string;
  reason?: string;
  indexingNote?: string | null;
  retryNotBefore?: number | null;
}): IndexingStatusHint | null {
  const { indexingStatus: status, reason, indexingNote, retryNotBefore } = record;
  // The wait text only means something while the record waits; on any other status it is stale and stays hidden.
  const staleWaitText = isWaitReasonText(reason) && !isWaitReasonShown(status, reason);
  if (
    reason?.trim() &&
    !staleWaitText &&
    (isRateLimitPause(status, reason, retryNotBefore) ||
      isWaitReasonShown(status, reason) || (status !== undefined && REASON_STATUSES.has(status)))
  ) {
    return { kind: 'reason', content: reason };
  }
  if (status === 'COMPLETED' && indexingNote?.trim()) {
    return { kind: 'note', content: indexingNote };
  }
  return null;
}
