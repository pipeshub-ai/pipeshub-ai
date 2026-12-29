'use client';

import React, { useState, useEffect, useRef } from 'react';
import { Flex } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { useTranslation } from 'react-i18next';
import { Notice } from '@/app/components/ui/notice';
import { StepCard } from './step-card';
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

  const title = inSettings ? undefined : t('onboarding.stepHeading', { name: t('onboarding.stepStorage.stepName') });

  if (loadingConfig) {
    return (
      <StepCard width="form" title={title}>
        <FormFieldsSkeleton fields={3} />
      </StepCard>
    );
  }

  return (
    <StepCard
      width="form"
      title={title}
      footer={
        <Button
          size="lg"
          onClick={handleSubmit}
          disabled={!isFormValid}
          loading={submitting}
          loadingLabel={t('onboarding.saving')}
          style={{ width: '100%' }}
        >
          {t('onboarding.save')}
        </Button>
      }
    >
      <Flex direction="column" gap="5">
        {/* The wizard's banner says storage can be skipped; here it cannot. */}
        {!inSettings && <Notice>{t('onboarding.stepStorage.infoBanner')}</Notice>}
        {reloadFailed && (
          <Notice tone="danger" role="alert">
            {t('onboarding.stepStorage.reloadFailed')}
          </Notice>
        )}
        {saveError && (
          <Notice tone="danger" role="alert">
            {saveError}
          </Notice>
        )}
        <StorageConfigFields
          form={form}
          onChange={handleChange}
          saved={saved}
          providers={inSettings ? SETTINGS_PROVIDERS : ONBOARDING_PROVIDERS}
          disabled={submitting}
        />
      </Flex>
    </StepCard>
  );
}
