'use client';

import { createPortal } from 'react-dom';
import Link from 'next/link';
import { usePathname } from 'next/navigation';
import { useTranslation } from 'react-i18next';
import { Box, Button, Flex, Text, Theme } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { keepHeldQuestion } from '@/app/(main)/chat/utils/queued-send';
import { selectIsAdmin, useUserStore } from '@/lib/store/user-store';
import { useSetupRequiredStore, type HeldQuestion, type SetupKind } from '@/lib/store/setup-required-store';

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
  shownSlotId,
}: {
  floating?: boolean;
  /** Returns false when nothing was sent, so the card keeps the question. */
  onAskAgain?: (held: HeldQuestion) => boolean;
  shownSlotId?: string | null;
}) {
  const { t } = useTranslation();
  const missing = useSetupRequiredStore((s) => s.missing);
  const held = useSetupRequiredStore((s) => s.held);
  const composers = useSetupRequiredStore((s) => s.composers);
  const fromChat = useSetupRequiredStore((s) => s.fromChat);
  const dismiss = useSetupRequiredStore((s) => s.dismiss);
  const resolve = useSetupRequiredStore((s) => s.resolve);
  const pathname = usePathname();
  const isAdmin = useUserStore(selectIsAdmin) === true;
  const kind = missing[0];
  // A held question is its chat's: other pages and other chats don't show it.
  if (floating && (composers > 0 || fromChat)) return null;
  if (fromChat && held && shownSlotId && held.slotId !== shownSlotId) return null;
  const asking = floating ? null : held;
  // Nothing left to set up: only the question is left to ask.
  if (!kind && !asking) return null;
  const href = isAdmin && kind ? SETTINGS[kind] : null;
  // Already on the page that sets it up: nothing to point at.
  if (floating && href && pathname?.startsWith(href)) return null;
  const body = asking ? t('setupRequired.held', { question: asking.question }) : t(`setupRequired.${kind}.body`);

  const node = (
    <Box
      role="status"
      style={{
        ...(floating
          // Above the side panels (9201), where some refused actions are started; below toasts.
          ? { position: 'fixed', bottom: 'var(--space-5)', left: '50%', transform: 'translateX(-50%)', zIndex: 9300 }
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
          <MaterialIcon name={kind ? ICON[kind] : 'check_circle'} size={18} color="var(--accent-11)" />
        </Flex>
        <Flex direction="column" gap="1" style={{ flex: '1 1 240px', minWidth: 0 }}>
          <Text size="2" weight="medium">
            {kind ? t(`setupRequired.${kind}.title`) : t('setupRequired.ready')}
          </Text>
          <Text size="1" color="gray">
            {body}
            {isAdmin || !kind ? null : ` ${t('setupRequired.askAdmin')}`}
          </Text>
        </Flex>
        <Flex gap="2" wrap="wrap">
          <Button
            size="3"
            variant="soft"
            color="gray"
            onClick={() => {
              // Dismissing the card is not throwing the question away.
              if (held) keepHeldQuestion(held);
              dismiss();
            }}
          >
            {t('setupRequired.dismiss')}
          </Button>
          {asking && onAskAgain && (!shownSlotId || shownSlotId === asking.slotId) ? (
            <Button
              size="3"
              variant="outline"
              onClick={() => {
                if (onAskAgain(asking)) dismiss();
              }}
            >
              {t('setupRequired.askAgain')}
            </Button>
          ) : null}
          {href ? (
            <Button size="3" asChild>
              <Link
                href={href}
                onClick={() => {
                  // Followed: the card is done, unless a chat question still waits behind it.
                  if (!fromChat) resolve(missing);
                }}
              >{t(`setupRequired.${kind}.action`)}</Link>
            </Button>
          ) : null}
        </Flex>
      </Flex>
    </Box>
  );
  if (!floating) return node;
  // The side panels are portalled to the body: inside the app's own stacking context no z-index gets above them.
  return createPortal(
    <Theme appearance="inherit" hasBackground={false}>
      {node}
    </Theme>,
    document.body,
  );
}
