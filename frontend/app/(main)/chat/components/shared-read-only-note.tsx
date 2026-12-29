'use client';

import { Flex, Text } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import type { SharedByInfo } from '../types';

/** The sharer's name as the detail gives it; the server sends their id when it has no name for them. */
export function sharerName(sharedBy: SharedByInfo | undefined): string | null {
  const name = sharedBy?.name?.trim();
  return name && name !== sharedBy?.userId ? name : null;
}

/**
 * In the composer's place in a chat shared with the viewer that they can't reply to: who shared it, and New chat. A
 * solid box, as a group chat's notes over the composer: the answer it sits under never shows through it.
 */
export function SharedReadOnlyNote({ ownerName, onNewChat }: { ownerName: string | null; onNewChat(): void }) {
  const { t } = useTranslation();
  return (
    <Flex justify="center" style={{ width: '100%' }}>
      <Flex
        data-testid="shared-read-only-note"
        align="center"
        justify="center"
        gap="3"
        wrap="wrap"
        style={{
          maxWidth: '100%',
          padding: 'var(--space-2) var(--space-3)',
          backgroundColor: 'var(--surface-subtle)',
          border: '1px solid var(--border-default)',
          borderRadius: 'var(--radius-3)',
        }}
      >
        <Flex align="center" gap="2">
          <span aria-hidden style={{ display: 'inline-flex', flexShrink: 0 }}>
            <MaterialIcon name="lock" size={14} color="var(--text-secondary)" />
          </span>
          <Text role="status" size="1" style={{ color: 'var(--text-secondary)' }}>
            {ownerName ? t('chat.sharedReadOnlyBy', { name: ownerName }) : t('chat.sharedReadOnly')}
          </Text>
        </Flex>
        <Button intent="secondary" size="sm" className="touch-size" onClick={onNewChat}>
          {t('chat.newChat')}
        </Button>
      </Flex>
    </Flex>
  );
}
