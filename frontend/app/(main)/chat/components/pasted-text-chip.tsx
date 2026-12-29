'use client';

import React from 'react';
import { Box, Flex } from '@radix-ui/themes';
import { IconButton } from '@/app/components/ui/icon-button';
import { useTranslation } from 'react-i18next';
import { Spinner } from '@/app/components/ui/spinner';
import { PasteChip } from './message-area/sent-paste-chip';
import { formatPasteCount } from '../utils/paste-attachment';
import type { UploadedFile } from '../types';
import {
  ATTACHMENT_CHIP_MAX_WIDTH,
  AttachmentRemoveButton,
  useRevealOnHoverOrFocus,
} from './selected-collections';

interface PastedTextChipProps {
  file: UploadedFile;
  onPreview: () => void;
  onRemove: () => void;
  onRetry: () => void;
}

/**
 * Composer chip for a large clipboard paste turned into a text attachment (`file.source === 'paste-text'`):
 * the same 28px chip as a selected source, with the paste's size, opening the reader on click.
 */
export function PastedTextChip({ file, onPreview, onRemove, onRetry }: PastedTextChipProps) {
  const { t } = useTranslation();
  const { revealed, handlers } = useRevealOnHoverOrFocus();
  const label = t('chat.attachments.pastedText', { defaultValue: 'Pasted text' });
  const metaLabel =
    file.pasteCharCount !== undefined && file.pasteLineCount !== undefined
      ? t('chat.attachments.pasteMeta', {
          defaultValue: '{{count}} lines · {{chars}} chars',
          defaultValue_one: '{{count}} line · {{chars}} chars',
          chars: formatPasteCount(file.pasteCharCount),
          count: file.pasteLineCount,
        })
      : undefined;
  const isError = file.status === 'error';
  const meta = isError
    ? file.errorMessage || t('chat.attachments.uploadFailed', { defaultValue: 'Upload failed' })
    : metaLabel;
  const accessibleName = meta
    ? t('chat.attachments.pasteChipLabel', { defaultValue: '{{label}}, {{meta}}. Open to read.', label, meta })
    : label;

  return (
    <Box
      {...handlers}
      style={{ position: 'relative', flexShrink: 0, maxWidth: ATTACHMENT_CHIP_MAX_WIDTH }}
    >
      <Flex align="center" gap="1">
        <PasteChip icon="content_paste" label={label} meta={meta} name={accessibleName} onOpen={onPreview} failed={isError}>
          {file.status === 'uploading' && (
            <Spinner
              size={14}
              thickness={1.5}
              color="var(--text-secondary)"
              ariaLabel={t('chat.attachments.uploadingNamed', { defaultValue: 'Uploading pasted text' })}
            />
          )}
        </PasteChip>
        {isError && (
          <IconButton
            intent="dangerGhost"
            size="sm"
            icon="refresh"
            tooltip={t('chat.attachments.retry', { defaultValue: 'Retry upload' })}
            onClick={onRetry}
            aria-label={t('chat.attachments.retry', { defaultValue: 'Retry upload' })}
          />
        )}
      </Flex>
      <AttachmentRemoveButton
        label={t('chat.attachments.removePastedText', { defaultValue: 'Remove pasted text' })}
        onRemove={onRemove}
        visible={revealed}
      />
    </Box>
  );
}
