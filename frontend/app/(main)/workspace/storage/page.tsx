'use client';

import React, { useCallback, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useRouter } from 'next/navigation';
import { Box, Flex, Text } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { Notice } from '@/app/components/ui/notice';
import { toastApiFailure } from '@/lib/api';
import { toast } from '@/lib/store/toast-store';
import { useUserStore, selectIsAdmin, selectIsProfileInitialized } from '@/lib/store/user-store';
import { SettingsPageContainer } from '@/app/(main)/workspace/components/settings-page-container';
import { SettingsPageHeader } from '@/app/(main)/workspace/components/settings-page-header';
import { SettingsSection } from '@/app/(main)/workspace/components/settings-section';
import { LoadFailed } from '@/app/(main)/workspace/components/load-failed';
import { ConfirmationDialog } from '@/app/(main)/workspace/components/confirmation-dialog';
import { StorageSkeleton } from '@/app/(main)/workspace/components/settings-skeletons';
import {
  StorageConfigFields,
  formFromSaved,
  isStorageFormValid,
  storageLocationChanged,
  storageSaveErrorText,
  type SavedStorage,
  type StorageFormData,
} from '@/app/components/storage-config';
import { StorageApi } from './api';

const PROVIDERS = ['local', 's3', 'azureBlob', 'gcs'] as const;

function SummaryRow({ label, value }: { label: string; value: React.ReactNode }) {
  return (
    <Flex gap="3" wrap="wrap">
      <Text size="2" style={{ color: 'var(--text-secondary)', minWidth: 140 }}>
        {label}
      </Text>
      <Text size="2" style={{ color: 'var(--text-primary)', wordBreak: 'break-all' }}>
        {value}
      </Text>
    </Flex>
  );
}

function CurrentStorage({ saved }: { saved: SavedStorage }) {
  const { t } = useTranslation();
  const provider = {
    local: t('onboarding.stepStorage.providerLocal'),
    s3: t('onboarding.stepStorage.providerS3'),
    azureBlob: t('onboarding.stepStorage.providerAzure'),
    gcs: t('onboarding.stepStorage.providerGcs'),
  }[saved.providerType];
  const notSet = t('workspace.storage.notSet');

  return (
    <Flex direction="column" gap="3">
      <SummaryRow label={t('workspace.storage.summary.provider')} value={provider} />
      {saved.providerType === 's3' && (
        <>
          <SummaryRow label={t('workspace.storage.summary.bucket')} value={saved.s3BucketName || notSet} />
          <SummaryRow label={t('workspace.storage.summary.region')} value={saved.s3Region || notSet} />
          <SummaryRow
            label={t('workspace.storage.summary.credentials')}
            value={
              saved.hasS3KeyPair
                ? t('workspace.storage.summary.accessKeyPair')
                : t('workspace.storage.summary.iamRole')
            }
          />
        </>
      )}
      {saved.providerType === 'azureBlob' && (
        <>
          <SummaryRow
            label={t('workspace.storage.summary.account')}
            value={
              saved.usesAzureConnectionString
                ? t('workspace.storage.summary.connectionString')
                : saved.accountName || notSet
            }
          />
          {!saved.usesAzureConnectionString && (
            <SummaryRow label={t('workspace.storage.summary.container')} value={saved.containerName || notSet} />
          )}
          {saved.usesAzureIdentity && (
            <SummaryRow
              label={t('workspace.storage.summary.credentials')}
              value={t('workspace.storage.summary.serverIdentity')}
            />
          )}
        </>
      )}
      {saved.providerType === 'gcs' && (
        <>
          <SummaryRow label={t('workspace.storage.summary.bucket')} value={saved.gcsBucketName || notSet} />
          <SummaryRow
            label={t('workspace.storage.summary.credentials')}
            value={
              saved.gcsAuth === 'applicationDefault'
                ? t('workspace.storage.summary.serverIdentity')
                : t('workspace.storage.summary.serviceAccountKey')
            }
          />
        </>
      )}
      {saved.providerType === 'local' && (
        <>
          <SummaryRow label={t('workspace.storage.summary.mountName')} value={saved.mountName || notSet} />
          <SummaryRow label={t('workspace.storage.summary.baseUrl')} value={saved.baseUrl || notSet} />
        </>
      )}
    </Flex>
  );
}

