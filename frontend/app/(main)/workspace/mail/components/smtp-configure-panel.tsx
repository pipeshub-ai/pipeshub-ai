'use client';

import { PasswordRevealButton } from '@/app/components/ui/password-reveal-button';
import React, { useState, useCallback, useEffect } from 'react';
import { useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';
import { Flex, Box, Text, TextField, Button, Switch } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { ShowStoredValuesButton } from '@/app/components/ui/show-stored-values-button';
import { WorkspaceRightPanel } from '../../components/workspace-right-panel';
import { isValidEmail } from '@/lib/utils/validators';
import { CONFIG_SECRET_PLACEHOLDER } from '@/lib/constants/config-secret-placeholder';
import { InheritedConfigNotice } from '@/config';
import { useRevealScope, useSecretRevealAvailable } from '@/lib/hooks/use-secret-reveal-available';
import { SmtpApi } from '../api';
import type { SmtpConfig, SmtpFormData, SmtpFormErrors } from '../types';
import { SecretTextField } from '@/app/components/ui/secret-text-field';

const INHERITABLE_SECRET_KEYS = ['host', 'username', 'fromEmail', 'password'] as const;
/** Always encrypted, so there is nothing to allow. */
const IMPLICIT_TLS_PORT = 465;

// ============================================================
// Types
// ============================================================

interface SmtpConfigurePanelProps {
  open: boolean;
  isConfigured: boolean;
  onClose: () => void;
  onSaveSuccess: () => void;
  /** Pre-fill from API */
  initialConfig: SmtpConfig | null;
  onSave: (config: SmtpConfig) => Promise<void>;
}

// ============================================================
// Helpers
// ============================================================

function validate(form: SmtpFormData, t: TFunction): SmtpFormErrors {
  const errors: SmtpFormErrors = {};
  if (!form.host.trim()) errors.host = t('workspace.mail.errors.hostRequired');
  if (form.port === '' || form.port === undefined) {
    errors.port = t('workspace.mail.errors.portRequired');
  } else {
    const p = Number(form.port);
    if (!Number.isInteger(p) || p < 1 || p > 65535) errors.port = t('workspace.mail.errors.portInvalid');
  }
  if (!form.fromEmail.trim()) {
    errors.fromEmail = t('workspace.mail.errors.fromEmailRequired');
  } else if (
    form.fromEmail !== CONFIG_SECRET_PLACEHOLDER &&
    !isValidEmail(form.fromEmail.trim())
  ) {
    errors.fromEmail = t('workspace.mail.errors.fromEmailInvalid');
  }
  return errors;
}

// ============================================================
// Label + hint helper sub-component
// ============================================================

interface FieldLabelProps {
  label: string;
  hint?: string;
}

function FieldLabel({ label, hint }: FieldLabelProps) {
  return (
    <Box style={{ marginBottom: 6 }}>
      <Text size="2" weight="medium" style={{ color: 'var(--slate-12)' }}>
        {label}
      </Text>
      {hint && (
        <Text size="1" style={{ color: 'var(--slate-11)', display: 'block', marginTop: 2 }}>
          {hint}
        </Text>
      )}
    </Box>
  );
}

// ============================================================
// Component
// ============================================================

export function SmtpConfigurePanel({
  open,
  onClose,
  onSaveSuccess,
  initialConfig,
  onSave,
}: SmtpConfigurePanelProps) {
  const { t } = useTranslation();
  const [form, setForm] = useState<SmtpFormData>({
    host: '',
    port: 587,
    fromEmail: '',
    username: '',
    password: '',
    allowUnencrypted: false,
  });
  const [errors, setErrors] = useState<SmtpFormErrors>({});
  const [isSaving, setIsSaving] = useState(false);
  const [showPassword, setShowPassword] = useState(false);
  const [touched, setTouched] = useState<Set<keyof SmtpFormData>>(new Set());
  const isInherited = !!initialConfig?.inherited;
  // Saved before the choice existed: without TLS on the server, the security profile decides whether mail is sent.
  const encryptionNeverChosen =
    !!initialConfig?.host &&
    !isInherited &&
    initialConfig.allowUnencrypted === undefined &&
    Number(initialConfig.port) !== IMPLICIT_TLS_PORT;
  const revealAvailable = useSecretRevealAvailable(open);

  // ── Sync initial config in ──────────────────────────────
  useEffect(() => {
    if (!open) return;
    if (initialConfig) {
      setForm({
        host: initialConfig.host ?? '',
        port: initialConfig.port ?? 587,
        fromEmail: initialConfig.fromEmail ?? '',
        username: initialConfig.username ?? '',
        password: initialConfig.password ?? '',
        // The parent organization's choice is about its own server, not one entered here.
        allowUnencrypted: !initialConfig.inherited && initialConfig.allowUnencrypted === true,
      });
    } else {
      setForm({ host: '', port: 587, fromEmail: '', username: '', password: '', allowUnencrypted: false });
    }
    setErrors({});
    setShowPassword(false);
    setTouched(new Set());
  }, [open, initialConfig]);

  // ── Field change handler ────────────────────────────────
  const handleChange = useCallback(
    (field: keyof SmtpFormData) => (e: React.ChangeEvent<HTMLInputElement>) => {
      const raw = e.target.value;
      setForm((prev) => ({
        ...prev,
        [field]: field === 'port' ? (raw === '' ? '' : parseInt(raw, 10) || '') : raw,
      }));
      setErrors((prev) => ({ ...prev, [field]: undefined }));
      setTouched((prev) => (prev.has(field) ? prev : new Set(prev).add(field)));
    },
    [],
  );


  const [isRevealing, setIsRevealing] = useState(false);
  const canReveal =
    revealAvailable &&
    !isInherited &&
    INHERITABLE_SECRET_KEYS.some((key) => form[key] === CONFIG_SECRET_PLACEHOLDER);
  const beginReveal = useRevealScope(open ? initialConfig : null);

  // Swaps placeholders for the stored values; a field the user already edited is left as typed.
  const handleReveal = async () => {
    const stillCurrent = beginReveal();
    setIsRevealing(true);
    try {
      const stored = await SmtpApi.revealSmtpConfig();
      if (stored && stillCurrent()) {
        setForm((prev) => {
          const next = { ...prev };
          for (const key of INHERITABLE_SECRET_KEYS) {
            if (prev[key] === CONFIG_SECRET_PLACEHOLDER && typeof stored[key] === 'string') {
              next[key] = stored[key] as string;
            }
          }
          return next;
        });
        setShowPassword(true);
      }
    } catch {
      // The fields keep their placeholders, which still save correctly.
    } finally {
      setIsRevealing(false);
    }
  };

  const resolveEffectiveForm = (raw: SmtpFormData): SmtpFormData => {
    if (!isInherited) return raw;
    const effective = { ...raw };
    for (const key of INHERITABLE_SECRET_KEYS) {
      if (!touched.has(key)) {
        effective[key] = CONFIG_SECRET_PLACEHOLDER;
      }
    }
    return effective;
  };

  // ── Save ────────────────────────────────────────────────
  const handleSave = async () => {
    const effectiveForm = resolveEffectiveForm(form);
    const errs = validate(effectiveForm, t);
    if (Object.keys(errs).length > 0) {
      setErrors(errs);
      return;
    }

    setIsSaving(true);
    try {
      const payload: SmtpConfig = {
        host: effectiveForm.host.trim(),
        port: Number(effectiveForm.port),
        fromEmail: effectiveForm.fromEmail.trim(),
        ...(effectiveForm.username.trim() ? { username: effectiveForm.username.trim() } : {}),
        ...(effectiveForm.password ? { password: effectiveForm.password } : {}),
        allowUnencrypted: effectiveForm.allowUnencrypted && Number(effectiveForm.port) !== IMPLICIT_TLS_PORT,
      };
      await onSave(payload);
      onSaveSuccess();
      onClose();
    } finally {
      setIsSaving(false);
    }
  };

  // ── Doc button ──────────────────────────────────────────
  const docButton = (
    <Button
      variant="outline"
      color="gray"
      size="1"
      onClick={() => window.open('https://docs.pipeshub.com/smtp', '_blank')}
      style={{ cursor: 'pointer', gap: 'var(--space-1)' }}
    >
      <span className="material-icons-outlined" style={{ fontSize: 14 }}>open_in_new</span>
      <Text size="1">{t('workspace.bots.documentation')}</Text>
    </Button>
  );

  return (
    <WorkspaceRightPanel
      open={open}
      onOpenChange={(o) => { if (!o) onClose(); }}
      title={t('workspace.mail.panelTitle')}
      icon="mail"
      headerActions={docButton}
      primaryLabel={t('action.save')}
      secondaryLabel={t('action.cancel')}
      primaryDisabled={false}
      primaryLoading={isSaving}
      onPrimaryClick={handleSave}
      onSecondaryClick={onClose}
      iconSize={20}
    >
      <Flex direction="column" gap="5">
        <InheritedConfigNotice show={isInherited} />

        {/* ── Info banner ── */}
        <Box
          style={{
            background: 'var(--olive-a2)',
            border: '1px solid var(--accent-3)',
            borderRadius: 'var(--radius-2)',
            overflow: 'hidden',
          }}
        >
          <Flex
            align="center"
            gap="3"
            style={{
              background: 'var(--accent-a3)',
              padding: '10px 12px',
            }}
          >
            <Box
              style={{
                background: 'var(--olive-a3)',
                borderRadius: 'var(--radius-1)',
                padding: 8,
                flexShrink: 0,
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'center',
              }}
            >
              <MaterialIcon name="info" size={16} color="var(--accent-11)" />
            </Box>
            <Text size="1" style={{ color: 'var(--slate-11)', lineHeight: '18px' }}>
              {t('workspace.mail.infoBanner')}
            </Text>
          </Flex>
        </Box>

        {/* ── Fields box ── */}
        <Box
          style={{
            background: 'var(--olive-a2)',
            border: '1px solid var(--olive-3)',
            borderRadius: 'var(--radius-2)',
            padding: 'var(--space-4)',
          }}
        >
          <Flex direction="column" gap="5">
            {canReveal ? (
              <Flex justify="end">
                <ShowStoredValuesButton
                  loading={isRevealing}
                  onClick={() => void handleReveal()}
                />
              </Flex>
            ) : null}

            {/* ── SMTP Host ── */}
            <Box>
              <FieldLabel
                label={t('workspace.mail.fields.host')}
                hint={t('workspace.mail.fields.hostHint')}
              />
              <TextField.Root
                placeholder={t('workspace.mail.configPanel.hostPlaceholder')}
                value={form.host}
                onChange={handleChange('host')}
                color={errors.host ? 'red' : undefined}
              >
                <TextField.Slot>
                  <MaterialIcon name="dns" size={16} color="var(--slate-11)" />
                </TextField.Slot>
              </TextField.Root>
              {errors.host && (
                <Text size="1" style={{ color: 'var(--red-a11)', marginTop: 'var(--space-1)', display: 'block' }}>
                  {errors.host}
                </Text>
              )}
            </Box>

            {/* ── Port ── */}
            <Box>
              <FieldLabel
                label={t('workspace.mail.fields.port')}
                hint={t('workspace.mail.fields.portHint')}
              />
              <TextField.Root
                type="number"
                placeholder="587"
                value={form.port === '' ? '' : String(form.port)}
                onChange={handleChange('port')}
                color={errors.port ? 'red' : undefined}
              >
                <TextField.Slot>
                  <MaterialIcon name="cell_tower" size={16} color="var(--slate-11)" />
                </TextField.Slot>
              </TextField.Root>
              {errors.port && (
                <Text size="1" style={{ color: 'var(--red-a11)', marginTop: 'var(--space-1)', display: 'block' }}>
                  {errors.port}
                </Text>
              )}
            </Box>

            {/* ── From Email Address ── */}
            <Box>
              <FieldLabel
                label={t('workspace.mail.fields.fromEmail')}
                hint={t('workspace.mail.fields.fromEmailHint')}
              />
              <TextField.Root
                type="email"
                placeholder={t('workspace.mail.configPanel.fromEmailPlaceholder')}
                value={form.fromEmail}
                onChange={handleChange('fromEmail')}
                color={errors.fromEmail ? 'red' : undefined}
              >
                <TextField.Slot>
                  <MaterialIcon name="mail" size={16} color="var(--slate-11)" />
                </TextField.Slot>
              </TextField.Root>
              {errors.fromEmail && (
                <Text size="1" style={{ color: 'var(--red-a11)', marginTop: 'var(--space-1)', display: 'block' }}>
                  {errors.fromEmail}
                </Text>
              )}
            </Box>

            {/* ── Username (Optional) ── */}
            <Box>
              <FieldLabel
                label={t('workspace.mail.fields.username')}
                hint={t('workspace.mail.fields.usernameHint')}
              />
              <TextField.Root
                placeholder={t('workspace.mail.fields.usernamePlaceholder')}
                value={form.username}
                onChange={handleChange('username')}
              >
                <TextField.Slot>
                  <MaterialIcon name="manage_accounts" size={16} color="var(--slate-11)" />
                </TextField.Slot>
              </TextField.Root>
            </Box>

            {/* ── Password (Optional) ── */}
            <Box>
              <FieldLabel
                label={t('workspace.mail.fields.password')}
                hint={t('workspace.mail.fields.passwordHint')}
              />
              <SecretTextField
                masked={!showPassword}
                placeholder="••••••••••••••••••••"
                value={form.password}
                onChange={handleChange('password')}
              >
                <TextField.Slot>
                  <MaterialIcon name="lock" size={16} color="var(--slate-11)" />
                </TextField.Slot>
                <TextField.Slot side="right">
                  <PasswordRevealButton shown={showPassword} onToggle={() => setShowPassword((v) => !v)} />
                </TextField.Slot>
              </SecretTextField>
            </Box>

            {/* ── Allow unencrypted connection ── */}
            {encryptionNeverChosen && (
              <Text as="p" size="1" role="note" style={{ color: 'var(--amber-11)' }}>
                {t('workspace.mail.fields.encryptionNotChosen')}
              </Text>
            )}
            {Number(form.port) !== IMPLICIT_TLS_PORT && (
              <Flex align="center" justify="between" gap="4">
                <FieldLabel
                  label={t('workspace.mail.fields.allowUnencrypted')}
                  hint={t('workspace.mail.fields.allowUnencryptedHint')}
                />
                <Switch
                  aria-label={t('workspace.mail.fields.allowUnencrypted')}
                  checked={form.allowUnencrypted}
                  onCheckedChange={(checked) => setForm((prev) => ({ ...prev, allowUnencrypted: checked }))}
                  style={{ flexShrink: 0, cursor: 'pointer' }}
                />
              </Flex>
            )}
          </Flex>
        </Box>
      </Flex>
    </WorkspaceRightPanel>
  );
}
