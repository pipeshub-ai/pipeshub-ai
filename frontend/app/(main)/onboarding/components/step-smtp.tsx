'use client';

import { PasswordRevealButton } from '@/app/components/ui/password-reveal-button';
import React, { useState, useEffect, useRef } from 'react';
import { Flex, Box, Text, Button, Switch, TextField, Spinner } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { InfoBanner } from './info-banner';
import { useOnboardingStore } from '../store';
import { getSmtpConfig, saveSmtpConfig } from '../api';
import type { SmtpFormData, OnboardingStepId } from '../types';
import { SecretTextField } from '@/app/components/ui/secret-text-field';
import { FormFieldsSkeleton } from '@/app/components/data-display/page-skeletons';

interface StepSmtpProps {
  onSuccess: (nextStep: OnboardingStepId | null) => void;
}

export function StepSmtp({
  onSuccess,
}: StepSmtpProps) {
  const { t } = useTranslation();
  const { smtp, setSmtp, markStepCompleted, unmarkStepCompleted, submitting, setSubmitting, setSubmitStatus } =
    useOnboardingStore();

  const [form, setForm] = useState<SmtpFormData>({
    host: smtp.host,
    port: smtp.port ?? 587,
    fromEmail: smtp.fromEmail,
    username: smtp.username,
    password: smtp.password,
    allowUnencrypted: smtp.allowUnencrypted,
  });

  const [showPassword, setShowPassword] = useState(false);
  const [loadingConfig, setLoadingConfig] = useState(true);
  const isDirtyRef = useRef(false);

  // Mark step as pre-completed when GET fills required fields (host + fromEmail)
  useEffect(() => {
    if (!loadingConfig && !isDirtyRef.current) {
      if (form.host.trim() !== '' && form.fromEmail.trim() !== '') {
        markStepCompleted('smtp');
      }
    }
  }, [form, loadingConfig]);

  useEffect(() => {
    getSmtpConfig()
      .then((config) => {
        setForm((prev) => ({ ...prev, ...config }));
      })
      .catch(() => { /* use defaults */ })
      .finally(() => setLoadingConfig(false));
  }, []);

  const handleChange = <K extends keyof SmtpFormData>(field: K, value: SmtpFormData[K]) => {
    isDirtyRef.current = true;
    unmarkStepCompleted('smtp');
    setForm((prev) => ({ ...prev, [field]: value }));
  };

  const handleSubmit = async () => {
    setSubmitting(true);
    setSubmitStatus('loading');
    setSmtp(form);

    try {
      await saveSmtpConfig(form);
      setSubmitStatus('success');
      onSuccess(null);
    } catch {
      setSubmitStatus('error');
    } finally {
      setSubmitting(false);
    }
  };

  // host and fromEmail are the two required SMTP fields
  const isFormValid = form.host.trim() !== '' && form.fromEmail.trim() !== '';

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
      {/* Fixed Sub-header */}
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
          {t('onboarding.stepHeading', { name: t('onboarding.stepSmtp.stepName') })}
        </Text>
      </Box>

      {/* Scrollable fields */}
      <Box style={{ flex: 1, minHeight: 0, overflowY: 'auto', padding: '24px' }}>
        <Flex direction="column" gap="6">
        <InfoBanner message={t('onboarding.stepSmtp.infoBanner')} />
        {/* SMTP Host */}
        <Flex direction="column" gap="1">
          <Text size="2" weight="medium" style={{ color: 'var(--gray-12)' }}>
            {t('onboarding.stepSmtp.hostLabel')}
          </Text>
          <TextField.Root
            placeholder={t('onboarding.stepSmtp.hostPlaceholder')}
            value={form.host}
            onChange={(e) => handleChange('host', e.target.value)}
            disabled={submitting}
          />
        </Flex>

        {/* Port */}
        <Flex direction="column" gap="1">
          <Text size="2" weight="medium" style={{ color: 'var(--gray-12)' }}>
            {t('onboarding.stepSmtp.portLabel')}
          </Text>
          <TextField.Root
            placeholder={t('onboarding.stepSmtp.portPlaceholder')}
            value={String(form.port)}
            onChange={(e) => handleChange('port', Number(e.target.value))}
            disabled={submitting}
            type="number"
          />
        </Flex>

        {/* From Email */}
        <Flex direction="column" gap="1">
          <Text size="2" weight="medium" style={{ color: 'var(--gray-12)' }}>
            {t('onboarding.stepSmtp.fromEmailLabel')}
          </Text>
          <TextField.Root
            placeholder={t('onboarding.stepSmtp.fromEmailPlaceholder')}
            value={form.fromEmail}
            onChange={(e) => handleChange('fromEmail', e.target.value)}
            disabled={submitting}
            type="email"
          />
        </Flex>

        {/* Username + Password row */}
        <Flex gap="2">
          <Flex direction="column" gap="1" style={{ flex: 1 }}>
            <Text size="2" weight="medium" style={{ color: 'var(--gray-12)' }}>
              {t('onboarding.stepSmtp.usernameLabel')}
            </Text>
            <TextField.Root
              placeholder={t('onboarding.stepSmtp.usernamePlaceholder')}
              value={form.username}
              onChange={(e) => handleChange('username', e.target.value)}
              disabled={submitting}
            />
          </Flex>
          <Flex direction="column" gap="1" style={{ flex: 1 }}>
            <Text size="2" weight="medium" style={{ color: 'var(--gray-12)' }}>
              {t('onboarding.stepSmtp.passwordLabel')}
            </Text>
            <SecretTextField
              masked={!showPassword}
              placeholder={t('onboarding.stepSmtp.passwordPlaceholder')}
              value={form.password}
              onChange={(e) => handleChange('password', e.target.value)}
              disabled={submitting}
            >
              <TextField.Slot side="right">
                <PasswordRevealButton shown={showPassword} onToggle={() => setShowPassword((v) => !v)} />
              </TextField.Slot>
            </SecretTextField>
          </Flex>
        </Flex>

        {/* Allow unencrypted connection; port 465 is always encrypted */}
        {form.port !== 465 && (
          <Flex align="center" justify="between" gap="4">
            <Box>
              <Text as="div" size="2" weight="medium" style={{ color: 'var(--gray-12)' }}>
                {t('workspace.mail.fields.allowUnencrypted')}
              </Text>
              <Text as="div" size="1" style={{ color: 'var(--gray-11)' }}>
                {t('workspace.mail.fields.allowUnencryptedHint')}
              </Text>
            </Box>
            <Switch
              aria-label={t('workspace.mail.fields.allowUnencrypted')}
              checked={form.allowUnencrypted === true}
              onCheckedChange={(checked) => handleChange('allowUnencrypted', checked)}
              disabled={submitting}
              style={{ flexShrink: 0 }}
            />
          </Flex>
        )}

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
