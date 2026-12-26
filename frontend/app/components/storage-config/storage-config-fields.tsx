'use client';

import React, { useId, useRef, useState } from 'react';
import { Flex, RadioGroup, Text, TextField } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { PasswordRevealButton } from '@/app/components/ui/password-reveal-button';
import { SecretTextField } from '@/app/components/ui/secret-text-field';
import {
  canKeepStoredAccountKey,
  canKeepStoredGcsKey,
  gcsAuthChoice,
  canKeepStoredS3KeyPair,
  effectiveS3CredentialChoice,
  hasStoredS3KeyPair,
  s3CredentialMode,
} from './storage-form';
import type { AzureAuth, GcsAuth, S3CredentialChoice, SavedStorage, StorageFormData, StorageProviderType } from './types';

const selectStyle: React.CSSProperties = {
  backgroundColor: 'var(--gray-2)',
  color: 'var(--gray-12)',
  border: '1px solid var(--gray-5)',
  borderRadius: 'var(--radius-2)',
  padding: '0 8px',
  // 44px: the smallest touch target the frontend guide allows. The browser's focus ring stays.
  height: '44px',
  fontSize: '14px',
  width: '100%',
  appearance: 'auto',
};

const labelStyle: React.CSSProperties = { color: 'var(--gray-12)' };

const S3_REGIONS: ReadonlyArray<[string, string]> = [
  ['us-east-1', 'US East (N. Virginia)'],
  ['us-east-2', 'US East (Ohio)'],
  ['us-west-1', 'US West (N. California)'],
  ['us-west-2', 'US West (Oregon)'],
  ['eu-west-1', 'EU (Ireland)'],
  ['eu-west-2', 'EU (London)'],
  ['eu-central-1', 'EU (Frankfurt)'],
  ['ap-northeast-1', 'AP Northeast (Tokyo)'],
  ['ap-northeast-2', 'AP Northeast (Seoul)'],
  ['ap-southeast-1', 'AP Southeast (Singapore)'],
  ['ap-southeast-2', 'AP Southeast (Sydney)'],
  ['ap-south-1', 'AP South (Mumbai)'],
  ['sa-east-1', 'SA East (São Paulo)'],
  ['ca-central-1', 'Canada (Central)'],
];

export interface StorageConfigFieldsProps {
  form: StorageFormData;
  onChange: <K extends keyof StorageFormData>(field: K, value: StorageFormData[K]) => void;
  /** What the form was loaded from: a secret stored there is kept while its field is blank. */
  saved: SavedStorage | null;
  /** The providers offered. The saved provider is always offered. */
  providers: ReadonlyArray<Exclude<StorageProviderType, ''>>;
  disabled?: boolean;
}

/** A labelled either/or choice, used for how a provider signs in. */
function AuthChoice<T extends string>({
  labelId,
  value,
  options,
  onChange,
  disabled,
}: {
  labelId: string;
  value: T;
  options: ReadonlyArray<[T, string]>;
  onChange: (value: T) => void;
  disabled?: boolean;
}) {
  const { t } = useTranslation();
  return (
    <Flex direction="column" gap="1">
      <Text as="div" id={labelId} size="2" weight="medium" style={labelStyle}>
        {t('onboarding.stepStorage.credentialsLabel')}
      </Text>
      <RadioGroup.Root
        aria-labelledby={labelId}
        value={value}
        onValueChange={(next) => onChange(next as T)}
        disabled={disabled}
      >
        <Flex direction="column" gap="1">
          {options.map(([option, label]) => (
            <Flex asChild key={option} align="center" gap="2" style={{ minHeight: 44, cursor: 'pointer' }}>
              <label>
                <RadioGroup.Item value={option} />
                <Text size="2">{label}</Text>
              </label>
            </Flex>
          ))}
        </Flex>
      </RadioGroup.Root>
    </Flex>
  );
}

