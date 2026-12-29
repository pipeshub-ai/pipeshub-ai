'use client';

import React, { useState } from 'react';
import useSWR from 'swr';
import { useTranslation } from 'react-i18next';
import { Button, Flex, Text } from '@radix-ui/themes';
import { ConfirmationDialog } from '@/app/(main)/workspace/components/confirmation-dialog';
import { SettingsSection } from '@/app/(main)/workspace/components/settings-section';
import { ListSkeleton } from '@/app/components/ui/list-skeleton';
import { LoadingButton } from '@/app/components/ui/loading-button';
import { toastApiFailure } from '@/lib/api/error-toast';
import { SWR_NS } from '@/lib/api/swr-cache';
import { formatDateTime } from '@/lib/utils/formatters';
import { CustomSourceApi, type NewIngestCredential } from './api';
import { HowToSend } from './how-to-send';
import { SecretDialog } from './secret-dialog';
import { ReadFailed } from './shared';

type Asking = { kind: 'renew' } | { kind: 'revoke'; clientId: string } | null;

/** `readOnly`: the Labs switch is off, so a credential can be revoked but none made. */
export function CredentialSection({ sourceId, readOnly = false }: { sourceId: string; readOnly?: boolean }) {
  const { t } = useTranslation();
  const { data, error, mutate } = useSWR([SWR_NS.customSources, 'credentials', sourceId], () =>
    CustomSourceApi.listCredentials(sourceId),
  );
  // Component state only: gone when the dialog closes or the page is left.
  const [made, setMade] = useState<NewIngestCredential | null>(null);
  const [asking, setAsking] = useState<Asking>(null);
  const [busy, setBusy] = useState(false);
  const [createFailed, setCreateFailed] = useState(false);

  const create = async (renewing: boolean) => {
    setBusy(true);
    setCreateFailed(false);
    try {
      // Another admin may have made one since this page was read: making one now would stop it, unasked.
      if (!renewing && (await CustomSourceApi.listCredentials(sourceId)).length > 0) return;
      setMade(await CustomSourceApi.createCredential(sourceId));
    } catch {
      setCreateFailed(true);
    } finally {
      setAsking(null);
      setBusy(false);
      // Also after a failure: the old credential may be gone.
      void mutate();
    }
  };

  const revoke = async (clientId: string) => {
    setBusy(true);
    try {
      await CustomSourceApi.revokeCredential(sourceId, clientId);
    } catch (failure) {
      toastApiFailure(failure, t('workspace.customSources.credential.revokeFailed'));
    } finally {
      setAsking(null);
      setBusy(false);
      void mutate();
    }
  };

  return (
    <SettingsSection
      title={t('workspace.customSources.credential.title')}
      description={t('workspace.customSources.credential.description')}
    >
      {error && !data ? (
        <ReadFailed error={error} onRetry={() => void mutate()} />
      ) : !data ? (
        <ListSkeleton variant="two-line" count={1} />
      ) : data.length === 0 ? (
        <Flex direction="column" gap="3" align="start">
          <Text size="2" style={{ color: 'var(--gray-11)' }}>
            {t('workspace.customSources.credential.none')}
          </Text>
          {readOnly ? null : (
            <LoadingButton loading={busy} onClick={() => void create(false)}>
              {t('workspace.customSources.credential.create')}
            </LoadingButton>
          )}
        </Flex>
      ) : (
        <Flex direction="column" gap="4" style={{ minWidth: 0 }}>
          {data.map((credential) => (
            <Flex key={credential.clientId} justify="between" align="center" wrap="wrap" gap="3">
              <Flex direction="column" gap="1" style={{ minWidth: 0 }}>
                <Text size="2" weight="medium" style={{ overflowWrap: 'anywhere' }}>
                  {credential.clientId}
                </Text>
                <Text size="1" style={{ color: 'var(--gray-11)' }}>
                  {t('workspace.customSources.credential.createdAt', { date: formatDateTime(credential.createdAt) })}
                </Text>
                {credential.lastUsedAt ? (
                  <Text size="1" style={{ color: 'var(--gray-11)' }}>
                    {t('workspace.customSources.credential.lastUsedAt', { date: formatDateTime(credential.lastUsedAt) })}
                  </Text>
                ) : null}
              </Flex>
              <Flex gap="2">
                {readOnly ? null : (
                  <Button variant="soft" color="gray" disabled={busy} onClick={() => setAsking({ kind: 'renew' })}>
                    {t('workspace.customSources.credential.renew')}
                  </Button>
                )}
                <Button
                  variant="soft"
                  color="red"
                  disabled={busy}
                  onClick={() => setAsking({ kind: 'revoke', clientId: credential.clientId })}
                >
                  {t('workspace.customSources.credential.revoke')}
                </Button>
              </Flex>
            </Flex>
          ))}
          {readOnly ? null : <HowToSend sourceId={sourceId} clientId={data[0].clientId} />}
        </Flex>
      )}
      {createFailed ? (
        <Text size="2" role="alert" style={{ color: 'var(--red-11)' }}>
          {t('workspace.customSources.credential.createFailed')}
        </Text>
      ) : null}

      <ConfirmationDialog
        open={asking !== null}
        onOpenChange={(open) => {
          if (!open && !busy) setAsking(null);
        }}
        title={t(asking?.kind === 'revoke' ? 'workspace.customSources.credential.revokeTitle' : 'workspace.customSources.credential.renewTitle')}
        message={t(asking?.kind === 'revoke' ? 'workspace.customSources.credential.revokeMessage' : 'workspace.customSources.credential.renewMessage')}
        confirmLabel={t(asking?.kind === 'revoke' ? 'workspace.customSources.credential.revoke' : 'workspace.customSources.credential.renew')}
        confirmLoadingLabel={t('action.processing')}
        isLoading={busy}
        onConfirm={() => void (asking?.kind === 'revoke' ? revoke(asking.clientId) : create(true))}
      />
      <SecretDialog sourceId={sourceId} credential={made} onClose={() => setMade(null)} />
    </SettingsSection>
  );
}
