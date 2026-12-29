'use client';

import { MailSkeleton } from '@/app/(main)/workspace/components/settings-skeletons';
import React, { useState, useEffect, useCallback, useRef } from 'react';
import { useSetupRequiredStore } from '@/lib/store/setup-required-store';
import { useTranslation } from 'react-i18next';
import { useRouter } from 'next/navigation';
import { Box, Flex, Text, Switch, Tooltip } from '@radix-ui/themes';
import { Badge } from '@/app/components/ui/badge';
import { IconButton } from '@/app/components/ui/icon-button';
import { IconTile } from '@/app/components/ui/icon-tile';
import { Notice } from '@/app/components/ui/notice';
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
import { SettingsPageHeader } from '@/app/(main)/workspace/components/settings-page-header';
import { SettingsItem, SettingsSection } from '@/app/(main)/workspace/components/settings-section';
import { WorkspaceDocsButton } from '@/app/(main)/workspace/components/workspace-docs-button';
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
          <SettingsPageHeader title={t('workspace.mail.title')} subtitle={t('workspace.mail.subtitle')} />
          <LoadFailed onRetry={() => void loadSmtpConfig()} />
        </SettingsPageContainer>
      </Box>
    );
  }

  // ── Render ────────────────────────────────────────────────
  return (
    <Box style={{ height: '100%', overflowY: 'auto' }}>
      <SettingsPageContainer>
        <SettingsPageHeader
          title={t('workspace.mail.title')}
          subtitle={t('workspace.mail.subtitle')}
          actions={<WorkspaceDocsButton href="https://docs.pipeshub.com/smtp" label={t('workspace.bots.documentation')} />}
        />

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

        <SettingsSection
          title={t('workspace.mail.serverConfig')}
          description={t('workspace.mail.serverConfigDescription')}
        >
          <SettingsItem
            icon={<IconTile icon="mail" />}
            title={t('workspace.mail.smtp')}
            description={t('workspace.mail.subtitle')}
          >
            {settingsError === 'unreadable' ? (
              <Badge tone="danger">{t('storedSettings.badge')}</Badge>
            ) : !isConfigured ? (
              <Badge tone="warning">{t('workspace.mail.notConfigured')}</Badge>
            ) : isEnabled ? (
              <Badge tone="success">{t('workspace.mail.configured')}</Badge>
            ) : (
              <Badge>{t('workspace.mail.turnedOff')}</Badge>
            )}

            {canManage && (
              <Tooltip content={t('workspace.mail.emailSending')}>
                <Switch
                  checked={isEnabled}
                  disabled={isMutating}
                  aria-label={t('workspace.mail.emailSending')}
                  onCheckedChange={(checked) => {
                    if (checked) void handleSetEnabled(true);
                    else setTurnOffOpen(true);
                  }}
                />
              </Tooltip>
            )}

            <IconButton
              icon="settings"
              size="md"
              tooltip
              aria-label={t('workspace.mail.serverConfig')}
              onClick={() => setPanelOpen(true)}
              disabled={settingsError === 'unreadable'}
            />

            {canManage && (
              <IconButton
                intent="dangerGhost"
                icon="delete"
                size="md"
                tooltip
                aria-label={t('workspace.mail.deleteSmtp')}
                disabled={isMutating}
                onClick={() => setDeleteOpen(true)}
              />
            )}
          </SettingsItem>
        </SettingsSection>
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
            <Notice tone="danger" icon="warning">
              {t('workspace.mail.deleteDialog.warning')}
            </Notice>
            <Text size="2" style={{ color: 'var(--text-secondary)' }}>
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
