'use client';

import { PasswordRevealButton } from '@/app/components/ui/password-reveal-button';
import React, { useState, useEffect, useRef } from 'react';
import { Flex, Box, Text, Button, TextField, Spinner } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { isAxiosError } from 'axios';
import { InfoBanner } from './info-banner';
import { useOnboardingStore } from '../store';
import { getStorageConfig, saveStorageConfig } from '../api';
import { getUserFacingErrorMessage, isProcessedError } from '@/lib/api/api-error';
import { toastApiFailure } from '@/lib/api/error-toast';
import { extractStorageSaveErrorMessage } from '../utils/storage-save-error';
import { resolveS3Credentials } from '../utils/s3-credentials';
import { toast } from '@/lib/store/toast-store';
import type { StorageFormData, StorageProviderType, OnboardingStepId } from '../types';
import { SecretTextField } from '@/app/components/ui/secret-text-field';


const selectStyle: React.CSSProperties = {
  backgroundColor: 'var(--gray-2)',
  color: 'var(--gray-12)',
  border: '1px solid var(--gray-5)',
  borderRadius: 'var(--radius-2)',
  padding: '0 8px',
  height: '36px',
  fontSize: '14px',
  width: '100%',
  outline: 'none',
  appearance: 'auto',
};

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

  const [showSecret, setShowSecret] = useState(false);
  const [showAccountKey, setShowAccountKey] = useState(false);
  const [loadingConfig, setLoadingConfig] = useState(true);
  const [saveError, setSaveError] = useState<string | null>(null);
  // Keys are never read back: with S3 keys stored, blank fields would save as "use the IAM role" and drop them.
  const [s3KeysStored, setS3KeysStored] = useState(false);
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
        setS3KeysStored(config.storageType === 's3' && config.useIamRole === false);
        setForm((prev) => ({
          ...prev,
          // Unconfirmed: the stored `local` is the boot default, not a choice.
          providerType: (!config.confirmPending && config.storageType) || prev.providerType,
          s3AccessKeyId: config.s3AccessKeyId,
          s3SecretAccessKey: config.s3SecretAccessKey,
          s3Region: config.s3Region,
          s3BucketName: config.s3BucketName,
          accountName: config.accountName,
          accountKey: config.accountKey,
          containerName: config.containerName,
          endpointProtocol: config.endpointProtocol,
          endpointSuffix: config.endpointSuffix,
          mountName: config.mountName,
          baseUrl: config.baseUrl,
        }));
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
      const res = await saveStorageConfig(form);
      setSubmitStatus('success');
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
      // apiClient rejects with a ProcessedError; the body (with the S3 checks that failed) is on its axios error.
      const body = isProcessedError(err) && isAxiosError(err.originalError) ? err.originalError.response?.data : undefined;
      const detailed = extractStorageSaveErrorMessage(body);
      const fallback = t('onboarding.stepStorage.saveErrorFallback');
      setSaveError(getUserFacingErrorMessage(detailed ? { message: detailed } : err, fallback));
      toastApiFailure(err, fallback);
    } finally {
      setSubmitting(false);
    }
  };

  const isS3 = form.providerType === 's3';
  const isAzure = form.providerType === 'azureBlob';
  const isLocal = form.providerType === 'local';

  // S3 keys are an atomic pair: both filled uses those IAM user credentials,
  // both blank uses the instance IAM role, half a pair is rejected.
  const s3Credentials = resolveS3Credentials({
    accessKeyId: form.s3AccessKeyId,
    secretAccessKey: form.s3SecretAccessKey,
  });

  // Client-side validation: local is always valid; S3/Azure require their key fields
  const isFormValid =
    isLocal ||
    (isS3 &&
      s3Credentials.kind !== 'partial' &&
      !(s3KeysStored && s3Credentials.kind !== 'explicit') &&
      (form.s3Region?.trim() ?? '') !== '' &&
      (form.s3BucketName?.trim() ?? '') !== '') ||
    (isAzure &&
      (form.accountName?.trim() ?? '') !== '' &&
      (form.accountKey?.trim() ?? '') !== '' &&
      (form.containerName?.trim() ?? '') !== '');

  if (loadingConfig) {
    return (
      <Box
        style={{
          backgroundColor: 'var(--gray-2)',
          border: '1px solid var(--gray-4)',
          borderRadius: 'var(--radius-3)',
          padding: '24px',
          width: 'min(576px, 100%)',
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'center',
          minHeight: '200px',
        }}
      >
        <Spinner size="3" />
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

        {saveError && (
          <Text size="2" style={{ color: 'var(--red-11)' }}>
            {saveError}
          </Text>
        )}

        {/* Provider Type */}
        <Flex direction="column" gap="1">
          <Text size="2" weight="medium" style={{ color: 'var(--gray-12)' }}>
            {t('onboarding.stepStorage.providerTypeLabel')}
          </Text>
          <select
            value={form.providerType}
            onChange={(e) => handleChange('providerType', e.target.value as StorageProviderType)}
            disabled={submitting}
            style={selectStyle}
          >
            <option value="local">{t('onboarding.stepStorage.providerLocal')}</option>
            <option value="s3">{t('onboarding.stepStorage.providerS3')}</option>
            {/* Azure Blob temporarily hidden from onboarding UI — restore when ready */}
          </select>
        </Flex>

        {/* S3 fields */}
        {isS3 && (
          <>
            {/* Access Key + Secret Key side by side */}
            <Flex gap="3">
              <Flex direction="column" gap="1" style={{ flex: 1 }}>
                <Text size="2" weight="medium" style={{ color: 'var(--gray-12)' }}>{t('onboarding.stepStorage.accessKeyLabel')}</Text>
                <TextField.Root
                  placeholder={t('onboarding.stepStorage.accessKeyPlaceholder')}
                  value={form.s3AccessKeyId ?? ''}
                  onChange={(e) => handleChange('s3AccessKeyId', e.target.value)}
                  disabled={submitting}
                />
              </Flex>
              <Flex direction="column" gap="1" style={{ flex: 1 }}>
                <Text size="2" weight="medium" style={{ color: 'var(--gray-12)' }}>{t('onboarding.stepStorage.secretKeyLabel')}</Text>
                <SecretTextField
                  masked={!showSecret}
                  placeholder={t('onboarding.stepStorage.secretKeyPlaceholder')}
                  value={form.s3SecretAccessKey ?? ''}
                  onChange={(e) => handleChange('s3SecretAccessKey', e.target.value)}
                  disabled={submitting}
                >
                  <TextField.Slot side="right">
                    <PasswordRevealButton shown={showSecret} onToggle={() => setShowSecret((v) => !v)} />
                  </TextField.Slot>
                </SecretTextField>
              </Flex>
            </Flex>
            <Text
              size="1"
              style={{
                color: s3Credentials.kind === 'partial' ? 'var(--red-11)' : 'var(--gray-11)',
                marginTop: '-16px',
              }}
            >
              {s3Credentials.kind === 'partial'
                ? t('onboarding.stepStorage.credentialsPartialError')
                : s3KeysStored
                  ? t('storageSettings.keysSaved')
                  : t('onboarding.stepStorage.credentialsHint')}
            </Text>
            {/* Bucket full width */}
            <Flex direction="column" gap="1">
              <Text size="2" weight="medium" style={{ color: 'var(--gray-12)' }}>{t('onboarding.stepStorage.bucketLabel')}</Text>
              <TextField.Root
                placeholder={t('onboarding.stepStorage.bucketPlaceholder')}
                value={form.s3BucketName ?? ''}
                onChange={(e) => handleChange('s3BucketName', e.target.value)}
                disabled={submitting}
              />
            </Flex>
            {/* Region dropdown full width */}
            <Flex direction="column" gap="1">
              <Text size="2" weight="medium" style={{ color: 'var(--gray-12)' }}>{t('onboarding.stepStorage.regionLabel')}</Text>
              <select
                value={form.s3Region ?? ''}
                onChange={(e) => handleChange('s3Region', e.target.value)}
                disabled={submitting}
                style={selectStyle}
              >
                <option value="">{t('onboarding.stepStorage.regionSelectPlaceholder')}</option>
                <option value="us-east-1">US East (N. Virginia)</option>
                <option value="us-east-2">US East (Ohio)</option>
                <option value="us-west-1">US West (N. California)</option>
                <option value="us-west-2">US West (Oregon)</option>
                <option value="eu-west-1">EU (Ireland)</option>
                <option value="eu-west-2">EU (London)</option>
                <option value="eu-central-1">EU (Frankfurt)</option>
                <option value="ap-northeast-1">AP Northeast (Tokyo)</option>
                <option value="ap-northeast-2">AP Northeast (Seoul)</option>
                <option value="ap-southeast-1">AP Southeast (Singapore)</option>
                <option value="ap-southeast-2">AP Southeast (Sydney)</option>
                <option value="ap-south-1">AP South (Mumbai)</option>
                <option value="sa-east-1">SA East (São Paulo)</option>
                <option value="ca-central-1">Canada (Central)</option>
              </select>
            </Flex>
          </>
        )}

        {/* Azure Blob fields */}
        {isAzure && (
          <>
            <Flex direction="column" gap="1">
              <Text size="2" weight="medium" style={{ color: 'var(--gray-12)' }}>{t('onboarding.stepStorage.accountNameLabel')}</Text>
              <TextField.Root
                placeholder={t('onboarding.stepStorage.accountNamePlaceholder')}
                value={form.accountName ?? ''}
                onChange={(e) => handleChange('accountName', e.target.value)}
                disabled={submitting}
              />
            </Flex>
            <Flex direction="column" gap="1">
              <Text size="2" weight="medium" style={{ color: 'var(--gray-12)' }}>{t('onboarding.stepStorage.accountKeyLabel')}</Text>
              <SecretTextField
                masked={!showAccountKey}
                placeholder={t('onboarding.stepStorage.accountKeyPlaceholder')}
                value={form.accountKey ?? ''}
                onChange={(e) => handleChange('accountKey', e.target.value)}
                disabled={submitting}
              >
                <TextField.Slot side="right">
                  <PasswordRevealButton shown={showAccountKey} onToggle={() => setShowAccountKey((v) => !v)} />
                </TextField.Slot>
              </SecretTextField>
            </Flex>
            <Flex direction="column" gap="1">
              <Text size="2" weight="medium" style={{ color: 'var(--gray-12)' }}>{t('onboarding.stepStorage.containerLabel')}</Text>
              <TextField.Root
                placeholder={t('onboarding.stepStorage.containerPlaceholder')}
                value={form.containerName ?? ''}
                onChange={(e) => handleChange('containerName', e.target.value)}
                disabled={submitting}
              />
            </Flex>
          </>
        )}

        {/* Local optional fields */}
        {isLocal && (
          <>
            <Flex direction="column" gap="1">
              <Text size="2" weight="medium" style={{ color: 'var(--gray-12)' }}>{t('onboarding.stepStorage.mountNameLabel')}</Text>
              <TextField.Root
                placeholder={t('onboarding.stepStorage.mountNamePlaceholder')}
                value={form.mountName ?? ''}
                onChange={(e) => handleChange('mountName', e.target.value)}
                disabled={submitting}
              />
            </Flex>
            <Flex direction="column" gap="1">
              <Text size="2" weight="medium" style={{ color: 'var(--gray-12)' }}>{t('onboarding.stepStorage.baseUrlLabel')}</Text>
              <TextField.Root
                placeholder={t('onboarding.stepStorage.baseUrlPlaceholder')}
                value={form.baseUrl ?? ''}
                onChange={(e) => handleChange('baseUrl', e.target.value)}
                disabled={submitting}
              />
            </Flex>
          </>
        )}

        </Flex>
      </Box>

      {/* Fixed footer: Save button */}
      <Box style={{ flexShrink: 0, padding: '0 24px 24px' }}>
        <Button
          onClick={handleSubmit}
          disabled={submitting || !isFormValid}
          style={{
            width: '100%',
            backgroundColor: submitting || !isFormValid ? 'var(--gray-4)' : 'var(--accent-9)',
            color: submitting || !isFormValid ? 'var(--gray-11)' : 'white',
            cursor: submitting || !isFormValid ? 'not-allowed' : 'pointer',
            height: '40px',
            opacity: 1,
          }}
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
