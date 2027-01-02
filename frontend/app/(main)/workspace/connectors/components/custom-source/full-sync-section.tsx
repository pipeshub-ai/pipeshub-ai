'use client';

import React, { useState } from 'react';
import useSWR from 'swr';
import { useTranslation } from 'react-i18next';
import { Button, Callout, Flex } from '@radix-ui/themes';
import { ConfirmationDialog } from '@/app/(main)/workspace/components/confirmation-dialog';
import { LoadingButton } from '@/app/components/ui/loading-button';
import { SWR_NS } from '@/lib/api/swr-cache';
import { useToastStore } from '@/lib/store/toast-store';
import { toastApiFailure } from '@/lib/api/error-toast';
import type { ProcessedError } from '@/lib/api/api-error';
import { CustomSourceApi } from './api';

const K = 'workspace.customSources.fullSync';
const REASONS = ['source_empty', 'counts_mismatch', 'too_many_deletes'];

/** Shown only while a full sync waits for a decision or after one failed; an answer that could not be read shows nothing. */
export function FullSyncSection({ sourceId, readOnly = false }: { sourceId: string; readOnly?: boolean }) {
  const { t } = useTranslation();
  const addToast = useToastStore((s) => s.addToast);
  const { data, mutate } = useSWR([SWR_NS.customSources, 'full-sync', sourceId], () =>
    CustomSourceApi.fullSync(sourceId),
  );
  // The hold the dialog was opened for: what is read meanwhile may be another one, which nobody was asked about.
  const [asking, setAsking] = useState<string | null>(null);
  const [busy, setBusy] = useState<'approve' | 'reject' | null>(null);
  const hold = data?.hold;
  if (!hold) {
    return data?.failed ? (
      <Callout.Root color="red" size="1" data-testid="custom-source-failed-sync">
        <Callout.Text weight="medium">{t(`${K}.failedTitle`)}</Callout.Text>
        <Callout.Text>{t(`${K}.failedText`)}</Callout.Text>
      </Callout.Root>
    ) : null;
  }

  const decide = async (decision: 'approve' | 'reject', holdId: string) => {
    setBusy(decision);
    try {
      const state = await CustomSourceApi.decideHeldSync(sourceId, holdId, decision);
      if (state === 'stopped') addToast({ variant: 'error', title: t(`${K}.stopped`) });
      else addToast({ variant: 'success', title: t(`${K}.${decision === 'approve' ? 'approvedToast' : 'rejectedToast'}`) });
    } catch (failure) {
      if ((failure as ProcessedError).statusCode === 409) addToast({ variant: 'error', title: t(`${K}.changed`) });
      else toastApiFailure(failure, t(`${K}.failed`));
    } finally {
      setAsking(null);
      setBusy(null);
      await mutate();
    }
  };

  return (
    <Callout.Root color="amber" size="1" data-testid="custom-source-held-sync">
      <Callout.Text weight="medium">{t(`${K}.title`)}</Callout.Text>
      <Callout.Text>{t(`${K}.${REASONS.includes(hold.reason) ? hold.reason : 'too_many_deletes'}`)}</Callout.Text>
      <Callout.Text>{t(`${K}.notSent`, { ...hold.notSeen })}</Callout.Text>
      {hold.badIds?.length ? (
        <Callout.Text style={{ overflowWrap: 'anywhere' }}>{t(`${K}.badIds`, { ids: hold.badIds.join(', ') })}</Callout.Text>
      ) : null}
      {readOnly ? (
        <Callout.Text>{t(`${K}.decideLater`)}</Callout.Text>
      ) : (
        <Flex gap="2" wrap="wrap">
          <LoadingButton
            size="1" variant="outline" color="gray" className="touch-hit"
            loading={busy === 'reject'} disabled={busy !== null} onClick={() => void decide('reject', hold.holdId)}
          >
            {t(`${K}.keep`)}
          </LoadingButton>
          <Button size="1" className="touch-hit" disabled={busy !== null} onClick={() => setAsking(hold.holdId)}>
            {t(`${K}.remove`)}
          </Button>
        </Flex>
      )}
      <ConfirmationDialog
        open={asking !== null}
        onOpenChange={(open) => {
          if (!open && busy === null) setAsking(null);
        }}
        title={t(`${K}.confirmTitle`)}
        message={t(`${K}.confirmMessage`)}
        confirmLabel={t(`${K}.remove`)}
        confirmLoadingLabel={t('action.processing')}
        isLoading={busy === 'approve'}
        onConfirm={() => asking && void decide('approve', asking)}
      />
    </Callout.Root>
  );
}
