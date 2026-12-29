'use client';

import React, { useState } from 'react';
import { Flex } from '@radix-ui/themes';
import { AppDialog } from '@/app/components/ui/app-dialog';
import { Button } from '@/app/components/ui/button';
import { Notice } from '@/app/components/ui/notice';
import { useTranslation } from 'react-i18next';
import { AIModelsApi } from '../api';
import { resolveConnectionSecretError } from '../resolve-model-config-save-error';
import type { ConfiguredModel } from '../types';
import { SecretTextField } from '@/app/components/ui/secret-text-field';

interface RotateCredentialsDialogProps {
  model: ConfiguredModel | null;
  onClose: () => void;
  onSaved?: () => void;
}

export function RotateCredentialsDialog({ model, onClose, onSaved }: RotateCredentialsDialogProps) {
  const { t } = useTranslation();
  const [apiKey, setApiKey] = useState('');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const close = () => {
    setApiKey('');
    setError(null);
    onClose();
  };

  const save = async () => {
    if (!model?.connectionId || !apiKey.trim()) return;
    setSaving(true);
    setError(null);
    try {
      await AIModelsApi.rotateConnectionCredentials(model.connectionId, { apiKey: apiKey.trim() });
      setApiKey('');
      onSaved?.();
      onClose();
    } catch (err: unknown) {
      setError(resolveConnectionSecretError(err, t, 'workspace.aiModels.rotateCredentialsFailed'));
    } finally {
      setSaving(false);
    }
  };

  return (
    <AppDialog
      open={Boolean(model)}
      onOpenChange={(open) => {
        if (!open) close();
      }}
      title={t('workspace.aiModels.rotateCredentialsTitle')}
      description={t('workspace.aiModels.rotateCredentialsHint')}
      busy={saving}
      footer={
        <>
          <Button intent="secondary" type="button" disabled={saving} onClick={close}>
            {t('workspace.aiModels.cancel')}
          </Button>
          <Button type="button" disabled={!apiKey.trim()} loading={saving} onClick={() => void save()}>
            {t('workspace.aiModels.rotateCredentialsSave')}
          </Button>
        </>
      }
    >
      <Flex direction="column" gap="3">
        <SecretTextField
          value={apiKey}
          aria-label={t('workspace.aiModels.rotateCredentialsPlaceholder')}
          placeholder={t('workspace.aiModels.rotateCredentialsPlaceholder')}
          onChange={(event) => setApiKey(event.target.value)}
        />
        {error && (
          <Notice tone="danger" role="alert">
            {error}
          </Notice>
        )}
      </Flex>
    </AppDialog>
  );
}
