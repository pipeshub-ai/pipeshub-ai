'use client';

import React from 'react';
import { Flex, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { formatPasteCount } from '../../utils/paste-attachment';
import { ATTACHMENT_CHIP_HEIGHT, ATTACHMENT_CHIP_MAX_WIDTH } from '../selected-collections';

/** Pasted text, or pasted code. */
type QuestionPasteKind = 'text' | 'code';

interface SentPasteChipProps {
  kind: QuestionPasteKind;
  /** Character and line counts, when known; the chip shows them after its label. */
  chars?: number;
  lines?: number;
  onOpen: () => void;
}

/**
 * Pasted material on a sent message: the composer's 28px paste chip without its
 * remove button. Opens the reader.
 */
export function SentPasteChip({ kind, chars, lines, onOpen }: SentPasteChipProps) {
  const { t } = useTranslation();
  const label =
    kind === 'code'
      ? t('chat.question.pastedCode')
      : t('chat.attachments.pastedText', { defaultValue: 'Pasted text' });
  const meta =
    chars !== undefined && lines !== undefined
      ? t('chat.attachments.pasteMeta', { count: lines, chars: formatPasteCount(chars) })
      : undefined;
  const name = meta ? t('chat.attachments.pasteChipLabel', { label, meta }) : label;

  return <PasteChip icon={kind === 'code' ? 'code' : 'content_paste'} label={label} meta={meta} name={name} onOpen={onOpen} />;
}

/** The 28px paste chip itself, as the composer and a sent message both draw it. */
export function PasteChip({
  icon,
  label,
  meta,
  name,
  onOpen,
  failed = false,
  children,
}: {
  icon: string;
  label: string;
  meta?: string;
  name: string;
  onOpen: () => void;
  /** The upload failed: nothing to open, and `meta` says why. */
  failed?: boolean;
  /** After the text: the upload's spinner. */
  children?: React.ReactNode;
}) {
  return (
    <button
      type="button"
      className={failed ? undefined : 'interactive'}
      aria-label={name}
      onClick={onOpen}
      disabled={failed}
      style={{
        display: 'flex',
        alignItems: 'center',
        gap: 'var(--space-2)',
        boxSizing: 'border-box',
        flexShrink: 0,
        height: ATTACHMENT_CHIP_HEIGHT,
        maxWidth: ATTACHMENT_CHIP_MAX_WIDTH,
        minWidth: 0,
        margin: 0,
        paddingBlock: 0,
        paddingLeft: 'calc(var(--space-1) * 1.5)',
        paddingRight: 'calc(var(--space-2) + var(--space-1) / 2)',
        borderRadius: 'var(--radius-3)',
        border: `1px solid ${failed ? 'var(--red-7)' : 'var(--border-strong)'}`,
        background: 'var(--surface-raised)',
      }}
    >
      <Flex
        align="center"
        justify="center"
        aria-hidden
        style={{
          width: 'calc(var(--space-4) + var(--space-1) / 2)',
          height: 'calc(var(--space-4) + var(--space-1) / 2)',
          borderRadius: 'var(--radius-2)',
          background: 'var(--fill-muted)',
          flexShrink: 0,
        }}
      >
        <MaterialIcon name={icon} size={12} color="var(--text-secondary)" />
      </Flex>
      <Text size="1" weight="medium" truncate style={{ color: 'var(--text-primary)' }}>
        {label}
      </Text>
      {meta && (
        <Text size="1" truncate style={{ color: failed ? 'var(--red-11)' : 'var(--text-secondary)', minWidth: 0 }}>
          {meta}
        </Text>
      )}
      {children}
    </button>
  );
}