/** The storage settings form shared by onboarding and Workspace settings. Secret fields are write-only. */
export function StorageConfigFields({ form, onChange, saved, providers, disabled }: StorageConfigFieldsProps) {
  const { t } = useTranslation();
  const id = useId();
  const [showSecret, setShowSecret] = useState(false);
  const [showAccountKey, setShowAccountKey] = useState(false);
  // Which chosen key file is the latest: a read of an earlier one is dropped.
  const keyFileTurn = useRef(0);
  const readGcsKey = (file: File | undefined) => {
    const turn = ++keyFileTurn.current;
    onChange('gcsServiceAccountKey', '');
    onChange('gcsKeyFile', file ? 'reading' : undefined);
    file?.text().then(
      (text) => {
        if (turn !== keyFileTurn.current) return;
        // A blank file is not "no file chosen": that would keep the stored key.
        onChange('gcsServiceAccountKey', text);
        onChange('gcsKeyFile', text.trim() === '' ? 'empty' : undefined);
      },
      () => {
        if (turn === keyFileTurn.current) onChange('gcsKeyFile', 'unreadable');
      },
    );
  };

  const offered = saved && !providers.includes(saved.providerType) ? [...providers, saved.providerType] : providers;
  const providerLabel: Record<Exclude<StorageProviderType, ''>, string> = {
    local: t('onboarding.stepStorage.providerLocal'),
    s3: t('onboarding.stepStorage.providerS3'),
    azureBlob: t('onboarding.stepStorage.providerAzure'),
    gcs: t('onboarding.stepStorage.providerGcs'),
  };
  const azureAuth: AzureAuth = form.azureAuth ?? 'accountKey';
  const gcsAuth = gcsAuthChoice(form);
  const gcsKeyKept = canKeepStoredGcsKey(form, saved);

  const s3Mode = s3CredentialMode(form, saved);
  const s3PairStored = hasStoredS3KeyPair(saved);
  const s3PairKeepable = canKeepStoredS3KeyPair(form, saved);
  const s3Choice: S3CredentialChoice = effectiveS3CredentialChoice(form, saved);
  const showS3Keys = !s3PairStored || s3Choice === 'new';
  const accountKeyKept = canKeepStoredAccountKey(form, saved);
  // Keeping was chosen (or is the default) but the bucket or region changed: say why the keys are needed.
  const keepRefused = s3PairStored && !s3PairKeepable && (form.s3Credentials ?? 'stored') === 'stored';
  const s3Hint = keepRefused
    ? t('onboarding.stepStorage.credentialsKeptOnlyForSameBucket')
    : s3Mode === 'partial'
      ? s3PairStored
        ? t('onboarding.stepStorage.credentialsNewPairPartialError')
        : t('onboarding.stepStorage.credentialsPartialError')
      : s3PairStored
        ? null
        : t('onboarding.stepStorage.credentialsHint');
  const s3Choices: ReadonlyArray<[S3CredentialChoice, string]> = [
    ['stored', t('onboarding.stepStorage.credentialsKeepStored')],
    ['new', t('onboarding.stepStorage.credentialsEnterNew')],
    ['iamRole', t('onboarding.stepStorage.credentialsUseIamRole')],
  ];

  const field = (name: string) => `${id}-${name}`;
  // Typing a key is choosing a new pair: the choice stays, even if the bucket is set back.
  const onKeyChange = (name: 's3AccessKeyId' | 's3SecretAccessKey', value: string) => {
    if (s3PairStored && form.s3Credentials !== 'new') onChange('s3Credentials', 'new');
    onChange(name, value);
  };

  return (
    <Flex direction="column" gap="5">
      <Flex direction="column" gap="1">
        <Text as="label" htmlFor={field('provider')} size="2" weight="medium" style={labelStyle}>
          {t('onboarding.stepStorage.providerTypeLabel')}
        </Text>
        <select
          id={field('provider')}
          value={form.providerType}
          onChange={(e) => onChange('providerType', e.target.value as StorageProviderType)}
          disabled={disabled}
          style={selectStyle}
        >
          {offered.map((provider) => (
            <option key={provider} value={provider}>
              {providerLabel[provider]}
            </option>
          ))}
        </select>
      </Flex>

      {form.providerType === 's3' && (
        <>
          {s3PairStored && (
            <Flex direction="column" gap="1">
              <Text as="div" id={field('s3-credentials')} size="2" weight="medium" style={labelStyle}>
                {t('onboarding.stepStorage.credentialsLabel')}
              </Text>
              <RadioGroup.Root
                aria-labelledby={field('s3-credentials')}
                value={s3Choice}
                onValueChange={(value) => onChange('s3Credentials', value as S3CredentialChoice)}
                disabled={disabled}
              >
                <Flex direction="column" gap="1">
                  {s3Choices.map(([value, label]) => (
                    <Flex
                      asChild
                      key={value}
                      align="center"
                      gap="2"
                      style={{ minHeight: 44, cursor: value === 'stored' && !s3PairKeepable ? 'not-allowed' : 'pointer' }}
                    >
                      <label>
                        <RadioGroup.Item value={value} disabled={value === 'stored' && !s3PairKeepable} />
                        <Text size="2">{label}</Text>
                      </label>
                    </Flex>
                  ))}
                </Flex>
              </RadioGroup.Root>
            </Flex>
          )}
          {showS3Keys && (
            <Flex gap="3" direction={{ initial: 'column', sm: 'row' }}>
              <Flex direction="column" gap="1" style={{ flex: 1 }}>
                <Text as="label" htmlFor={field('s3-access-key')} size="2" weight="medium" style={labelStyle}>
                  {t('onboarding.stepStorage.accessKeyLabel')}
                </Text>
                <TextField.Root
                  id={field('s3-access-key')}
                  placeholder={t('onboarding.stepStorage.accessKeyPlaceholder')}
                  value={form.s3AccessKeyId ?? ''}
                  onChange={(e) => onKeyChange('s3AccessKeyId', e.target.value)}
                  disabled={disabled}
                  autoComplete="off"
                />
              </Flex>
              <Flex direction="column" gap="1" style={{ flex: 1 }}>
                <Text as="label" htmlFor={field('s3-secret-key')} size="2" weight="medium" style={labelStyle}>
                  {t('onboarding.stepStorage.secretKeyLabel')}
                </Text>
                <SecretTextField
                  id={field('s3-secret-key')}
                  masked={!showSecret}
                  placeholder={t('onboarding.stepStorage.secretKeyPlaceholder')}
                  value={form.s3SecretAccessKey ?? ''}
                  onChange={(e) => onKeyChange('s3SecretAccessKey', e.target.value)}
                  disabled={disabled}
                >
                  <TextField.Slot side="right">
                    <PasswordRevealButton shown={showSecret} onToggle={() => setShowSecret((v) => !v)} />
                  </TextField.Slot>
                </SecretTextField>
              </Flex>
            </Flex>
          )}
          {s3Hint && (
            <Text
              size="1"
              role={s3Mode === 'partial' || keepRefused ? 'alert' : undefined}
              style={{ color: s3Mode === 'partial' || keepRefused ? 'var(--red-11)' : 'var(--gray-11)', marginTop: '-12px' }}
            >
              {s3Hint}
            </Text>
          )}
          <Flex direction="column" gap="1">
            <Text as="label" htmlFor={field('s3-bucket')} size="2" weight="medium" style={labelStyle}>
              {t('onboarding.stepStorage.bucketLabel')}
            </Text>
            <TextField.Root
              id={field('s3-bucket')}
              placeholder={t('onboarding.stepStorage.bucketPlaceholder')}
              value={form.s3BucketName ?? ''}
              onChange={(e) => onChange('s3BucketName', e.target.value)}
              disabled={disabled}
            />
          </Flex>
          <Flex direction="column" gap="1">
            <Text as="label" htmlFor={field('s3-region')} size="2" weight="medium" style={labelStyle}>
              {t('onboarding.stepStorage.regionLabel')}
            </Text>
            {/* Free text with suggestions: any region the API accepts can be entered, not only the listed ones. */}
            <TextField.Root
              id={field('s3-region')}
              list={field('s3-regions')}
              size="3"
              style={{ minHeight: 44 }}
              placeholder={t('onboarding.stepStorage.regionPlaceholder')}
              value={form.s3Region ?? ''}
              onChange={(e) => onChange('s3Region', e.target.value)}
              disabled={disabled}
              autoComplete="off"
            />
            <datalist id={field('s3-regions')}>
              {S3_REGIONS.map(([code, name]) => (
                <option key={code} value={code}>
                  {name}
                </option>
              ))}
            </datalist>
          </Flex>
        </>
      )}

      {form.providerType === 'azureBlob' && (
        <>
          <Text size="1" style={{ color: 'var(--gray-11)' }}>
            {t('onboarding.stepStorage.azureUploadNote')}
          </Text>
          <Flex direction="column" gap="1">
            <Text as="label" htmlFor={field('azure-account')} size="2" weight="medium" style={labelStyle}>
              {t('onboarding.stepStorage.accountNameLabel')}
            </Text>
            <TextField.Root
              id={field('azure-account')}
              placeholder={t('onboarding.stepStorage.accountNamePlaceholder')}
              value={form.accountName ?? ''}
              onChange={(e) => onChange('accountName', e.target.value)}
              disabled={disabled}
              autoComplete="off"
            />
          </Flex>
          <AuthChoice<AzureAuth>
            labelId={field('azure-auth')}
            value={azureAuth}
            options={[
              ['accountKey', t('onboarding.stepStorage.azureUseAccountKey')],
              ['identity', t('onboarding.stepStorage.azureUseIdentity')],
            ]}
            onChange={(value) => onChange('azureAuth', value)}
            disabled={disabled}
          />
          {azureAuth === 'identity' && (
            <Text size="1" style={{ color: 'var(--gray-11)', marginTop: '-12px' }}>
              {t('onboarding.stepStorage.azureIdentityHint')}
            </Text>
          )}
          {azureAuth === 'accountKey' && (
          <Flex direction="column" gap="1">
            <Text as="label" htmlFor={field('azure-key')} size="2" weight="medium" style={labelStyle}>
              {t('onboarding.stepStorage.accountKeyLabel')}
            </Text>
            <SecretTextField
              id={field('azure-key')}
              masked={!showAccountKey}
              placeholder={
                accountKeyKept
                  ? t('onboarding.stepStorage.storedSecretPlaceholder')
                  : t('onboarding.stepStorage.accountKeyPlaceholder')
              }
              value={form.accountKey ?? ''}
              onChange={(e) => onChange('accountKey', e.target.value)}
              disabled={disabled}
            >
              <TextField.Slot side="right">
                <PasswordRevealButton shown={showAccountKey} onToggle={() => setShowAccountKey((v) => !v)} />
              </TextField.Slot>
            </SecretTextField>
          </Flex>
          )}
          <Flex direction="column" gap="1">
            <Text as="label" htmlFor={field('azure-container')} size="2" weight="medium" style={labelStyle}>
              {t('onboarding.stepStorage.containerLabel')}
            </Text>
            <TextField.Root
              id={field('azure-container')}
              placeholder={t('onboarding.stepStorage.containerPlaceholder')}
              value={form.containerName ?? ''}
              onChange={(e) => onChange('containerName', e.target.value)}
              disabled={disabled}
            />
          </Flex>
        </>
      )}

      {form.providerType === 'gcs' && (
        <>
          <Flex direction="column" gap="1">
            <Text as="label" htmlFor={field('gcs-bucket')} size="2" weight="medium" style={labelStyle}>
              {t('onboarding.stepStorage.bucketLabel')}
            </Text>
            <TextField.Root
              id={field('gcs-bucket')}
              placeholder={t('onboarding.stepStorage.bucketPlaceholder')}
              value={form.gcsBucketName ?? ''}
              onChange={(e) => onChange('gcsBucketName', e.target.value)}
              disabled={disabled}
              autoComplete="off"
            />
          </Flex>
          <AuthChoice<GcsAuth>
            labelId={field('gcs-auth')}
            value={gcsAuth}
            options={[
              ['serviceAccountKey', t('onboarding.stepStorage.gcsUseKey')],
              ['applicationDefault', t('onboarding.stepStorage.gcsUseIdentity')],
            ]}
            onChange={(value) => onChange('gcsAuth', value)}
            disabled={disabled}
          />
          {gcsAuth === 'applicationDefault' ? (
            <Text size="1" style={{ color: 'var(--gray-11)', marginTop: '-12px' }}>
              {t('onboarding.stepStorage.gcsIdentityHint')}
            </Text>
          ) : (
            <Flex direction="column" gap="1">
              <Text as="label" htmlFor={field('gcs-key')} size="2" weight="medium" style={labelStyle}>
                {t('onboarding.stepStorage.gcsKeyLabel')}
              </Text>
              <input
                id={field('gcs-key')}
                type="file"
                accept=".json,application/json"
                disabled={disabled}
                style={{ minHeight: 44 }}
                onChange={(e) => {
                  const file = e.target.files?.[0];
                  // Emptied, so choosing the same file again (after a save blanked the key) fires a change.
                  e.target.value = '';
                  readGcsKey(file);
                }}
              />
              {form.gcsKeyFile === 'unreadable' && (
                <Text size="1" role="alert" style={{ color: 'var(--red-11)' }}>
                  {t('onboarding.stepStorage.gcsKeyUnreadable')}
                </Text>
              )}
              {form.gcsKeyFile === 'empty' && (
                <Text size="1" role="alert" style={{ color: 'var(--red-11)' }}>
                  {t('onboarding.stepStorage.gcsKeyEmpty')}
                </Text>
              )}
              {gcsKeyKept && !form.gcsServiceAccountKey && !form.gcsKeyFile && (
                <Text size="1" style={{ color: 'var(--gray-11)' }}>
                  {t('onboarding.stepStorage.gcsKeyStored')}
                </Text>
              )}
            </Flex>
          )}
        </>
      )}

      {form.providerType === 'local' && (
        <>
          <Flex direction="column" gap="1">
            <Text as="label" htmlFor={field('local-mount')} size="2" weight="medium" style={labelStyle}>
              {t('onboarding.stepStorage.mountNameLabel')}
            </Text>
            <TextField.Root
              id={field('local-mount')}
              placeholder={t('onboarding.stepStorage.mountNamePlaceholder')}
              value={form.mountName ?? ''}
              onChange={(e) => onChange('mountName', e.target.value)}
              disabled={disabled}
            />
          </Flex>
          <Flex direction="column" gap="1">
            <Text as="label" htmlFor={field('local-base-url')} size="2" weight="medium" style={labelStyle}>
              {t('onboarding.stepStorage.baseUrlLabel')}
            </Text>
            <TextField.Root
              id={field('local-base-url')}
              placeholder={t('onboarding.stepStorage.baseUrlPlaceholder')}
              value={form.baseUrl ?? ''}
              onChange={(e) => onChange('baseUrl', e.target.value)}
              disabled={disabled}
            />
          </Flex>
        </>
      )}
    </Flex>
  );
}
