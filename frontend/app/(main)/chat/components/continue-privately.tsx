'use client';

import { useEffect, useRef, useState } from 'react';
import { Flex, Text } from '@radix-ui/themes';
import { AppDialog } from '@/app/components/ui/app-dialog';
import { Notice } from '@/app/components/ui/notice';
import { Button } from '@/app/components/ui/button';
import { useTranslation } from 'react-i18next';
import { useCommandStore } from '@/lib/store/command-store';
import { ChatApi } from '../api';
import { BUILTIN_BUS } from '../builtin-commands';

const LIST_STYLE: React.CSSProperties = { margin: 0, paddingLeft: 'var(--space-5)' };

interface ContinuePrivatelyProps {
  conversationId: string;
  /** The owner's copy also takes the conversation's workspace files. */
  isOwner: boolean;
  /** Opens the private copy once it exists. */
  onContinued: (conversationId: string) => void;
  /** `own`: the owner's own chat, forked by `/fork` only (no header button, no other people's turns). */
  mode?: ForkMode;
  /** An agent conversation is forked through its agent's route. */
  agentKey?: string | null;
}

export type ForkMode = 'shared' | 'own';

/**
 * Where a fork can start: any participant of a shared non-agent chat ("Continue privately"), and the owner of
 * any of their own chats, agent or not (`/fork`). The server takes both (owner or participant).
 */
export function forkMode(chat: {
  served: boolean;
  conversationId: string | null;
  isOwner: boolean | null;
  isShared: boolean;
  agentThread: boolean;
}): ForkMode | null {
  if (!chat.served || !chat.conversationId) return null;
  if (chat.isShared && !chat.agentThread) return 'shared';
  return chat.isOwner === true ? 'own' : null;
}

const newRequestKey = (): string =>
  typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function'
    ? crypto.randomUUID()
    : `fork-${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;

/**
 * "Continue privately" (SS3): copies a shared conversation into one only the
 * caller sees. The confirmation says what is copied; one request key per
 * confirmation, so a double click or a retry opens the same copy.
 */
export function ContinuePrivately({
  conversationId,
  isOwner,
  onContinued,
  mode = 'shared',
  agentKey,
}: ContinuePrivatelyProps) {
  const own = mode === 'own';
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  const requestKey = useRef<string | null>(null);

  const openDialog = () => {
    requestKey.current = newRequestKey();
    setFailed(false);
    setOpen(true);
  };
  // `/fork` (SLASH2) opens this same confirmation; while this is not mounted, `/fork` is greyed out.
  const openRef = useRef(openDialog);
  openRef.current = openDialog;
  useEffect(() => {
    const { register, unregister } = useCommandStore.getState();
    register(BUILTIN_BUS.continuePrivately, () => openRef.current());
    return () => unregister(BUILTIN_BUS.continuePrivately);
  }, []);

  const confirm = async () => {
    if (busy || requestKey.current === null) return;
    setBusy(true);
    setFailed(false);
    try {
      const { conversationId: copy } = await ChatApi.continuePrivately(conversationId, requestKey.current, agentKey ?? undefined);
      setOpen(false);
      onContinued(copy);
    } catch {
      setFailed(true);
    } finally {
      setBusy(false);
    }
  };

  const copied = [
    t('chat.continuePrivately.copiesYourTurns'),
    t('chat.continuePrivately.copiesSources'),
    ...(own ? [] : [t('chat.continuePrivately.copiesOthersTurns')]),
    ...(isOwner ? [t('chat.continuePrivately.copiesWorkspace')] : []),
  ];

  return (
    <>
      {!own && (
        <Button intent="quiet" size="sm" icon="lock" onClick={openDialog}>
          {t('chat.continuePrivately.action')}
        </Button>
      )}
      <AppDialog
        open={open}
        onOpenChange={setOpen}
        busy={busy}
        title={t(own ? 'chat.continuePrivately.forkTitle' : 'chat.continuePrivately.title')}
        description={t(own ? 'chat.continuePrivately.forkDescription' : 'chat.continuePrivately.description')}
        footer={
          <>
            <Button intent="secondary" onClick={() => setOpen(false)} disabled={busy}>
              {t('action.cancel')}
            </Button>
            <Button onClick={confirm} loading={busy} loadingLabel={t('chat.continuePrivately.working')}>
              {t(own ? 'chat.continuePrivately.forkConfirm' : 'chat.continuePrivately.confirm')}
            </Button>
          </>
        }
      >
        <Flex direction="column" gap="2">
          <Text size="2" weight="medium">
            {t('chat.continuePrivately.copiedHeading')}
          </Text>
          <Text size="2" asChild>
            <ul style={LIST_STYLE}>
              {copied.map((line) => (
                <li key={line}>{line}</li>
              ))}
            </ul>
          </Text>
          <Text size="2" weight="medium" mt="2">
            {t('chat.continuePrivately.notCopiedHeading')}
          </Text>
          <Text size="2" asChild>
            <ul style={LIST_STYLE}>
              {!own && <li>{t('chat.continuePrivately.othersBecomePlaceholders')}</li>}
              <li>{t('chat.continuePrivately.noToolResults')}</li>
            </ul>
          </Text>
          {failed && (
            <Notice tone="danger" role="alert" mt="2">
              {t('chat.continuePrivately.failed')}
            </Notice>
          )}
        </Flex>
      </AppDialog>
    </>
  );
}
