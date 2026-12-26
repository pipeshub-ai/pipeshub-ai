'use client';

import { MailSkeleton } from '@/app/(main)/workspace/components/settings-skeletons';
import React, { useState, useEffect, useCallback, useRef } from 'react';
import { useSetupRequiredStore } from '@/lib/store/setup-required-store';
import { useTranslation } from 'react-i18next';
import { useRouter } from 'next/navigation';
import {
  Box,
  Flex,
  Text,
  Heading,
  Button,
  Badge,
  Callout,
  IconButton,
  Switch,
  Tooltip,
} from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { useToastStore } from '@/lib/store/toast-store';
import { isProcessedError, toastApiFailure } from '@/lib/api';
import { useUserStore, selectIsAdmin, selectIsProfileInitialized } from '@/lib/store/user-store';
import { SmtpApi } from './api';
import { StoredSettingsBanner } from '@/app/components/stored-settings-banner';
import { claimStoredSettingsError, type StoredSettingsErrorKind } from '@/lib/api/stored-settings-error';
import { SmtpConfigurePanel } from './components/smtp-configure-panel';
import type { SmtpConfig } from './types';
import { LoadFailed } from '@/app/(main)/workspace/components/load-failed';
import { SettingsPageContainer } from '@/app/(main)/workspace/components/settings-page-container';
import { ConfirmationDialog } from '@/app/(main)/workspace/components/confirmation-dialog';

// ============================================================
// Page
// ============================================================

/** Trying again cannot help when the change would leave no way to sign in: the title says what does. */
function failureTitleKey(error: unknown): string {
  return isProcessedError(error) && error.reasonCode === 'sign_in_needs_mail'
    ? 'workspace.mail.toasts.needsOtherSignIn'
    : 'workspace.mail.toasts.actionFailed';
}

