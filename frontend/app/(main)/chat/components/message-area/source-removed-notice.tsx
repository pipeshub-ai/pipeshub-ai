'use client';

import React from 'react';
import { Flex, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';

export type SourceRemovedScope = 'part' | 'whole';

/** The saved answer's `sourceRemoved` flag: what a deleted record's redaction removed from it, or null. */
export function sourceRemovedOf(value: unknown): SourceRemovedScope | null {
  const scope = (value as { scope?: unknown } | null | undefined)?.scope;
  return scope === 'part' || scope === 'whole' ? scope : null;
}

/** Above an answer a deleted record's text left: what went, in the reader's language (the server stores no words). */
export function SourceRemovedNotice({ scope }: { scope: SourceRemovedScope }) {
  const { t } = useTranslation();
  return (
    <Flex
      role="note"
      data-testid="source-removed-notice"
      data-scope={scope}
      align="start"
      gap="1"
      style={{
        marginBottom: 'var(--space-3)',
        padding: 'var(--space-2) var(--space-3)',
        borderRadius: 'var(--radius-3)',
        border: '1px solid var(--slate-a5)',
        backgroundColor: 'var(--slate-a2)',
        alignSelf: 'flex-start',
        maxWidth: '100%',
      }}
    >
      <MaterialIcon name="delete" size={14} color="var(--slate-11)" style={{ marginTop: 2, flexShrink: 0 }} />
      <Text size="2" style={{ color: 'var(--slate-12)' }}>
        {t(scope === 'whole' ? 'chat.sourceRemoved.whole' : 'chat.sourceRemoved.part')}
      </Text>
    </Flex>
  );
}
