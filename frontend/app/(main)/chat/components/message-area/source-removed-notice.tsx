'use client';

import React from 'react';
import { Flex, Text } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';

/** The saved answer's `sourceRemoved` flag: only `true` marks an answer removed (an older object value does not). */
export function sourceRemovedOf(value: unknown): boolean {
  return value === true;
}

/**
 * In place of an answer removed because a file it used was deleted: one line in the reader's language (the server
 * stores no words), and Ask again where the chat allows it.
 */
export function SourceRemovedNotice({
  onAskAgain,
  askAgainDisabled = false,
}: {
  onAskAgain?: () => void;
  askAgainDisabled?: boolean;
}) {
  const { t } = useTranslation();
  return (
    <Flex
      role="note"
      data-testid="source-removed-notice"
      align="center"
      gap="3"
      wrap="wrap"
      style={{ marginBottom: 'var(--space-3)', maxWidth: '100%' }}
    >
      <Flex align="start" gap="1">
        <MaterialIcon name="info" size={14} color="var(--text-secondary)" style={{ marginTop: 2, flexShrink: 0 }} />
        <Text size="2" style={{ color: 'var(--text-secondary)' }}>
          {t('chat.sourceRemoved.notice')}
        </Text>
      </Flex>
      {onAskAgain && (
        <Button intent="accent" size="sm" className="touch-size" disabled={askAgainDisabled} onClick={onAskAgain}>
          {t('chat.answerHidden.askAgain')}
        </Button>
      )}
    </Flex>
  );
}
