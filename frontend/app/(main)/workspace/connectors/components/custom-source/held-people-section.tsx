'use client';

import React, { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { AlertDialog, Badge, Button, Flex, Text } from '@radix-ui/themes';
import { ConfirmationDialog } from '@/app/(main)/workspace/components/confirmation-dialog';
import { SettingsSection } from '@/app/(main)/workspace/components/settings-section';
import { ListSkeleton } from '@/app/components/ui/list-skeleton';
import { LoadingButton } from '@/app/components/ui/loading-button';
import { useToastStore } from '@/lib/store/toast-store';
import { toastApiFailure } from '@/lib/api/error-toast';
import { CustomSourceApi, type HeldEmail } from './api';
import { ReadFailed } from './shared';
import { usePaged } from './use-paged';

export function HeldPeopleSection({ sourceId, readOnly = false }: { sourceId: string; readOnly?: boolean }) {
  const { t } = useTranslation();
  const addToast = useToastStore((s) => s.addToast);
  const list = usePaged('held', sourceId, (cursor) => CustomSourceApi.heldEmails(sourceId, cursor));
  const [asking, setAsking] = useState<HeldEmail | null>(null);
  const [busy, setBusy] = useState(false);

  const confirm = async (held: HeldEmail) => {
    const { email } = held;
    setBusy(true);
    try {
      // Only an answer that says it was applied is told as a success.
      const result = await CustomSourceApi.confirmHeldEmail(sourceId, held);
      const outcome = result === 'applied' ? 'confirmed' : result === 'checking' ? 'checking' : 'unchanged';
      addToast({
        variant: outcome === 'confirmed' ? 'success' : 'info',
        title: t(`workspace.customSources.held.${outcome}`, { email }),
      });
    } catch (error) {
      toastApiFailure(error, t('workspace.customSources.held.confirmFailed'));
    } finally {
      setAsking(null);
      setBusy(false);
      list.reload();
    }
  };

  return (
    <SettingsSection
      title={t('workspace.customSources.held.title')}
      description={t('workspace.customSources.held.description')}
    >
      {list.error && (!list.items || (list.items.length === 0 && !list.hasMore)) ? (
        <ReadFailed error={list.error} onRetry={list.reload} />
      ) : !list.items ? (
        <ListSkeleton variant="two-line" count={2} />
      ) : list.items.length === 0 && !list.hasMore ? (
        <Text size="2" style={{ color: 'var(--gray-11)' }}>
          {t('workspace.customSources.held.none')}
        </Text>
      ) : (
        <Flex direction="column" gap="3" align="stretch">
          {list.items.map((held) => (
            <Flex key={held.email} justify="between" align="center" wrap="wrap" gap="2">
              <Flex align="center" wrap="wrap" gap="2" style={{ minWidth: 0 }}>
                <Text size="2" style={{ overflowWrap: 'anywhere' }}>
                  {held.email}
                </Text>
                <Badge color={held.released ? 'amber' : 'gray'} variant="soft">
                  {t(held.released ? 'workspace.customSources.held.needsConfirmation' : 'workspace.customSources.held.notJoined')}
                </Badge>
              </Flex>
              {held.released && !readOnly ? (
                <Button
                  size="1"
                  variant="soft"
                  className="touch-hit"
                  disabled={busy}
                  aria-label={t('workspace.customSources.held.confirmNamed', { email: held.email })}
                  onClick={() => setAsking(held)}
                >
                  {t('workspace.customSources.held.confirm')}
                </Button>
              ) : null}
            </Flex>
          ))}
          {list.hasMore ? (
            <Flex>
              <LoadingButton size="1" variant="soft" color="gray" className="touch-hit" loading={list.busy} onClick={list.more}>
                {t('workspace.customSources.showMore')}
              </LoadingButton>
            </Flex>
          ) : null}
          {list.error ? (
            <Text size="2" role="alert" style={{ color: 'var(--red-11)' }}>
              {t('workspace.customSources.moreFailed')}
            </Text>
          ) : null}
        </Flex>
      )}
      <ConfirmationDialog
        open={asking !== null}
        onOpenChange={(open) => {
          if (!open && !busy) setAsking(null);
        }}
        title={t('workspace.customSources.held.confirmTitle')}
        // An address has no place to break, and a long one would push the dialog off a phone's screen.
        message={
          <AlertDialog.Description size="2" style={{ overflowWrap: 'anywhere' }}>
            {t('workspace.customSources.held.confirmMessage', { email: asking?.email ?? '' })}
          </AlertDialog.Description>
        }
        confirmLabel={t('workspace.customSources.held.confirm')}
        confirmLoadingLabel={t('action.processing')}
        confirmVariant="primary"
        isLoading={busy}
        onConfirm={() => asking && void confirm(asking)}
      />
    </SettingsSection>
  );
}
