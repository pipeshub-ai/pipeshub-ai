'use client';

import React, { useEffect, useState } from 'react';
import { Flex, IconButton, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { FileIcon } from '@/app/components/ui/file-icon';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { Spinner } from '@/app/components/ui/spinner';
import { getMimeTypeExtension } from '@/lib/utils/file-icon-utils';
import { KnowledgeBaseApi } from '@/knowledge-base/api';
import type { UploadedFile } from '../types';

export const isImageMime = (mime: string | undefined): boolean => Boolean(mime?.startsWith('image/'));

/** The file's type as a short label: PDF, DOCX. */
export const typeLabel = (mime: string, name: string, extension?: string): string =>
  (getMimeTypeExtension(mime) || extension || name.split('.').pop() || '').toUpperCase();

export function formatFileSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

// shortcut: a stored image's blob URL lives for the session (a chat holds few), so a re-render or a scroll back never
// fetches it again; evict if chats start carrying many large images.
const storedImages = new Map<string, Promise<string>>();

/**
 * A URL to draw an image attachment from: the picked file itself, or a stored one by its record id. `error` when the
 * stored file can't be read.
 */
export function useImageUrl(file: File | null, recordId: string | null): string | null | 'error' {
  const [url, setUrl] = useState<string | null | 'error'>(null);
  useEffect(() => {
    if (file && file.size > 0) {
      const local = URL.createObjectURL(file);
      setUrl(local);
      return () => URL.revokeObjectURL(local);
    }
    if (!recordId) return;
    let live = true;
    let stored = storedImages.get(recordId);
    if (!stored) {
      stored = KnowledgeBaseApi.streamRecord(recordId, { suppressErrorToast: true }).then((blob) => URL.createObjectURL(blob));
      storedImages.set(recordId, stored);
      stored.catch(() => storedImages.delete(recordId));
    }
    stored.then(
      (u) => live && setUrl(u),
      () => live && setUrl('error'),
    );
    return () => {
      live = false;
    };
  }, [file, recordId]);
  return url;
}

/** A button in a tile's top-right corner: the filter chips' clear button (remove), or retry for a failed upload. */
function CornerButton({ icon, label, onClick, tone = 'neutral' }: { icon: string; label: string; onClick: () => void; tone?: 'neutral' | 'danger' }) {
  return (
    <IconButton
      type="button"
      size="1"
      variant="soft"
      color="gray"
      className="attachment-tile-corner touch-hit"
      aria-label={label}
      title={label}
      onClick={onClick}
      style={{ margin: 0 }}
    >
      <MaterialIcon name={icon} size={14} color={tone === 'danger' ? 'var(--red-11)' : 'currentColor'} />
    </IconButton>
  );
}

/** A file in the composer before it is sent: an image shows itself; any other file, its type, name and size. */
export function ComposerAttachmentTile({
  file,
  onRemove,
  onRetry,
  onOpen,
}: {
  file: UploadedFile;
  onRemove: () => void;
  onRetry: () => void;
  /** Opens it in the side preview; absent until the upload is stored. */
  onOpen?: () => void;
}) {
  const { t } = useTranslation();
  const image = isImageMime(file.type);
  const url = useImageUrl(image ? file.file : null, image && file.existing ? (file.ref?.recordId ?? null) : null);
  const uploading = file.status === 'uploading';
  const failed = file.status === 'error';
  const errorText = file.errorMessage || t('chat.attachments.uploadFailed', { defaultValue: 'Upload failed' });

  const corner = (
    <Flex gap="1" className="attachment-tile-corners" data-pinned={failed || undefined}>
      {failed && (
        <CornerButton icon="refresh" label={`Retry uploading ${file.name}`} onClick={onRetry} tone="danger" />
      )}
      {!uploading && <CornerButton icon="close" label={`Remove ${file.name}`} onClick={onRemove} />}
    </Flex>
  );
  // The whole tile opens the preview; the corner buttons sit above it.
  const opener = onOpen && !uploading && !failed && (
    <button type="button" className="attachment-tile-open" aria-label={file.name} onClick={onOpen} />
  );
  const spinner = uploading && (
    <Spinner size={14} thickness={1.5} color="currentColor" ariaLabel={`Uploading ${file.name}`} />
  );

  if (image && url !== 'error') {
    return (
      <div className="attachment-tile attachment-tile-image" data-failed={failed || undefined} title={failed ? errorText : file.name}>
        {url ? <img src={url} alt={file.name} /> : null}
        {uploading && <div className="attachment-tile-scrim">{spinner}</div>}
        {opener}
        {corner}
      </div>
    );
  }

  return (
    <Flex align="center" gap="2" className="attachment-tile attachment-tile-file" data-failed={failed || undefined} title={file.name}>
      <span className="attachment-tile-icon">
        {spinner || (
          <span className="attachment-tile-glyph">
            <FileIcon extension={getMimeTypeExtension(file.type) || undefined} filename={file.name} size={28} fallbackIcon="insert_drive_file" />
          </span>
        )}
      </span>
      <Flex direction="column" style={{ minWidth: 0, flex: 1 }}>
        <Text size="1" weight="medium" truncate style={{ color: 'var(--text-primary)' }}>
          {file.name}
        </Text>
        {failed ? (
          <Text size="1" truncate style={{ color: 'var(--red-11)' }}>
            {errorText}
          </Text>
        ) : (
          <Flex gap="1" style={{ color: 'var(--text-secondary)', whiteSpace: 'nowrap' }}>
            <Text size="1">{typeLabel(file.type, file.name, file.ref?.extension)}</Text>
            {!file.existing && (
              <>
                <Text size="1" aria-hidden>
                  ·
                </Text>
                <Text size="1">{formatFileSize(file.size)}</Text>
              </>
            )}
          </Flex>
        )}
      </Flex>
      {opener}
      {corner}
    </Flex>
  );
}
