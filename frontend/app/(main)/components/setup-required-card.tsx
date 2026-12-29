'use client';

import { createPortal } from 'react-dom';
import { useTranslation } from 'react-i18next';
import { Flex, Text, Theme } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { Card } from '@/app/components/ui/card';
import { IconTile } from '@/app/components/ui/icon-tile';
import { keepHeldQuestion } from '@/app/(main)/chat/utils/queued-send';
import { selectIsAdmin, useUserStore } from '@/lib/store/user-store';
import { useSetupRequiredStore, type HeldQuestion, type SetupKind } from '@/lib/store/setup-required-store';

const ICON: Record<SetupKind, string> = { llm: 'memory', embedding: 'hub', storage: 'folder', smtp: 'mail' };

/**
 * Says what the last refused action needs, above the composer or floating at the foot of the page.
 * An admin gets the panel that fixes it; a member (or a role not yet known) is told to ask one.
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
  const locked = useSetupRequiredStore((s) => s.locked);
  const held = useSetupRequiredStore((s) => s.held);
  const heldNeeds = useSetupRequiredStore((s) => s.heldNeeds);
  const composers = useSetupRequiredStore((s) => s.composers);
  const fromChat = useSetupRequiredStore((s) => s.fromChat);
  const dismiss = useSetupRequiredStore((s) => s.dismiss);
  const panel = useSetupRequiredStore((s) => s.panel);
  const openPanel = useSetupRequiredStore((s) => s.openPanel);
  const isAdmin = useUserStore(selectIsAdmin) === true;
  // The card would sit on top of the panel it opened.
  if (panel) return null;
  // A held question is its chat's: other pages and other chats don't show it.
  if (floating && (composers > 0 || fromChat)) return null;
  // A composer passes the chat it shows, null on a new one; the floating card passes nothing.
  const elsewhere = Boolean(held && shownSlotId !== undefined && held.slotId !== shownSlotId);
  if (fromChat && elsewhere) return null;
  const asking = floating || elsewhere ? null : held;
  // Once the latest refusal is dealt with, the question may still be waiting for its own.
  const waiting = missing.length || !asking ? missing : heldNeeds;
  // What this person can set up comes first.
  const kind = waiting.find((k) => !locked.includes(k)) ?? waiting[0];
  // Nothing left to set up: only the question is left to ask.
  if (!kind && !asking) return null;
  // Some settings are out of this admin's hands.
  const isLocked = isAdmin && kind !== undefined && locked.includes(kind);
  const lockedTitle = kind === 'embedding' ? 'setupRequired.embedding.lockedTitle' : 'setupRequired.managed.title';
  const lockedBody = kind === 'embedding' ? 'setupRequired.embedding.lockedBody' : 'setupRequired.managed.body';
  const opens = isAdmin && !isLocked ? kind : undefined;
  // A member cannot set anything up, and is not told which settings are missing.
  const forMember = !isAdmin && kind !== undefined;
  const heldLine = asking
    ? t('setupRequired.held', {
        question: asking.question || (asking.attachments ?? []).map((a) => a.recordName).join(', '),
      })
    : '';
  const memberLine = forMember ? t('setupRequired.member.body') : '';
  const title = forMember
    ? t('setupRequired.member.title')
    : isLocked
      ? t(lockedTitle)
      : kind
        ? t(`setupRequired.${kind}.title`)
        : t('setupRequired.ready');
  const body = forMember
    ? [heldLine, memberLine].filter(Boolean).join(' ')
    : isLocked
      ? [heldLine, t(lockedBody)].filter(Boolean).join(' ')
      : heldLine || t(`setupRequired.${kind}.body`);

  const node = (
    <Card
      padding="sm"
      role="status"
      className="enter-fade"
      style={{
        ...(floating
          // Above the side panels, where some refused actions are started; below toasts.
          ? { position: 'fixed', bottom: 'var(--space-5)', left: '50%', transform: 'translateX(-50%)', zIndex: 'calc(var(--z-toast) - 1)' }
          : { marginBottom: 'var(--space-2)' }),
        width: floating ? 'min(720px, calc(100vw - var(--space-6)))' : '100%',
        boxShadow: 'var(--shadow-4)',
      }}
    >
      <Flex align="center" gap="3" wrap="wrap">
        <IconTile icon={kind ? ICON[kind] : 'check_circle'} />
        <Flex direction="column" gap="1" style={{ flex: '1 1 240px', minWidth: 0 }}>
          <Text size="2" weight="medium">
            {title}
          </Text>
          <Text size="1" color="gray">
            {body}
          </Text>
        </Flex>
        <Flex gap="2" wrap="wrap">
          <Button
            intent="secondary"
            onClick={() => {
              // Dismissing the card is not throwing the question away.
              if (held) keepHeldQuestion(held);
              dismiss();
            }}
          >
            {t('setupRequired.dismiss')}
          </Button>
          {asking && (!kind || !isAdmin || (isLocked && kind !== 'embedding')) && onAskAgain && (!shownSlotId || shownSlotId === asking.slotId) ? (
            <Button
              intent="secondary"
                onClick={() => {
                if (onAskAgain(asking)) dismiss();
              }}
            >
              {t('setupRequired.askAgain')}
            </Button>
          ) : null}
          {opens ? (
            <Button onClick={() => openPanel(opens)}>
              {t(`setupRequired.${opens}.action`)}
            </Button>
          ) : null}
        </Flex>
      </Flex>
    </Card>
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
