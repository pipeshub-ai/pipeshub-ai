'use client';

import { useEffect } from 'react';
import { createPortal } from 'react-dom';
import { useTranslation } from 'react-i18next';
import { Box, Button, Flex, Text, Theme } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { ChatApi } from '@/app/(main)/chat/api';
import { keepHeldQuestion } from '@/app/(main)/chat/utils/queued-send';
import { selectIsAdmin, useUserStore } from '@/lib/store/user-store';
import { useSetupRequiredStore, type HeldQuestion, type SetupKind } from '@/lib/store/setup-required-store';

const ICON: Record<SetupKind, string> = { llm: 'memory', embedding: 'hub', storage: 'folder', smtp: 'mail' };

/** How often a question that waits for someone else to set up a model looks for one. */
const MODEL_CHECK_MS = 30_000;

/** Whether this person may use one of the models: a model can be limited to groups they are not in. */
async function hasUsableModel(): Promise<boolean> {
  const { models } = await ChatApi.fetchOrgLlmCatalog({ suppressErrorToast: true });
  if (models.length === 0) return false;
  const { group } = await ChatApi.fetchUnavailableModels();
  return models.some((m) => !group.has(m.modelKey));
}

/** Someone else sets the model up, in their own browser: ask the server until there is one. */
function WaitForModel() {
  const resolve = useSetupRequiredStore((s) => s.resolve);
  useEffect(() => {
    let live = true;
    const check = () => {
      if (document.hidden) return;
      hasUsableModel().then(
        (usable) => {
          if (live && usable) resolve(['llm']);
        },
        // Not known this time: the next check asks again.
        () => {},
      );
    };
    check();
    const timer = setInterval(check, MODEL_CHECK_MS);
    document.addEventListener('visibilitychange', check);
    return () => {
      live = false;
      clearInterval(timer);
      document.removeEventListener('visibilitychange', check);
    };
  }, [resolve]);
  return null;
}

/**
 * Says what the last refused action needs, above the composer or floating at the foot of the page.
 * An admin gets the panel that fixes it; a member (or a role not yet known) is told to ask one.
 * A held chat question can be asked again from here, once there is a model to answer it.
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
  // What an admin can set up comes first.
  const kind = (isAdmin ? waiting.find((k) => !locked.includes(k)) : undefined) ?? waiting[0];
  // Nothing left to set up: only the question is left to ask.
  if (!kind && !asking) return null;
  // Some settings are out of this admin's hands.
  const isLocked = isAdmin && kind !== undefined && locked.includes(kind);
  const lockedTitle = kind === 'embedding' ? 'setupRequired.embedding.lockedTitle' : 'setupRequired.managed.title';
  const lockedBody = kind === 'embedding' ? 'setupRequired.embedding.lockedBody' : 'setupRequired.managed.body';
  const opens = isAdmin && !isLocked ? kind : undefined;
  // A member cannot set anything up. Only a missing model is named: it is what an admin has to be asked for.
  const forMember = !isAdmin && kind !== undefined;
  // A later refusal for something else does not end the question's own wait.
  const waitsForModel = asking !== null && (kind === 'llm' || heldNeeds.includes('llm')) && !opens;
  const heldLine = asking
    ? t('setupRequired.held', {
        question: asking.question || (asking.attachments ?? []).map((a) => a.recordName).join(', '),
      })
    : '';
  const memberLine = forMember ? t(waitsForModel && kind === 'llm' ? 'setupRequired.member.llm.body' : 'setupRequired.member.body') : '';
  const title = forMember
    ? t(kind === 'llm' ? 'setupRequired.member.llm.title' : 'setupRequired.member.title')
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
      {waitsForModel ? <WaitForModel /> : null}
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
            {title}
          </Text>
          <Text size="1" color="gray">
            {body}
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
          {asking && !waitsForModel && (!kind || !isAdmin || (isLocked && kind !== 'embedding')) && onAskAgain && (!shownSlotId || shownSlotId === asking.slotId) ? (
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
          {opens ? (
            <Button size="3" onClick={() => openPanel(opens)}>
              {t(`setupRequired.${opens}.action`)}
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
