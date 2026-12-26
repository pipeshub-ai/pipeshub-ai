'use client';

import { useCallback } from 'react';
import { useTranslation } from 'react-i18next';
import {
  isDocxFile,
  resolvePreviewMimeAfterStream,
  streamRecordForPreview,
} from '@/app/components/file-preview/utils';
import { KnowledgeBaseApi } from '@/knowledge-base/api';
import { getUserFacingErrorMessage } from '@/lib/api/api-error';
import { useChatStore } from '../store';
import type { AttachmentRef } from '../types';
import { downloadOriginal } from '../utils/download-original';

/** The newest preview request across every reply row and the composer: the preview is one shared panel, so a request from elsewhere is stale too. */
let latestPreviewRequest = 0;

/** Opens a chat file (a sent or picked upload, or a mentioned record) in the side preview panel. */
export function useAttachmentPreview() {
  const { t } = useTranslation();
  const setPreviewFile = useChatStore((s) => s.setPreviewFile);
  const setPreviewMode = useChatStore((s) => s.setPreviewMode);

  /*
   * Opens a file in the preview panel. Uploaded attachments show the preview only;
   * collection and connector records (`withDetails`) also get the Details tab.
   */
  return useCallback(
    async (att: AttachmentRef, options?: { withDetails?: boolean }) => {
      const requestSeq = ++latestPreviewRequest;
      // Stale when another file was opened since, or the preview was closed.
      const isStale = () =>
        requestSeq !== latestPreviewRequest || useChatStore.getState().previewFile?.id !== att.recordId;
      const hideFileDetails = !options?.withDetails;
      const base = {
        id: att.recordId,
        name: att.recordName,
        hideFileDetails,
        showDownload: true,
        onDownload: () => void downloadOriginal(att.recordId, att.recordName),
      };
      setPreviewFile({ ...base, url: '', type: att.mimeType, isLoading: true });
      setPreviewMode('panel');

      try {
        // Details first, as in All records, so a record that can't be previewed skips the stream.
        const recordDetails = options?.withDetails
          ? await KnowledgeBaseApi.getRecordDetails(att.recordId, { suppressErrorToast: true }).catch(() => undefined)
          : undefined;
        if (isStale()) return;
        const record = recordDetails?.record;
        const mimeType = record?.mimeType || att.mimeType;
        const name = record?.recordName || att.recordName;
        const details = {
          recordDetails,
          hideFileDetails: hideFileDetails || !recordDetails,
          webUrl: record?.webUrl || undefined,
          size: record?.sizeInBytes ?? record?.fileRecord?.sizeInBytes ?? undefined,
        };
        if (record?.previewRenderable === false) {
          setPreviewFile({ ...base, ...details, url: '', type: mimeType, isLoading: false, previewRenderable: false });
          return;
        }
        const { blob, asPdf } = await streamRecordForPreview(
          (streamOptions) => KnowledgeBaseApi.streamRecord(att.recordId, streamOptions),
          mimeType,
          name,
        );
        if (isStale()) return;
        const resolvedType = resolvePreviewMimeAfterStream(mimeType, name, blob, asPdf);
        const extension = record?.fileRecord?.extension ?? att.extension;
        const isDocx = isDocxFile(mimeType, att.recordName, name, att.extension, extension);
        const url = isDocx ? '' : URL.createObjectURL(blob);
        setPreviewFile({
          ...base,
          ...details,
          // An upload carries no size of its own: the streamed file's is the one to show.
          size: details.size ?? blob.size,
          url,
          blob: isDocx ? blob : undefined,
          type: resolvedType,
          isLoading: false,
          previewRenderable: true,
        });
      } catch (error) {
        if (isStale()) return;
        setPreviewFile({
          ...base,
          url: '',
          type: att.mimeType,
          error: getUserFacingErrorMessage(error, t('artifacts.previewFailed')),
          isLoading: false,
        });
      }
    },
    [setPreviewFile, setPreviewMode, t],
  );
}
