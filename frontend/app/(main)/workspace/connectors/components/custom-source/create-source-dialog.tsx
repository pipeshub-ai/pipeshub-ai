'use client';

import React, { useId, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { FormField, LabeledTextField } from '@/app/(main)/workspace/components/form-field';
import { AppDialog } from '@/app/components/ui/app-dialog';
import { Button } from '@/app/components/ui/button';
import { getUserFacingErrorMessage, type ProcessedError } from '@/lib/api/api-error';
import { revalidateSwrNamespace, SWR_NS } from '@/lib/api/swr-cache';
import { CustomSourceApi } from './api';

export function CreateSourceDialog({
  open,
  onOpenChange,
  onCreated,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onCreated: (sourceId: string) => void;
}) {
  const { t } = useTranslation();
  const formId = useId();
  const [name, setName] = useState('');
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<string | null>(null);

  const change = (next: boolean) => {
    if (busy) return;
    if (!next) {
      setName('');
      setFailure(null);
    }
    onOpenChange(next);
  };

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (busy || !name.trim()) return;
    setBusy(true);
    setFailure(null);
    try {
      const sourceId = await CustomSourceApi.create(name.trim());
      setName('');
      onOpenChange(false);
      onCreated(sourceId);
    } catch (error) {
      // The server says why: a name already taken, or a limit reached. Any other failure has no words for a reader.
      const failed = t('workspace.customSources.create.failed');
      setFailure((error as ProcessedError).type ? getUserFacingErrorMessage(error, failed) : failed);
      // It may have been made all the same.
      revalidateSwrNamespace(SWR_NS.teamConnectorLists);
    } finally {
      setBusy(false);
    }
  };

  return (
    <AppDialog
      open={open}
      onOpenChange={change}
      busy={busy}
      title={t('workspace.customSources.create.title')}
      description={t('workspace.customSources.create.description')}
      footer={
        <>
          <Button type="button" intent="secondary" disabled={busy} onClick={() => change(false)}>
            {t('action.cancel')}
          </Button>
          <Button type="submit" form={formId} loading={busy} disabled={!name.trim()} loadingLabel={t('action.creating')}>
            {t('workspace.customSources.create.submit')}
          </Button>
        </>
      }
    >
      <form id={formId} onSubmit={(event) => void submit(event)}>
        <FormField label={t('workspace.customSources.create.name')} error={failure ?? undefined}>
          <LabeledTextField value={name} maxLength={100} autoComplete="off" onChange={(e) => setName(e.target.value)} />
        </FormField>
      </form>
    </AppDialog>
  );
}
