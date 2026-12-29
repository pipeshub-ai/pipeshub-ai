'use client';

import React from 'react';
import { Flex, Text } from '@radix-ui/themes';
import { IconButton } from '@/app/components/ui/icon-button';
import { useTranslation } from 'react-i18next';
import type { ActiveMessageAction } from '@/chat/types';

interface MessageActionIndicatorProps {
  /** The active message action (regenerate or editQuery). */
  action: NonNullable<ActiveMessageAction>;
  onDismiss: () => void;
}

/** What the composer is doing to an earlier message (regenerate, edit), and the way out of it. */
export function MessageActionIndicator({ action, onDismiss }: MessageActionIndicatorProps) {
  const { t } = useTranslation();
  const regenerate = action.type === 'regenerate';

  return (
    <Flex align="center" justify="between" style={{ width: '100%' }}>
      <Text size="2" weight="medium" style={{ color: 'var(--text-primary)', whiteSpace: 'nowrap' }}>
        {regenerate ? t('chat.regenerateResponse', 'Regenerate response') : t('chat.editQuery', 'Edit Query')}
      </Text>
      <IconButton
        icon="close"
        onClick={onDismiss}
        aria-label={
          regenerate
            ? t('chat.cancelRegenerate', 'Cancel regeneration')
            : t('chat.cancelEditQuery', 'Cancel editing')
        }
      />
    </Flex>
  );
}
