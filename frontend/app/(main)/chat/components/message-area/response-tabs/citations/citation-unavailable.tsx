'use client';

import React from 'react';
import { Flex, Text } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { useTranslation } from 'react-i18next';

interface UnavailableProps {
  chunkIndex: number;
  /** The record was deleted, rather than withheld from this viewer. */
  deleted?: boolean;
}

/** What an unavailable citation says, and its icon: a deleted record never reads as an access problem. */
function useUnavailableLabel(deleted: boolean): { label: string; icon: string } {
  const { t } = useTranslation();
  return deleted
    ? { label: t('chat.citationDeleted'), icon: 'delete' }
    : { label: t('chat.citationUnavailable'), icon: 'lock' };
}

/**
 * A citation of a source the viewer of a shared conversation cannot read, or of a deleted record.
 * Only its number is known; nothing about the record is shown or linked.
 */
export function CitationUnavailableBadge({ chunkIndex, deleted = false }: UnavailableProps) {
  const { label, icon } = useUnavailableLabel(deleted);
  return (
    <Flex
      as="span"
      align="center"
      gap="1"
      data-testid="citation-unavailable"
      data-deleted={deleted || undefined}
      title={label}
      style={{
        display: 'inline-flex',
        backgroundColor: 'var(--slate-a2)',
        border: '1px dashed var(--slate-a6)',
        padding: '2px var(--space-1)',
        borderRadius: 'var(--radius-1)',
        verticalAlign: 'middle',
        marginLeft: 'var(--space-1)',
        marginRight: '2px',
        minHeight: 'var(--space-5)',
      }}
    >
      <MaterialIcon name={icon} size={12} color="var(--slate-11)" />
      <Text size="1" style={{ color: 'var(--slate-11)', lineHeight: 1 }}>
        {label}
      </Text>
      <Text size="1" weight="medium" style={{ color: 'var(--slate-11)', lineHeight: 1 }}>
        {chunkIndex}
      </Text>
    </Flex>
  );
}

/** The Citations tab row of an unavailable source. */
export function CitationUnavailableCard({ chunkIndex, deleted = false }: UnavailableProps) {
  const { label, icon } = useUnavailableLabel(deleted);
  return (
    <Flex
      align="center"
      gap="2"
      data-testid="citation-unavailable-card"
      data-deleted={deleted || undefined}
      style={{
        padding: 'var(--space-3)',
        border: '1px dashed var(--slate-a6)',
        borderRadius: 'var(--radius-2)',
        backgroundColor: 'var(--slate-a2)',
      }}
    >
      <Text size="1" weight="medium" style={{ color: 'var(--slate-11)' }}>
        {chunkIndex}
      </Text>
      <MaterialIcon name={icon} size={14} color="var(--slate-11)" />
      <Text size="2" style={{ color: 'var(--slate-11)' }}>
        {label}
      </Text>
    </Flex>
  );
}
