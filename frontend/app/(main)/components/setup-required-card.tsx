'use client';

import Link from 'next/link';
import { useTranslation } from 'react-i18next';
import { Box, Button, Flex, Text } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { selectIsAdmin, useUserStore } from '@/lib/store/user-store';
import { useSetupRequiredStore, type SetupKind } from '@/lib/store/setup-required-store';

/** Where an admin sets each one up. */
const SETTINGS: Record<SetupKind, string | null> = {
  llm: '/workspace/ai-models',
  embedding: '/workspace/ai-models',
  storage: '/workspace/storage',
  smtp: '/workspace/mail',
};

const ICON: Record<SetupKind, string> = { llm: 'memory', embedding: 'hub', storage: 'folder', smtp: 'mail' };

/**
 * Says what the last refused action needs, above the composer or floating at the foot of the page.
 * An admin gets the settings page that fixes it; a member (or a role not yet known) is told to ask one.
 * A held chat question can be asked again from here.
 */
export function SetupRequiredCard({
  floating = false,
  onAskAgain,
}: {
  floating?: boolean;
  onAskAgain?: (question: string, slotId: string) => void;
}) {
  const { t } = useTranslation();
  const missing = useSetupRequiredStore((s) => s.missing);
  const held = useSetupRequiredStore((s) => s.held);
  const composers = useSetupRequiredStore((s) => s.composers);
  const dismiss = useSetupRequiredStore((s) => s.dismiss);
  const isAdmin = useUserStore(selectIsAdmin) === true;
  const kind = missing[0];
  if (!kind || (floating && composers > 0)) return null;
  const href = isAdmin ? SETTINGS[kind] : null;
  const body = held ? t('setupRequired.held', { question: held.question }) : t(`setupRequired.${kind}.body`);

  return (
    <Box
      role="status"
      style={{
        ...(floating
          ? { position: 'fixed', bottom: 'var(--space-5)', left: '50%', transform: 'translateX(-50%)', zIndex: 50 }
          : { marginBottom: 'var(--space-2)' }),
        width: floating ? 'min(720px, calc(100vw - var(--space-6)))' : '100%',
        boxSizing: 'border-box',
        padding: 'var(--space-3)',
        background: 'var(--color-panel-solid)',
        border: '1px solid var(--olive-6)',
        borderRadius: 'var(--radius-3)',
        boxShadow: 'var(--shadow-4)',
      }}
    >
      <Flex align="center" gap="3" wrap="wrap">
        <Flex
          align="center"
          justify="center"
          style={{ width: 32, height: 32, flexShrink: 0, borderRadius: 'var(--radius-2)', background: 'var(--olive-3)' }}
        >
          <MaterialIcon name={ICON[kind]} size={18} color="var(--accent-11)" />
        </Flex>
        <Flex direction="column" gap="1" style={{ flex: '1 1 240px', minWidth: 0 }}>
          <Text size="2" weight="medium">
            {t(`setupRequired.${kind}.title`)}
          </Text>
          <Text size="1" color="gray">
            {body}
            {isAdmin ? null : ` ${t('setupRequired.askAdmin')}`}
          </Text>
        </Flex>
        <Flex gap="2" wrap="wrap">
          <Button size="3" variant="soft" color="gray" onClick={dismiss}>
            {t('setupRequired.dismiss')}
          </Button>
          {held && onAskAgain ? (
            <Button
              size="3"
              variant="outline"
              onClick={() => {
                dismiss();
                onAskAgain(held.question, held.slotId);
              }}
            >
              {t('setupRequired.askAgain')}
            </Button>
          ) : null}
          {href ? (
            <Button size="3" asChild>
              <Link href={href}>{t(`setupRequired.${kind}.action`)}</Link>
            </Button>
          ) : null}
        </Flex>
      </Flex>
    </Box>
  );
}