export default function MailPage() {
  const { t } = useTranslation();
  const router = useRouter();
  const addToast = useToastStore((s) => s.addToast);
  const isAdmin = useUserStore(selectIsAdmin);
  const isProfileInitialized = useUserStore(selectIsProfileInitialized);

  const [isConfigured, setIsConfigured] = useState(false);
  const [smtpConfig, setSmtpConfig] = useState<SmtpConfig | null>(null);
  const [isLoading, setIsLoading] = useState(true);
  const [settingsError, setSettingsError] = useState<StoredSettingsErrorKind | null>(null);
  const [loadFailed, setLoadFailed] = useState(false);
  const [panelOpen, setPanelOpen] = useState(false);
  const [turnOffOpen, setTurnOffOpen] = useState(false);
  const [deleteOpen, setDeleteOpen] = useState(false);
  const [isMutating, setIsMutating] = useState(false);
  // Set by the banner's "Replace stored settings": the panel opens empty and its save is sent as an explicit replacement.
  const [replacing, setReplacing] = useState(false);

  const isEnabled = smtpConfig?.enabled !== false;
  // An inherited config belongs to the parent organization; it is not ours to turn off or delete.
  const canManage = isConfigured && !smtpConfig?.inherited;

  useEffect(() => {
    if (isProfileInitialized && isAdmin === false) {
      router.replace('/workspace/general');
    }
  }, [isProfileInitialized, isAdmin, router]);

  // ── Load SMTP status ──────────────────────────────────────
  // Also asked after a save, and after a failed request, which may still have changed what is stored.
  const refreshSmtpConfig = useCallback(async (): Promise<SmtpConfig | null> => {
    try {
      const config = await SmtpApi.getSmtpConfig();
      setSettingsError(null);
      setLoadFailed(false);
      setSmtpConfig(config);
      setIsConfigured(!!config?.inherited || (!!config?.host && !!config?.fromEmail));
      return config;
    } catch (error) {
      // Settings that cannot be read are shown as such, never as "Not configured".
      const kind = claimStoredSettingsError(error);
      setSettingsError(kind);
      setLoadFailed(!kind);
      setSmtpConfig(null);
      setIsConfigured(false);
      return null;
    }
  }, []);

  const loadSmtpConfig = useCallback(async () => {
    setIsLoading(true);
    await refreshSmtpConfig();
    setIsLoading(false);
  }, [refreshSmtpConfig]);

  useEffect(() => {
    if (!isProfileInitialized || isAdmin !== true) return;
    loadSmtpConfig();
  }, [isProfileInitialized, isAdmin, loadSmtpConfig]);

  const asked = useRef(false);
  // ── Save SMTP config ──────────────────────────────────────
  const handleSave = useCallback(
    async (config: SmtpConfig) => {
      asked.current = useSetupRequiredStore.getState().missing.includes('smtp');
      await SmtpApi.saveSmtpConfig(config, { replaceUnreadable: replacing });
    },
    [replacing],
  );

  // ── After successful save ─────────────────────────────────
  const handleSaveSuccess = useCallback(async () => {
    // Refresh config status
    const config = await refreshSmtpConfig();
    setReplacing(false);
    // A save never turns email back on, so a card that was asking for it stays.
    if (asked.current && config?.enabled === false) useSetupRequiredStore.getState().show(['smtp']);
    addToast({
      variant: 'success',
      title: t('workspace.mail.toasts.saved'),
      description: t('workspace.mail.toasts.savedDescription'),
    });
  }, [addToast, refreshSmtpConfig]);

  const handleSetEnabled = useCallback(
    async (enabled: boolean) => {
      setIsMutating(true);
      try {
        await SmtpApi.setSmtpEnabled(enabled);
        setSmtpConfig((prev) => (prev ? { ...prev, enabled } : prev));
        setTurnOffOpen(false);
        addToast({
          variant: 'success',
          title: enabled ? t('workspace.mail.toasts.turnedOn') : t('workspace.mail.toasts.turnedOff'),
        });
      } catch (err: unknown) {
        toastApiFailure(err, t(failureTitleKey(err)));
        setTurnOffOpen(false);
        await refreshSmtpConfig();
      } finally {
        setIsMutating(false);
      }
    },
    [addToast, t, refreshSmtpConfig],
  );

  const handleDelete = useCallback(async () => {
    setIsMutating(true);
    try {
      await SmtpApi.deleteSmtpConfig();
      setSmtpConfig(null);
      setIsConfigured(false);
      setDeleteOpen(false);
      addToast({ variant: 'success', title: t('workspace.mail.toasts.deleted') });
    } catch (err: unknown) {
      toastApiFailure(err, t(failureTitleKey(err)));
      setDeleteOpen(false);
      await refreshSmtpConfig();
    } finally {
      setIsMutating(false);
    }
  }, [addToast, t, refreshSmtpConfig]);

  // Prevent rendering while profile is unresolved or for non-admin (redirect above).
  if (!isProfileInitialized || isAdmin === false) {
    return null;
  }

  // ── Loading state ─────────────────────────────────────────
  if (isLoading) {
    return (
      <MailSkeleton />
    );
  }

  if (loadFailed) {
    return (
      <Box style={{ height: '100%', overflowY: 'auto' }}>
        <SettingsPageContainer>
          <Heading size="5" weight="medium" style={{ color: 'var(--slate-12)' }}>
            {t('workspace.mail.title')}
          </Heading>
          <LoadFailed onRetry={() => void loadSmtpConfig()} />
        </SettingsPageContainer>
      </Box>
    );
  }

  // ── Render ────────────────────────────────────────────────
  return (
    <Box style={{ height: '100%', overflowY: 'auto' }}>
      <SettingsPageContainer>
        {/* ── Page header ── */}
        <Flex align="start" justify="between" wrap="wrap" gap="3" style={{ marginBottom: 'var(--space-6)' }}>
          <Box style={{ flex: '1 1 240px', minWidth: 0 }}>
            <Heading size="5" weight="medium" style={{ color: 'var(--slate-12)' }}>
              {t('workspace.mail.title')}
            </Heading>
            <Text size="2" style={{ color: 'var(--slate-11)', marginTop: 'var(--space-1)', display: 'block' }}>
              {t('workspace.mail.subtitle')}
            </Text>
          </Box>

          <Button
            variant="outline"
            color="gray"
            size="2"
            onClick={() => window.open('https://docs.pipeshub.com/smtp', '_blank')}
            style={{ cursor: 'pointer', flexShrink: 0, gap: 6 }}
          >
            <span className="material-icons-outlined" style={{ fontSize: 15 }}>
              open_in_new
            </span>
            {t('workspace.bots.documentation')}
          </Button>
        </Flex>

        {/* In the content column, above the section it is about. */}
        {settingsError && (
          <Box mb="5">
            <StoredSettingsBanner
              kind={settingsError}
              onReplace={
                isAdmin
                  ? () => {
                      setReplacing(true);
                      setPanelOpen(true);
                    }
                  : undefined
              }
            />
          </Box>
        )}

        {/* ── Server Configuration Section ── */}
        <Flex
          direction="column"
          style={{
            border: '1px solid var(--olive-3)',
            borderRadius: 'var(--radius-1)',
            background: 'var(--olive-2)',
            marginBottom: 'var(--space-5)',
          }}
        >
          {/* Section header */}
          <Box style={{ padding: '14px 16px' }}>
            <Text size="3" weight="medium" style={{ color: 'var(--slate-12)', display: 'block' }}>
              {t('workspace.mail.serverConfig')}
            </Text>
            <Text
              size="1"
              style={{ color: 'var(--slate-11)', display: 'block', marginTop: 2, fontWeight: 300 }}
            >
              {t('workspace.mail.serverConfigDescription')}
            </Text>
          </Box>
          <Box px="4">
            <Box style={{ height: 1, background: 'var(--olive-3)' }} />
          </Box>

          {/* SMTP row */}
          <Box style={{ padding: '12px 14px' }}>
              <Flex
                align="center"
                gap="3"
                style={{
                  padding: '12px 14px',
                  border: '1px solid var(--slate-3)',
                  borderRadius: 'var(--radius-1)',
                  background: 'var(--olive-2)',
                  backdropFilter: 'var(--frost-filter)',
                }}
              >
                {/* Mail icon box */}
                <Flex
                  align="center"
                  justify="center"
                  style={{
                    padding: 'var(--space-2)',
                    borderRadius: 'var(--radius-2)',
                    backgroundColor: 'var(--slate-a2)',
                    flexShrink: 0,
                  }}
                >
                  <MaterialIcon name="mail" size={16} color="var(--slate-11)" />
                </Flex>

                {/* Label + description */}
                <Box style={{ flex: 1, minWidth: 0 }}>
                  <Text
                    size="2"
                    weight="medium"
                    style={{ color: 'var(--slate-12)', display: 'block' }}
                  >
                    {t('workspace.mail.smtp')}
                  </Text>
                  <Text
                    size="1"
                    style={{
                      color: 'var(--slate-11)',
                      display: 'block',
                      marginTop: 2,
                      fontWeight: 300,
                      overflow: 'hidden',
                      textOverflow: 'ellipsis',
                      whiteSpace: 'nowrap',
                    }}
                  >
                    {t('workspace.mail.subtitle')}
                  </Text>
                </Box>

                {/* Can't be read / Configured / Turned off / Not Configured badge */}
                <Badge
                  color={settingsError === 'unreadable' ? 'red' : !isConfigured ? 'orange' : isEnabled ? 'green' : 'gray'}
                  variant="soft"
                  size="1"
                  style={{ flexShrink: 0 }}
                >
                  {settingsError === 'unreadable'
                    ? t('storedSettings.badge')
                    : !isConfigured
                      ? t('workspace.mail.notConfigured')
                      : isEnabled
                        ? t('workspace.mail.configured')
                        : t('workspace.mail.turnedOff')}
                </Badge>

                {canManage && (
                  <Tooltip content={t('workspace.mail.emailSending')}>
                    <Switch
                      size="1"
                      checked={isEnabled}
                      disabled={isMutating}
                      aria-label={t('workspace.mail.emailSending')}
                      onCheckedChange={(checked) => {
                        if (checked) void handleSetEnabled(true);
                        else setTurnOffOpen(true);
                      }}
                      style={{ flexShrink: 0, cursor: 'pointer' }}
                    />
                  </Tooltip>
                )}

                {/* Settings / configure button */}
                <IconButton
                  variant="ghost"
                  color="gray"
                  size="2"
                  className="touch-hit"
                  aria-label={t('workspace.mail.serverConfig')}
                  onClick={() => setPanelOpen(true)}
                  disabled={settingsError === 'unreadable'}
                  style={{ cursor: 'pointer', flexShrink: 0 }}
                >
                  <MaterialIcon name="settings" size={18} color="var(--slate-11)" />
                </IconButton>

                {canManage && (
                  <IconButton
                    variant="ghost"
                    color="red"
                    size="2"
                    className="touch-hit"
                    aria-label={t('workspace.mail.deleteSmtp')}
                    disabled={isMutating}
                    onClick={() => setDeleteOpen(true)}
                    style={{ cursor: 'pointer', flexShrink: 0 }}
                  >
                    <MaterialIcon name="delete" size={18} color="var(--red-11)" />
                  </IconButton>
                )}
              </Flex>
          </Box>
        </Flex>
      </SettingsPageContainer>

      {/* ── SMTP Configure Panel ── */}
      <SmtpConfigurePanel
        open={panelOpen}
        isConfigured={isConfigured}
        initialConfig={smtpConfig}
        onClose={() => {
          setPanelOpen(false);
          setReplacing(false);
        }}
        onSaveSuccess={handleSaveSuccess}
        onSave={handleSave}
      />

      <ConfirmationDialog
        open={turnOffOpen}
        onOpenChange={setTurnOffOpen}
        title={t('workspace.mail.turnOffDialog.title')}
        message={t('workspace.mail.turnOffDialog.message')}
        confirmLabel={t('workspace.mail.turnOffDialog.confirm')}
        confirmLoadingLabel={t('workspace.mail.turnOffDialog.confirm')}
        confirmVariant="danger"
        isLoading={isMutating}
        onConfirm={() => void handleSetEnabled(false)}
      />

      <ConfirmationDialog
        open={deleteOpen}
        onOpenChange={setDeleteOpen}
        title={t('workspace.mail.deleteDialog.title')}
        message={
          <Flex direction="column" gap="3">
            <Callout.Root color="red" size="1">
              <Callout.Icon>
                <MaterialIcon name="warning" size={16} color="var(--red-11)" />
              </Callout.Icon>
              <Callout.Text>{t('workspace.mail.deleteDialog.warning')}</Callout.Text>
            </Callout.Root>
            <Text size="2" style={{ color: 'var(--slate-11)' }}>
              {t('workspace.mail.deleteDialog.message')}
            </Text>
          </Flex>
        }
        confirmLabel={t('workspace.mail.deleteDialog.confirm')}
        confirmLoadingLabel={t('workspace.mail.deleteDialog.deleting')}
        confirmVariant="danger"
        isLoading={isMutating}
        onConfirm={() => void handleDelete()}
      />
    </Box>
  );
}
