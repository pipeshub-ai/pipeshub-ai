'use client';

import { useEffect, useState } from 'react';
import { KnowledgeBaseApi, type RecordBlockPosition } from '@/app/(main)/knowledge-base/api';
import { isTransientError } from '@/lib/api/api-error';
import type { PreviewCitation } from '@/app/components/file-preview/types';

export const SHARED_CITATION_ID = 'shared-link';

/** A block index is a signed 32-bit integer, as the server accepts it. */
const MAX_BLOCK_INDEX = 2 ** 31 - 1;

/** Waits before asking again after a failed read (a 5xx or no answer); a refusal is not asked again. */
export const BLOCK_RETRY_DELAYS_MS = [500, 1500];

/** The block a citation link points at: `#blockIndex=N` (other fragment keys are ignored). */
export function blockIndexFromHash(hash: string): number | null {
  const raw = new URLSearchParams(hash.replace(/^#/, '')).get('blockIndex');
  if (raw === null || !/^\d{1,10}$/.test(raw)) return null;
  const index = Number(raw);
  return index <= MAX_BLOCK_INDEX ? index : null;
}

/** The block's position as a preview citation, so each renderer opens it as it opens a chat citation. */
export function citationFromPosition(p: RecordBlockPosition): PreviewCitation {
  return {
    id: SHARED_CITATION_ID,
    content: p.text ?? '',
    pageNumbers: p.slideNumber ? [p.slideNumber] : p.pageNum,
    paragraphNumbers: p.blockNum,
    boundingBox: p.boundingBox,
    sheetName: p.sheetName,
    sheetNum: p.sheetNum,
    slideNumber: p.slideNumber,
  };
}

/**
 * The citation a pasted link names, once the server says where its block is. Null without a
 * `#blockIndex`, or when the block cannot be found: the record then opens at the top. A failed
 * read is asked again a few times, so a passing outage does not open the record at the top. The
 * server checks the reader can open the record, as it does for the record itself. A link pasted
 * over the open record changes only the fragment, so the fragment is followed too.
 */
export function useSharedCitation(recordId: string): PreviewCitation | null {
  const [citation, setCitation] = useState<PreviewCitation | null>(null);
  // The fragment's block, followed through `hashchange`; undefined until read, as the static export renders
  // without `window`. Kept as the index, so an event that leaves it unchanged asks nothing again.
  const [hashBlock, setHashBlock] = useState<number | null | undefined>(undefined);
  useEffect(() => {
    const read = () => setHashBlock(blockIndexFromHash(window.location.hash));
    read();
    window.addEventListener('hashchange', read);
    return () => window.removeEventListener('hashchange', read);
  }, []);
  useEffect(() => {
    setCitation(null);
    if (hashBlock === undefined) return;
    // Read now, not from state: moving to another record changes the URL without a `hashchange`.
    const blockIndex = blockIndexFromHash(window.location.hash);
    if (blockIndex === null || !recordId) return;
    let live = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const ask = (attempt: number) => {
      KnowledgeBaseApi.getRecordBlockPosition(recordId, blockIndex).then(
        (p) => live && setCitation(citationFromPosition(p)),
        (error: unknown) => {
          const delay = BLOCK_RETRY_DELAYS_MS[attempt];
          if (live && delay !== undefined && isTransientError(error)) timer = setTimeout(() => ask(attempt + 1), delay);
        },
      );
    };
    ask(0);
    return () => {
      live = false;
      clearTimeout(timer);
    };
  }, [recordId, hashBlock]);
  return citation;
}
