import type { ReactNode } from 'react';
import type { RecordDetailsResponse } from '@/app/(main)/knowledge-base/types';

/** Extra rows in the record details panel, under the document fields. Editions plug in via config.ts. */
export function useRecordDetailsExtras(_details: RecordDetailsResponse): ReactNode {
  return null;
}
