import { selectRecordPreviewCacheEnabled, useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import { hasReusableRecordContent, type Grant } from './index';
import { openRecordRange, shouldOpenByRange, type RecordRangeSource } from './pdf-range-transport';

export interface PreviewRangeInput {
  recordId: string;
  /** The record's fresh details: a PDF over the range threshold opens by ranges. */
  record: Parameters<typeof shouldOpenByRange>[0];
  /** The grant from the details call: a whole copy it may reuse opens with no request, so it is not read by ranges. */
  grant?: Grant | null;
  /** True once the caller no longer wants this record: another preview, a closed one, a page left. */
  isStale: () => boolean;
  /** Range mode ended mid-document for `source`: the caller opens the record whole, if `source` is still shown. */
  onFallback: (source: RecordRangeSource) => void;
}

/**
 * The step every record preview takes before it opens a record whole: a large PDF the content cache cannot hand out
 * without a request is read by byte ranges (the pages shown). Null when the record opens whole instead (small, not a
 * PDF, a reusable copy held, the cache flag off, no usable partial answer) or when the caller left meanwhile; a source
 * opened for a caller that left is destroyed here. The caller owns a returned source and destroys it when its preview
 * is replaced or closed.
 */
export async function openPreviewRange(input: PreviewRangeInput): Promise<RecordRangeSource | null> {
  const { recordId, record, grant, isStale, onFallback } = input;
  if (
    !selectRecordPreviewCacheEnabled(useFeatureFlagsStore.getState()) ||
    !shouldOpenByRange(record) ||
    hasReusableRecordContent(recordId, 'original', grant ?? undefined)
  ) {
    return null;
  }
  let source: RecordRangeSource | null = null;
  // A range that cannot be opened is no reason to fail the preview: the caller opens the whole record.
  const opened = await openRecordRange({
    recordId,
    cancelled: isStale,
    onFallback: () => {
      if (source) onFallback(source);
    },
  }).catch(() => ({ mode: 'whole' as const }));
  if (opened.mode !== 'range') return null;
  if (isStale()) {
    opened.transport.destroy();
    return null;
  }
  source = opened.transport;
  return source;
}
