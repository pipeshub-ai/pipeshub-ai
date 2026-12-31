'use client';

import { useCallback, useMemo } from 'react';
import { useRouter } from 'next/navigation';
import { useTranslation } from 'react-i18next';
import { useChatStore } from '@/chat/store';
import { KnowledgeBaseApi } from '@/knowledge-base/api';
import { withCurrentOrgId } from '@/lib/navigation';
import { safeRecordUrl } from '@/lib/utils/safe-record-url';
import type { CitationData, CitationCallbacks, CitationOrigin, CitationMaps } from './types';
import type { PreviewCitation } from '@/app/components/file-preview/types';
import { loadRecordPreview } from '@/chat/record-preview';
import { resolveWebUrl } from '@/app/components/file-preview/resolve-web-url';

/**
 * Hook that provides citation interaction callbacks:
 * - Open in Collection: opens the knowledge-base page with the record's KB context in a new tab
 * - Preview: loads the file and opens the file preview sidebar/fullscreen, navigating
 *   to the cited page for PDFs
 */
export function useCitationActions(): CitationCallbacks {
  const router = useRouter();
  const { t } = useTranslation();
  const setPreviewFile = useChatStore((s) => s.setPreviewFile);
  const setPreviewMode = useChatStore((s) => s.setPreviewMode);

  /**
   * Open the record in its source context.
   *
   * - CONNECTOR records: open the external webUrl in a new tab
   * - UPLOAD records: open the all-records view filtered by the record's KB in a new tab
   */
  const onOpenInCollection = useCallback(
    async (citation: CitationData) => {
      // Resolve origin — prefer citation-level, fall back to fetching record details
      let origin: CitationOrigin | undefined = citation.origin;

      if (origin === 'CONNECTOR') {
        // External source — open in the original app (OneDrive, Slack, etc.)
        const webUrl = safeRecordUrl(citation.webUrl);
        if (webUrl) {
          window.open(webUrl, '_blank', 'noopener,noreferrer');
        } else {
          console.warn('Citation has CONNECTOR origin but no webUrl:', citation.recordId);
        }
        return;
      }

      // UPLOAD origin (or unknown) — open the KB's all-records view.
      // The tab opens before the request: browsers block one opened after a wait. There is none when it is blocked
      // anyway, or in the desktop app, which has a single window; the page then opens here.
      const tab = origin === 'UPLOAD' ? window.open('', '_blank') : null;
      if (tab) tab.opener = null;
      const openCollections = (url: string) => {
        if (tab) tab.location.replace(withCurrentOrgId(url));
        else router.push(url);
      };

      try {
        const recordDetails = await KnowledgeBaseApi.getRecordDetails(citation.recordId);

        // If origin was unknown, resolve it now
        if (!origin) {
          origin = recordDetails.record.origin;
          // Re-check if it's actually a connector record
          if (origin === 'CONNECTOR') {
            // A record that hides its source link opens no external page.
            const webUrl = resolveWebUrl(recordDetails.record);
            if (webUrl) {
              window.open(webUrl, '_blank', 'noopener,noreferrer');
            }
            return;
          }
        }

        const kb = recordDetails.knowledgeBase;
        if (kb) {
          // In all-records mode, collection roots are addressed as app nodes.
          // Using "kb" causes backend validation to fail with Invalid parent_type.
          openCollections(`/knowledge-base/?view=all-records&nodeType=app&nodeId=${encodeURIComponent(kb.id)}`);
        } else {
          // No KB context — show root-level all-records
          openCollections('/knowledge-base/?view=all-records');
        }
      } catch (error) {
        console.error('Failed to navigate to collection:', error);
        openCollections('/knowledge-base/?view=all-records');
      }
    },
    [router],
  );

  /**
   * Open the file preview sidebar for the cited record.
   * For PDFs, navigate to the cited page number.
   * When citationMaps is provided, all citations referencing the same record
   * are extracted and stored so the file-preview CitationsPanel can display them;
   * without it (a search result) the list is this one citation, whose text the viewer highlights.
   */
  const onPreview = useCallback(
    async (citation: CitationData, citationMaps?: CitationMaps) => {
      const initialPage = citation.pageNum?.[0] ?? 1;
      const highlightBox = citation.boundingBox;

      // Derive preview-level citations for this record from the full map
      const cited = citationMaps
        ? Object.entries(citationMaps.citationsOrder)
            .sort(([a], [b]) => Number(a) - Number(b))
            .map(([, citId]) => citationMaps.citations[citId])
            .filter((c) => c && c.recordId === citation.recordId)
        : [citation];
      const recordCitations: PreviewCitation[] = cited.map((c) => ({
        id: c.citationId,
        content: c.content,
        blockType: c.blockType,
        pageNumbers: c.pageNum,
        paragraphNumbers: c.blockNum,
        boundingBox: c.boundingBox,
        sheetName: c.sheetName,
        sheetNum: c.sheetNum,
        slideNumber: c.slideNumber,
      }));

      await loadRecordPreview(
        {
          recordId: citation.recordId,
          recordName: citation.recordName,
          mimeType: citation.mimeType,
          extension: citation.extension,
          initialPage,
          highlightBox,
          citations: recordCitations,
          initialCitationId: citation.citationId,
        },
        { setPreviewFile, setPreviewMode },
      );
    },
    [setPreviewFile, setPreviewMode, t],
  );

  return useMemo(
    () => ({ onPreview, onOpenInCollection }),
    [onPreview, onOpenInCollection]
  );
}