export default function StoragePage() {
  const { t } = useTranslation();
  const router = useRouter();
  const isAdmin = useUserStore(selectIsAdmin);
  const isProfileInitialized = useUserStore(selectIsProfileInitialized);

  const [saved, setSaved] = useState<SavedStorage | null>(null);
  const [form, setForm] = useState<StorageFormData>({ providerType: 'local' });
  const [loadState, setLoadState] = useState<'loading' | 'loaded' | 'failed'>('loading');
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [confirmOpen, setConfirmOpen] = useState(false);

  useEffect(() => {
    if (isProfileInitialized && isAdmin === false) {
      router.replace('/workspace/general');
    }
  }, [isProfileInitialized, isAdmin, router]);

  const load = useCallback(async () => {
    setLoadState('loading');
    try {
      const config = await StorageApi.getStorageConfig();
      setSaved(config);
      setForm(formFromSaved(config));
      setLoadState('loaded');
    } catch {
      setLoadState('failed');
    }
  }, []);

  useEffect(() => {
    if (!isProfileInitialized || isAdmin !== true) return;
    void load();
  }, [isProfileInitialized, isAdmin, load]);

  const handleChange = useCallback(<K extends keyof StorageFormData>(field: K, value: StorageFormData[K]) => {
    setSaveError(null);
    setForm((prev) => ({ ...prev, [field]: value }));
  }, []);

  const save = useCallback(async () => {
    setSaving(true);
    setSaveError(null);
    try {
      await StorageApi.saveStorageConfig(form, saved);
      setConfirmOpen(false);
      toast.success(t('workspace.storage.saved'));
      await load();
    } catch (err) {
      setConfirmOpen(false);
      const fallback = t('onboarding.stepStorage.saveErrorFallback');
      setSaveError(storageSaveErrorText(err, fallback));
      toastApiFailure(err, fallback);
    } finally {
      setSaving(false);
    }
  }, [form, saved, t, load]);

  const handleSave = () => {
    if (storageLocationChanged(saved, form)) setConfirmOpen(true);
    else void save();
  };

  if (!isProfileInitialized || isAdmin !== true) {
    return null;
  }

  if (loadState === 'loading' && !saved) {
    return <StorageSkeleton label={t('workspace.storage.loading')} />;
  }

  const canSave = loadState === 'loaded' && !saving && isStorageFormValid(form, saved);

  return (
    <Box style={{ height: '100%', overflowY: 'auto' }}>
      <SettingsPageContainer>
        <SettingsPageHeader title={t('workspace.storage.title')} subtitle={t('workspace.storage.subtitle')} />

        {loadState === 'failed' ? (
          <LoadFailed title={t('workspace.storage.loadFailed')} onRetry={() => void load()} />
        ) : (
          <Flex direction="column" gap="5">
            <SettingsSection title={t('workspace.storage.currentTitle')}>
              {saved ? (
                <CurrentStorage saved={saved} />
              ) : (
                <Text size="2" style={{ color: 'var(--text-secondary)' }}>
                  {t('workspace.storage.noneSaved')}
                </Text>
              )}
            </SettingsSection>

            <SettingsSection
              title={t('workspace.storage.editTitle')}
              description={t('workspace.storage.editDescription')}
            >
              <Flex direction="column" gap="4" style={{ maxWidth: 640 }}>
                {saveError && (
                  <Notice tone="danger" role="alert">
                    {saveError}
                  </Notice>
                )}
                <StorageConfigFields
                  form={form}
                  onChange={handleChange}
                  saved={saved}
                  providers={PROVIDERS}
                  // A reload replaces the form: edits made while it runs would be lost.
                  disabled={saving || loadState !== 'loaded'}
                />
                <Flex justify="end">
                  <Button
                    onClick={handleSave}
                    disabled={!canSave}
                    loading={saving}
                    loadingLabel={t('workspace.storage.saving')}
                  >
                    {t('workspace.storage.save')}
                  </Button>
                </Flex>
              </Flex>
            </SettingsSection>
          </Flex>
        )}
      </SettingsPageContainer>

      <ConfirmationDialog
        open={confirmOpen}
        onOpenChange={setConfirmOpen}
        title={t('workspace.storage.switchDialog.title')}
        message={
          <Notice tone="warning">{t('workspace.storage.switchDialog.message')}</Notice>
        }
        confirmLabel={t('workspace.storage.switchDialog.confirm')}
        confirmLoadingLabel={t('workspace.storage.saving')}
        confirmVariant="danger"
        isLoading={saving}
        onConfirm={() => void save()}
      />
    </Box>
  );
}
