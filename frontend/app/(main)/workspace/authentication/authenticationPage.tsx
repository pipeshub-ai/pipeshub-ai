'use client';

import { AuthenticationSkeleton } from '@/app/(main)/workspace/components/settings-skeletons';
import React, { useState, useEffect, useCallback } from 'react';
import { useRouter } from 'next/navigation';
import { useTranslation, Trans } from 'react-i18next';
import { Box, Flex, Text, Link as RadixLink } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { Notice } from '@/app/components/ui/notice';
import { EnterpriseFeatureNotice } from '@/config';
import { planOf } from '@/app/(main)/workspace/enterprise/enterprise-overview';
import { useLicenseNotice } from '@/app/components/license-notices/use-license-notice';
import { Link } from '@/lib/navigation';
import { SettingsSaveBar } from '../components/settings-save-bar';
import { ConfirmationDialog } from '../components/confirmation-dialog';
import { useUserStore, selectIsAdmin, selectIsProfileInitialized } from '@/lib/store/user-store';
import { AuthMethodRow } from './components/auth-method-row';
import { ConfigurePanel } from './components/configure-panel';
import { SignInRemovalNotice } from './components/sign-in-removal-notice';
import { useToastStore } from '@/lib/store/toast-store';
import { toastApiFailure } from '@/lib/api';
import {
  AuthMethodsApi,
  AuthConfigApi,
  SmtpApi,
} from './api';
import {
  AUTH_METHOD_META,
  ALL_AUTH_METHOD_TYPES,
  type AuthMethodState,
  type ConfigurableMethod,
  type ConfigStatus,
  type SignInRemovalStatus,
} from './types';
import { SettingsPageContainer } from '@/app/(main)/workspace/components/settings-page-container';
import { SettingsPageHeader } from '@/app/(main)/workspace/components/settings-page-header';
import { SettingsSection } from '@/app/(main)/workspace/components/settings-section';
import { WorkspaceDocsButton } from '@/app/(main)/workspace/components/workspace-docs-button';
import { LoadFailed } from '@/app/(main)/workspace/components/load-failed';

// ============================================================
// Page
// ============================================================

