'use client';

import React, { useCallback, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useRouter } from 'next/navigation';
import { Box, Button, Callout, Flex, Heading, Spinner, Text } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { toastApiFailure } from '@/lib/api';
import { toast } from '@/lib/store/toast-store';
import { useUserStore, selectIsAdmin, selectIsProfileInitialized } from '@/lib/store/user-store';
import { SettingsPageContainer } from '@/app/(main)/workspace/components/settings-page-container';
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

const sectionStyle: React.CSSProperties = {
  border: '1px solid var(--olive-3)',
  borderRadius: 'var(--radius-1)',
  background: 'var(--olive-2)',
  marginBottom: 'var(--space-5)',
};

function SummaryRow({ label, value }: { label: string; value: React.ReactNode }) {
  return (
    <Flex gap="3" wrap="wrap" style={{ padding: '8px 0' }}>
      <Text size="2" style={{ color: 'var(--slate-11)', minWidth: 140 }}>
        {label}
      </Text>
      <Text size="2" style={{ color: 'var(--slate-12)', wordBreak: 'break-all' }}>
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
    <Box>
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
    </Box>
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
        <Box style={{ marginBottom: 'var(--space-6)' }}>
          <Heading size="5" weight="medium" style={{ color: 'var(--slate-12)' }}>
            {t('workspace.storage.title')}
          </Heading>
          <Text size="2" style={{ color: 'var(--slate-11)', marginTop: 'var(--space-1)', display: 'block' }}>
            {t('workspace.storage.subtitle')}
          </Text>
        </Box>

        {loadState === 'failed' ? (
          <Flex direction="column" align="start" gap="3">
            <Callout.Root color="red" size="1" role="alert">
              <Callout.Icon>
                <MaterialIcon name="error_outline" size={16} color="var(--red-11)" />
              </Callout.Icon>
              <Callout.Text>{t('workspace.storage.loadFailed')}</Callout.Text>
            </Callout.Root>
            <Button variant="soft" size="3" onClick={() => void load()} style={{ cursor: 'pointer', minHeight: 44 }}>
              {t('workspace.storage.retry')}
            </Button>
          </Flex>
        ) : (
          <>
            <Box style={sectionStyle}>
              <Box style={{ padding: '14px 16px' }}>
                <Text size="3" weight="medium" style={{ color: 'var(--slate-12)', display: 'block' }}>
                  {t('workspace.storage.currentTitle')}
                </Text>
                {saved ? (
                  <CurrentStorage saved={saved} />
                ) : (
                  <Text size="2" style={{ color: 'var(--slate-11)', display: 'block', marginTop: 8 }}>
                    {t('workspace.storage.noneSaved')}
                  </Text>
                )}
              </Box>
            </Box>

            <Box style={sectionStyle}>
              <Box style={{ padding: '14px 16px' }}>
                <Text size="3" weight="medium" style={{ color: 'var(--slate-12)', display: 'block' }}>
                  {t('workspace.storage.editTitle')}
                </Text>
                <Text size="1" style={{ color: 'var(--slate-11)', display: 'block', marginTop: 2 }}>
                  {t('workspace.storage.editDescription')}
                </Text>
              </Box>
              <Box px="4">
                <Box style={{ height: 1, background: 'var(--olive-3)' }} />
              </Box>
              <Flex direction="column" gap="4" style={{ padding: '16px', maxWidth: 640 }}>
                {saveError && (
                  <Text size="2" role="alert" style={{ color: 'var(--red-11)' }}>
                    {saveError}
                  </Text>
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
                  <Button onClick={handleSave} disabled={!canSave} size="3" style={{ cursor: canSave ? 'pointer' : 'not-allowed', minHeight: 44 }}>
                    {saving ? (
                      <Flex align="center" gap="2">
                        <Spinner size="1" />
                        {t('workspace.storage.saving')}
                      </Flex>
                    ) : (
                      t('workspace.storage.save')
                    )}
                  </Button>
                </Flex>
              </Flex>
            </Box>
          </>
        )}
      </SettingsPageContainer>

      <ConfirmationDialog
        open={confirmOpen}
        onOpenChange={setConfirmOpen}
        title={t('workspace.storage.switchDialog.title')}
        message={
          <Callout.Root color="amber" size="1">
            <Callout.Icon>
              <MaterialIcon name="warning" size={16} color="var(--amber-11)" />
            </Callout.Icon>
            <Callout.Text>{t('workspace.storage.switchDialog.message')}</Callout.Text>
          </Callout.Root>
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
