'use client';

import React, { useId, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Button, Dialog, Flex, Text, TextField } from '@radix-ui/themes';
import { DialogHeading } from '@/app/components/ui/dialog-heading';
import { LoadingButton } from '@/app/components/ui/loading-button';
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
  const id = useId();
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
    <Dialog.Root open={open} onOpenChange={change}>
      <Dialog.Content style={{ maxWidth: '32rem' }}>
        <form onSubmit={(event) => void submit(event)}>
          <Flex direction="column" gap="4">
            <DialogHeading
              title={t('workspace.customSources.create.title')}
              description={t('workspace.customSources.create.description')}
            />
            <Flex direction="column" gap="1">
              <Text as="label" htmlFor={id} size="2" weight="medium">
                {t('workspace.customSources.create.name')}
              </Text>
              <TextField.Root id={id} value={name} maxLength={100} autoComplete="off" onChange={(e) => setName(e.target.value)} />
              {failure ? (
                <Text size="1" role="alert" style={{ color: 'var(--red-11)' }}>
                  {failure}
                </Text>
              ) : null}
            </Flex>
            <Flex gap="2" justify="end">
              <Button type="button" variant="outline" color="gray" disabled={busy} onClick={() => change(false)}>
                {t('action.cancel')}
              </Button>
              <LoadingButton type="submit" loading={busy} disabled={!name.trim()} loadingLabel={t('action.creating')}>
                {t('workspace.customSources.create.submit')}
              </LoadingButton>
            </Flex>
          </Flex>
        </form>
      </Dialog.Content>
    </Dialog.Root>
  );
}