export default function AuthenticationPage() {
  const { t } = useTranslation();
  const router = useRouter();
  const addToast = useToastStore((s) => s.addToast);
  const isAdmin = useUserStore(selectIsAdmin);
  const isProfileInitialized = useUserStore(selectIsProfileInitialized);

  useEffect(() => {
    if (isProfileInitialized && isAdmin === false) {
      router.replace('/workspace/general');
    }
  }, [isProfileInitialized, isAdmin, router]);

  const overSeats = useLicenseNotice(isAdmin === true)?.seatLimit?.refusing === true;

  // ── State ─────────────────────────────────────────────────
  const [methods, setMethods] = useState<AuthMethodState[]>(
    ALL_AUTH_METHOD_TYPES.map((type) => ({ type, enabled: false })),
  );
  /** Snapshot used to revert on Discard */
  const [savedMethods, setSavedMethods] = useState<AuthMethodState[]>(
    ALL_AUTH_METHOD_TYPES.map((type) => ({ type, enabled: false })),
  );
  const [configStatus, setConfigStatus] = useState<ConfigStatus>({
    google: false,
    microsoft: false,
    samlSso: false,
  });
  /** Methods the server holds back now (SAML without a licence key that covers SSO): not shown. */
  const [unavailableMethods, setUnavailableMethods] = useState<string[]>([]);
  const [signInRemoval, setSignInRemoval] = useState<SignInRemovalStatus | null>(null);
  const [smtpConfigured, setSmtpConfigured] = useState(false);
  const [isEditing, setIsEditing] = useState(false);
  const [isSaving, setIsSaving] = useState(false);
  const [isLoading, setIsLoading] = useState(true);
  /** Without the stored policy every switch would show off, and a save would write that. */
  const [loadFailed, setLoadFailed] = useState(false);
  /** This page writes one step, so saving over a policy of several would drop the others. */
  const [hasMoreSteps, setHasMoreSteps] = useState(false);

  // Configure panel
  const [panelOpen, setPanelOpen] = useState(false);
  const [panelMethod, setPanelMethod] = useState<ConfigurableMethod | null>(null);

  // Risk acceptance dialog
  const [riskDialogOpen, setRiskDialogOpen] = useState(false);

  // ── Derived ───────────────────────────────────────────────
  const isDirty = isEditing && JSON.stringify(methods) !== JSON.stringify(savedMethods);

  // ── Data loading ──────────────────────────────────────────
  const loadData = useCallback(async () => {
    setIsLoading(true);
    try {
      const [authResp, smtpOk, googleCfg, microsoftCfg, removalResp] =
        await Promise.allSettled([
          AuthMethodsApi.getAuthMethods(),
          SmtpApi.checkSmtpConfigured(),
          AuthConfigApi.getGoogleConfig(),
          AuthConfigApi.getMicrosoftConfig(),
          AuthMethodsApi.getSignInRemovalStatus(),
        ]);

      setLoadFailed(authResp.status === 'rejected');

      // Parse enabled methods
      if (authResp.status === 'fulfilled') {
        setHasMoreSteps(authResp.value.authMethods.length > 1);
        const enabledTypes = new Set<string>();
        authResp.value.authMethods.forEach((step) =>
          step.allowedMethods.forEach((m) => enabledTypes.add(m.type)),
        );
        const loaded = ALL_AUTH_METHOD_TYPES.map((type) => ({
          type,
          enabled: enabledTypes.has(type),
        }));
        setMethods(loaded);
        setSavedMethods(loaded);
        setUnavailableMethods(authResp.value.unavailableMethods ?? []);
      }
      const samlOffered =
        authResp.status === 'fulfilled' &&
        !(authResp.value.unavailableMethods ?? []).includes('samlSso');
      const samlCfg = samlOffered ? await AuthConfigApi.getSamlConfig() : null;

      // SMTP
      if (smtpOk.status === 'fulfilled') {
        setSmtpConfigured(smtpOk.value);
      }

      // Config statuses
      const google =
        googleCfg.status === 'fulfilled' && !!(googleCfg.value?.clientId);
      const microsoft =
        microsoftCfg.status === 'fulfilled' &&
        !!(microsoftCfg.value?.clientId) &&
        !!(microsoftCfg.value?.tenantId);
      const samlSso =
        !!samlCfg?.entryPoint && !!samlCfg.certificate && !!samlCfg.emailKey;
      setConfigStatus({ google, microsoft, samlSso });

      // The notice is optional: without it the page still works.
      if (removalResp.status === 'fulfilled') {
        setSignInRemoval(removalResp.value);
      } else {
        console.warn('[authentication] could not load sign-in removal status:', removalResp.reason);
      }
    } finally {
      setIsLoading(false);
    }
  }, []);

  useEffect(() => {
    if (!isProfileInitialized || isAdmin === false) return;
    void loadData();
  }, [isProfileInitialized, isAdmin, loadData]);

  // ── Handlers ──────────────────────────────────────────────
  const handleToggle = useCallback((type: string) => {
    setMethods((prev) =>
      prev.map((m) => (m.type === type ? { ...m, enabled: !m.enabled } : m)),
    );
  }, []);

  const handleConfigure = useCallback((method: ConfigurableMethod) => {
    setPanelMethod(method);
    setPanelOpen(true);
  }, []);

  const handlePanelClose = useCallback(() => {
    setPanelOpen(false);
    setPanelMethod(null);
  }, []);

  const handleConfigureSaveSuccess = useCallback(
    (method: ConfigurableMethod) => {
      const methodMeta = AUTH_METHOD_META.find((m) => m.type === method);
      const label = methodMeta?.label ?? method;

      // Mark as configured in UI
      setConfigStatus((prev) => ({ ...prev, [method]: true }));

      addToast({
        variant: 'success',
        title: t('workspace.authentication.toasts.configureSuccess', { label }),
        description: t('workspace.authentication.toasts.configureSuccessDescription', { label }),
        duration: 5000,
      });
    },
    [addToast],
  );

  const doSave = useCallback(async () => {
    setIsSaving(true);
    try {
      const enabledMethods = methods.filter((m) => m.enabled);

      await AuthMethodsApi.updateAuthMethods({
        authMethod: [
          {
            order: 1,
            allowedMethods: enabledMethods.map(({ type }) => ({ type })),
          },
        ],
      });

      setSavedMethods(methods);
      setIsEditing(false);

      addToast({
        variant: 'success',
        title: t('workspace.authentication.toasts.saveSuccess'),
        description: t('workspace.authentication.toasts.saveSuccessDescription'),
        duration: 4000,
      });
    } catch (err: unknown) {
      toastApiFailure(err, t('workspace.authentication.toasts.saveError'));
    } finally {
      setIsSaving(false);
    }
  }, [methods, addToast]);

  const handleSave = useCallback(async () => {
    const hasPasswordOrOtp = methods.some(
      (m) => (m.type === 'password' || m.type === 'otp') && m.enabled,
    );
    const hasAnyAlternative = methods.some(
      (m) =>
        (m.type === 'google' || m.type === 'microsoft' || m.type === 'samlSso') &&
        m.enabled,
    );

    if (!hasPasswordOrOtp && hasAnyAlternative) {
      setRiskDialogOpen(true);
      return;
    }

    await doSave();
  }, [methods, doSave]);

  const handleRiskAccept = useCallback(async () => {
    setRiskDialogOpen(false);
    await doSave();
  }, [doSave]);

  const handleDiscard = useCallback(() => {
    setMethods(savedMethods);
    setIsEditing(false);
  }, [savedMethods]);

  // Prevent rendering while profile is unresolved or for non-admin users
  // (redirect for non-admins is handled in the effect above).
  if (!isProfileInitialized || isAdmin === false) {
    return null;
  }

  // ── Derived for risk dialog ────────────────────────────────
  const enabledAlternativeLabels = AUTH_METHOD_META
    .filter(
      (meta) =>
        (meta.type === 'google' || meta.type === 'microsoft' || meta.type === 'samlSso') &&
        methods.find((m) => m.type === meta.type)?.enabled,
    )
    .map((meta) => meta.label);

  // ── Loading state ─────────────────────────────────────────
  if (isLoading) {
    return (
      <AuthenticationSkeleton label={t('workspace.authentication.loading')} />
    );
  }

  if (loadFailed) {
    return (
      <Box style={{ height: '100%', overflowY: 'auto' }}>
        <SettingsPageContainer>
          <SettingsPageHeader
            title={t('workspace.authentication.title')}
            subtitle={t('workspace.authentication.subtitle')}
          />
          <LoadFailed title={t('workspace.authentication.loadError')} onRetry={() => void loadData()} />
        </SettingsPageContainer>
      </Box>
    );
  }

  // ── Render ────────────────────────────────────────────────
  return (
    <Box style={{ height: '100%', overflowY: 'auto', position: 'relative' }}>
      <SettingsPageContainer>
        <SettingsPageHeader
          title={t('workspace.authentication.title')}
          subtitle={t('workspace.authentication.subtitle')}
          actions={<WorkspaceDocsButton href="https://docs.pipeshub.com/auth" label={t('workspaceMenu.documentation')} />}
        />

        <Flex direction="column" gap="5">
          <SignInRemovalNotice
            status={signInRemoval}
            enabledMethods={savedMethods.filter((m) => m.enabled).map((m) => m.type)}
          />

          <SettingsSection
            title={t('workspace.authentication.methodsHeading')}
            description={t('workspace.authentication.methodsSubtitle')}
            gap="2"
            rightAction={
              !isEditing &&
              !hasMoreSteps && (
                <Button intent="secondary" icon="edit" onClick={() => setIsEditing(true)} disabled={isLoading}>
                  {t('workspace.aiModels.actionEdit')}
                </Button>
              )
            }
          >
            {hasMoreSteps && (
              <Notice tone="warning">
                {t('workspace.authentication.multiStepNotice')}
              </Notice>
            )}
            {AUTH_METHOD_META.filter((meta) => !unavailableMethods.includes(meta.type)).map((meta) => {
              const state = methods.find((m) => m.type === meta.type) ?? {
                type: meta.type,
                enabled: false,
              };

              return (
                <AuthMethodRow
                  key={meta.type}
                  meta={meta}
                  state={state}
                  isEditing={isEditing}
                  configStatus={configStatus}
                  smtpConfigured={smtpConfigured}
                  onToggle={handleToggle}
                  onConfigure={handleConfigure}
                />
              );
            })}
            {/* SAML only while this installation's key doesn't turn it on: once it does, its row is above. */}
            {unavailableMethods.includes('samlSso') && (
              <EnterpriseFeatureNotice
                // Over their seats, they have the plan already: say what turned it off, not which plan to buy.
                availableIn={overSeats ? null : planOf('samlSso')}
                title={t('workspace.authentication.lockedSaml.title')}
                description={t(overSeats ? 'licenseNotices.seatsRefusing' : 'workspace.authentication.lockedSaml.description')}
                action={
                  overSeats ? (
                    <RadixLink asChild size="1" weight="medium" style={{ alignSelf: 'flex-start' }}>
                      <Link href="/workspace/license/" className="touch-hit">{t('licenseNotices.openLicensePage')}</Link>
                    </RadixLink>
                  ) : undefined
                }
              />
            )}
            <EnterpriseFeatureNotice
              availableIn={planOf('oidc')}
              title={t('workspace.authentication.lockedOidc.title')}
              description={t('workspace.authentication.lockedOidc.description')}
            />
          </SettingsSection>

          <Notice title={t('workspace.authentication.policyHeading')}>
            {t('workspace.authentication.policyDescription')}
            {!smtpConfigured && (
              <Text as="div" size="2" mt="1" style={{ color: 'var(--amber-11)' }}>
                {t('workspace.authentication.smtpWarning')}
              </Text>
            )}
          </Notice>
        </Flex>
      </SettingsPageContainer>

      {/* ── Floating save bar ── */}
      <SettingsSaveBar
        visible={isDirty}
        isSaving={isSaving}
        onDiscard={handleDiscard}
        onSave={handleSave}
      />

      {/* ── Configure side panel ── */}
      <ConfigurePanel
        open={panelOpen}
        method={panelMethod}
        onClose={handlePanelClose}
        onSaveSuccess={handleConfigureSaveSuccess}
      />

      {/* ── Risk acceptance dialog ── */}
      <ConfirmationDialog
        open={riskDialogOpen}
        onOpenChange={setRiskDialogOpen}
        title={t('workspace.authentication.riskDialog.title')}
        confirmLabel={t('workspace.authentication.riskDialog.confirmLabel')}
        confirmLoadingLabel={t('workspace.authentication.riskDialog.confirmLoadingLabel')}
        confirmVariant="primary"
        isLoading={isSaving}
        onConfirm={handleRiskAccept}
        message={
          <Flex direction="column" gap="2">
            <Text size="2" style={{ color: 'var(--text-primary)' }}>
              <Trans
                i18nKey="workspace.authentication.riskDialog.body"
                components={{ bold: <strong /> }}
              />
            </Text>
            <Box asChild pl="5" m="0">
              <ul>
                {enabledAlternativeLabels.map((label) => (
                  <li key={label}>
                    <Text size="2">{label}</Text>
                  </li>
                ))}
              </ul>
            </Box>
            <Notice tone="warning">
              {enabledAlternativeLabels.length === 1
                ? t('workspace.authentication.riskDialog.warningSingle', { method: enabledAlternativeLabels[0] })
                : t('workspace.authentication.riskDialog.warningMultiple')}
            </Notice>
          </Flex>
        }
      />
    </Box>
  );
}
