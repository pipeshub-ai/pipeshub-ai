'use client';

import { useEffect, useRef } from 'react';
import { useRouter } from 'next/navigation';
import { FilePreviewFullscreen, FilePreviewSidebar } from '@/app/components/file-preview';
import { useLingeringValue } from '@/lib/hooks/use-lingering-value';
import { usePendingChatStore } from '@/lib/store/pending-chat-store';
import { openRecordPreview } from '@/chat/record-preview';
import { useChatStore } from '@/chat/store';
import type { PreviewedRecord } from '../model/previewable';

/** The file preview All records opens, for a record picked in the graph. */
export function RecordPreview({ record, onClose }: { record: PreviewedRecord | null; onClose: () => void }) {
  const router = useRouter();
  const file = useChatStore((s) => s.previewFile);
  const mode = useChatStore((s) => s.previewMode);
  const wanted = useRef<string | null>(null);
  const id = record?.id;
  const name = record?.name;

  useEffect(() => {
    if (!id) return undefined;
    wanted.current = id;
    void openRecordPreview({ recordId: id, recordName: name ?? id }).then(() => {
      // A load that finishes after the preview was closed puts its file back in the shared store.
      if (wanted.current === null && useChatStore.getState().previewFile?.id === id) useChatStore.getState().clearPreview();
    });
    // Closing, or leaving the page, drops the preview and its file: the chat page reads the same store.
    return () => {
      wanted.current = null;
      useChatStore.getState().clearPreview();
    };
  }, [id, name]);

  const mine = record && file?.id === record.id ? file : null;
  const shown = useLingeringValue(mine);
  const value = shown.value;
  if (!value) return null;

  const props = {
    source: 'graph' as const,
    file: {
      id: value.id,
      name: value.name,
      url: value.url,
      blob: value.blob,
      rangeSource: value.rangeSource,
      type: value.type,
      size: value.size,
      ...(value.webUrl ? { webUrl: value.webUrl } : {}),
      previewRenderable: value.previewRenderable,
    },
    isLoading: value.isLoading,
    error: value.error,
    recordDetails: value.recordDetails,
    onChat: () => {
      usePendingChatStore.getState().setPending({
        message: '',
        pageContext: {
          selectedNodes: [{ id: value.id, name: value.name, nodeType: 'record', connector: value.recordDetails?.record?.connectorName ?? '' }],
        },
        referrerPage: '/graph',
      });
      router.push('/chat');
    },
  };

  if (mode === 'fullscreen' && mine) {
    return <FilePreviewFullscreen {...props} onExitFullscreen={() => useChatStore.getState().setPreviewMode('sidebar')} onClose={onClose} />;
  }
  return (
    <FilePreviewSidebar
      {...props}
      open={shown.open}
      onToggleFullscreen={() => useChatStore.getState().setPreviewMode('fullscreen')}
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
    />
  );
}
