'use client';

import React from 'react';
import { Flex, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { FileIcon } from '@/app/components/ui/file-icon';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { getMimeTypeExtension } from '@/lib/utils/file-icon-utils';
import type { AttachmentRef } from '../../types';
import { isImageMime, typeLabel, useImageUrl } from '../attachment-tile';
import { isPastedTextAttachment } from '../../utils/paste-attachment';

interface AttachmentChipProps {
  attachment: AttachmentRef;
  onOpen: (attachment: AttachmentRef) => void;
}

const CHIP_STYLE: React.CSSProperties = {
  flexShrink: 0,
  padding: 'var(--space-1) var(--space-2)',
  borderRadius: 'var(--radius-1)',
  maxWidth: '200px',
};

const NAME_STYLE: React.CSSProperties = {
  color: 'var(--text-secondary)',
  overflow: 'hidden',
  textOverflow: 'ellipsis',
  whiteSpace: 'nowrap',
};

/** A file sent with a message: an image as itself, any other file as a card. One erased with another conversation (QA-15G) is shown as removed and opens nothing. */
export function AttachmentChip({ attachment, onOpen }: AttachmentChipProps) {
  const { t } = useTranslation();
  const isPastedText = isPastedTextAttachment(attachment);
  const name = isPastedText
    ? t('chat.attachments.pastedText', { defaultValue: 'Pasted text' })
    : attachment.recordName;

  if (attachment.removed) {
    const explanation = t('chat.attachments.removedTitle', { name });
    return (
      <Flex
        data-testid="attachment-removed-chip"
        align="center"
        gap="1"
        title={explanation}
        aria-label={explanation}
        style={{ ...CHIP_STYLE, maxWidth: '260px', border: '1px dashed var(--slate-6)', backgroundColor: 'var(--slate-a2)' }}
      >
        <MaterialIcon name="link_off" size={14} color="var(--text-secondary)" />
        <Text size="1" style={{ ...NAME_STYLE, color: 'var(--text-secondary)', textDecoration: 'line-through' }}>
          {name}
        </Text>
        <Text size="1" style={{ color: 'var(--text-secondary)', whiteSpace: 'nowrap' }}>
          {t('chat.attachments.removed')}
        </Text>
      </Flex>
    );
  }

  const open = () => onOpen(attachment);
  const onKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === 'Enter' || e.key === ' ') {
      // Space would otherwise scroll the transcript.
      e.preventDefault();
      open();
    }
  };

  if (isPastedText) {
    return (
      <Flex
        align="center"
        gap="1"
        role="button"
        tabIndex={0}
        title={name}
        onClick={open}
        onKeyDown={onKeyDown}
        className="attachment-sent-paste"
        style={{ ...CHIP_STYLE, backgroundColor: 'var(--accent-a2)', border: '1px dashed var(--accent-a7)', cursor: 'pointer' }}
      >
        <MaterialIcon name="content_paste" size={14} color="var(--accent-11)" />
        <Text size="1" style={NAME_STYLE}>
          {name}
        </Text>
      </Flex>
    );
  }

  return <SentFile attachment={attachment} name={name} open={open} onKeyDown={onKeyDown} />;
}

/** A sent image shows itself, at the row's height; any other file (or an image that can't be read) is a card. */
function SentFile({
  attachment,
  name,
  open,
  onKeyDown,
}: {
  attachment: AttachmentRef;
  name: string;
  open: () => void;
  onKeyDown: (e: React.KeyboardEvent) => void;
}) {
  const image = isImageMime(attachment.mimeType);
  const url = useImageUrl(null, image ? attachment.recordId : null);
  if (image && url !== 'error') {
    return (
      <button type="button" className="attachment-sent-image" aria-label={name} title={name} onClick={open}>
        {url ? <img src={url} alt="" /> : null}
      </button>
    );
  }
  return (
    <Flex
      align="center"
      gap="2"
      role="button"
      tabIndex={0}
      title={name}
      aria-label={name}
      onClick={open}
      onKeyDown={onKeyDown}
      className="attachment-tile attachment-tile-file attachment-sent-file"
    >
      <span className="attachment-tile-icon">
        <span className="attachment-tile-glyph">
          <FileIcon
          extension={getMimeTypeExtension(attachment.mimeType) || attachment.extension || undefined}
          filename={attachment.recordName}
          size={28}
          fallbackIcon="insert_drive_file"
        />
        </span>
      </span>
      <Flex direction="column" style={{ minWidth: 0, flex: 1 }}>
        <Text size="1" weight="medium" truncate style={{ color: 'var(--text-primary)' }}>
          {name}
        </Text>
        <Text size="1" style={{ color: 'var(--text-secondary)' }}>
          {typeLabel(attachment.mimeType, attachment.recordName, attachment.extension)}
        </Text>
      </Flex>
    </Flex>
  );
}
