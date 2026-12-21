'use client';

import { useEffect, useState } from 'react';
import { KnowledgeBaseApi, type RecordBlockPosition } from '@/app/(main)/knowledge-base/api';
import type { PreviewCitation } from '@/app/components/file-preview/types';

export const SHARED_CITATION_ID = 'shared-link';

/** A block index is a signed 32-bit integer, as the server accepts it. */
const MAX_BLOCK_INDEX = 2 ** 31 - 1;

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
 * `#blockIndex`, or when the block cannot be found: the record then opens at the top. The server
 * checks the reader can open the record, as it does for the record itself.
 */
export function useSharedCitation(recordId: string): PreviewCitation | null {
  const [citation, setCitation] = useState<PreviewCitation | null>(null);
  useEffect(() => {
    setCitation(null);
    const blockIndex = blockIndexFromHash(window.location.hash);
    if (blockIndex === null || !recordId) return;
    let live = true;
    KnowledgeBaseApi.getRecordBlockPosition(recordId, blockIndex).then(
      (p) => live && setCitation(citationFromPosition(p)),
      () => undefined,
    );
    return () => {
      live = false;
    };
  }, [recordId]);
  return citation;
}
