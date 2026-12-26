'use client';

import React, { useState, useEffect, useRef } from 'react';
import { Flex, Box, Text, Button, Spinner } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { InfoBanner } from './info-banner';
import { useOnboardingStore } from '../store';
import { toastApiFailure } from '@/lib/api/error-toast';
import { toast } from '@/lib/store/toast-store';
import type { OnboardingStepId } from '../types';
import { FormFieldsSkeleton } from '@/app/components/data-display/page-skeletons';
import {
  StorageConfigFields,
  formFromSaved,
  getStorageConfig,
  isStorageFormValid,
  saveStorageConfig,
  storageSaveErrorText,
  type SavedStorage,
  type StorageFormData,
} from '@/app/components/storage-config';

// The first-run wizard offers only these. The setup side panel offers every provider the setup card does.
const ONBOARDING_PROVIDERS = ['local', 's3'] as const;
const SETTINGS_PROVIDERS = ['local', 's3', 'azureBlob', 'gcs'] as const;

interface StepStorageProps {
  onSuccess: (nextStep: OnboardingStepId | null) => void;
  /** Shown in the setup side panel: no wizard heading. */
  inSettings?: boolean;
}

export function StepStorage({
  onSuccess,
  inSettings = false,
}: StepStorageProps) {
  const { t } = useTranslation();
  const { storage, setStorage, markStepCompleted, unmarkStepCompleted, submitting, setSubmitting, setSubmitStatus } =
    useOnboardingStore();

  const [form, setForm] = useState<StorageFormData>({
    providerType: storage.providerType || 'local',
  });
  const [saved, setSaved] = useState<SavedStorage | null>(null);
  const [loadingConfig, setLoadingConfig] = useState(true);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [reloadFailed, setReloadFailed] = useState(false);
  const isDirtyRef = useRef(false);

  // Mark step as pre-completed only for local storage (S3 requires successful save + health check).
  useEffect(() => {
    if (!loadingConfig && !isDirtyRef.current && form.providerType === 'local') {
      markStepCompleted('storage');
    }
  }, [form.providerType, loadingConfig, markStepCompleted]);

  useEffect(() => {
    getStorageConfig()
      .then((config) => {
        setSaved(config);
        if (config && !config.confirmPending) setForm(formFromSaved(config));
      })
      .catch(() => { /* use defaults */ })
      .finally(() => setLoadingConfig(false));
  }, []);

  const handleChange = <K extends keyof StorageFormData>(field: K, value: StorageFormData[K]) => {
    isDirtyRef.current = true;
    setSaveError(null);
    unmarkStepCompleted('storage');
    setForm((prev) => ({ ...prev, [field]: value }));
  };

  const handleSubmit = async () => {
    setSubmitting(true);
    setSubmitStatus('loading');
    setSaveError(null);
    setStorage(form);

    try {
      const res = await saveStorageConfig(form, saved);
      setSubmitStatus('success');
      // The step stays mounted: what it keeps must be what is stored now, not what it loaded.
      // A failed read leaves what is stored unknown: no further save until the page is reloaded,
      // since the form cannot tell a stored key pair it may keep from one the save removed.
      const stored = await getStorageConfig().then(
        (config) => ({ config }),
        () => null,
      );
      if (stored) {
        setSaved(stored.config);
        if (stored.config) {
          isDirtyRef.current = false;
          setForm(formFromSaved(stored.config));
        }
      } else {
        setReloadFailed(true);
      }
      const apiMsg = res.message?.trim();
      toast.success(
        apiMsg && apiMsg.length > 0
          ? apiMsg
          : t('onboarding.stepStorage.saveSuccessFallback')
      );
      onSuccess(null);
    } catch (err) {
      setSubmitStatus('error');
      unmarkStepCompleted('storage');
      const fallback = t('onboarding.stepStorage.saveErrorFallback');
      setSaveError(storageSaveErrorText(err, fallback));
      toastApiFailure(err, fallback);
    } finally {
      setSubmitting(false);
    }
  };

  const isFormValid = !reloadFailed && isStorageFormValid(form, saved);

  if (loadingConfig) {
    return (
      <Box
        style={{
          backgroundColor: 'var(--gray-2)',
          border: '1px solid var(--gray-4)',
          borderRadius: 'var(--radius-3)',
          padding: '24px',
          width: 'min(576px, 100%)',
          minHeight: '200px',
        }}
      >
        <FormFieldsSkeleton fields={3} />
      </Box>
    );
  }

  return (
    <Box
      style={{
        backgroundColor: 'var(--gray-2)',
        border: '1px solid var(--gray-4)',
        borderRadius: 'var(--radius-3)',
        width: 'min(576px, 100%)',
        maxHeight: '100%',
        display: 'flex',
        flexDirection: 'column',
        overflow: 'hidden',
      }}
    >
      {/* Fixed Sub-header: the wizard's, not the settings page's */}
      {!inSettings && (
        <Box
          style={{
            flexShrink: 0,
            padding: '12px 16px 12px',
            borderBottom: '1px solid var(--gray-4)',
          }}
        >
          <Text
            as="div"
            size="1"
            style={{ color: 'var(--gray-11)', marginBottom: '4px', letterSpacing: '0.02em' }}
          >
            {t('onboarding.systemConfig')}
          </Text>
          <Text
            as="div"
            size="4"
            weight="bold"
            style={{ color: 'var(--gray-12)' }}
          >
            {t('onboarding.stepHeading', { name: t('onboarding.stepStorage.stepName') })}
          </Text>
        </Box>
      )}

      {/* Scrollable fields */}
      <Box style={{ flex: 1, minHeight: 0, overflowY: 'auto', padding: '24px' }}>
        <Flex direction="column" gap="6">
        {/* The wizard's banner says storage can be skipped; here it cannot. */}
        {!inSettings && <InfoBanner message={t('onboarding.stepStorage.infoBanner')} />}

        {reloadFailed && (
          <Text size="2" role="alert" style={{ color: 'var(--red-11)' }}>
            {t('onboarding.stepStorage.reloadFailed')}
          </Text>
        )}

        {saveError && (
          <Text size="2" style={{ color: 'var(--red-11)' }}>
            {saveError}
          </Text>
        )}

        <StorageConfigFields
          form={form}
          onChange={handleChange}
          saved={saved}
          providers={inSettings ? SETTINGS_PROVIDERS : ONBOARDING_PROVIDERS}
          disabled={submitting}
        />

        </Flex>
      </Box>

      {/* Fixed footer: Save button */}
      <Box style={{ flexShrink: 0, padding: '0 24px 24px' }}>
        <Button
          onClick={handleSubmit}
          disabled={submitting || !isFormValid}
          size="3"
          style={{ width: '100%' }}
        >
          {submitting ? (
            <Flex align="center" gap="2">
              <Spinner size="1" />
              {t('onboarding.saving')}
            </Flex>
          ) : (
            t('onboarding.save')
          )}
        </Button>
      </Box>
    </Box>
  );
}
