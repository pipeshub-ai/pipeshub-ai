'use client';

import { WebSearchSkeleton } from '@/app/(main)/workspace/components/settings-skeletons';
import { useTranslation } from 'react-i18next';
import React, { useState, useEffect, useCallback, useMemo, useRef } from 'react';
import { useRouter } from 'next/navigation';
import { Box, Flex, Text } from '@radix-ui/themes';
import { Notice } from '@/app/components/ui/notice';
import { ProviderInUse } from './components/provider-in-use';
import { SwitchRow } from '@/app/(main)/workspace/components/settings-row';
import { SettingsPageHeader } from '@/app/(main)/workspace/components/settings-page-header';
import { SettingsSection } from '@/app/(main)/workspace/components/settings-section';
import { Button } from '@/app/components/ui/button';
import { ConfirmationDialog } from '../components/confirmation-dialog';
import { useUserStore, selectIsAdmin, selectIsProfileInitialized } from '@/lib/store/user-store';
import { ServiceGate } from '@/app/components/ui/service-gate';
import { useToastStore } from '@/lib/store/toast-store';
import { toastApiFailure } from '@/lib/api/error-toast';
import { WebSearchApi } from './api';
import { WebSearchProviderRow, ConfigurePanel, SendImagesRow } from './components';
import {
  DUCKDUCKGO_PROVIDER_ID,
  WEB_SEARCH_PROVIDER_META,
  defaultProviderLabel,
  type ConfigurableProvider,
  type ConfiguredWebSearchProvider,
  type WebSearchProviderAgentUsage,
  type WebSearchProviderType,
} from './types';
import { useImageSettings } from './use-image-settings';
import { SettingsPageContainer } from '@/app/(main)/workspace/components/settings-page-container';
import { SWR_NS, revalidateSwrNamespace } from '@/lib/api/swr-cache';

/** After the default is deleted the server promotes the next search provider; name whichever it chose. */
async function newDefaultNotice(): Promise<string> {
  try {
    const label = defaultProviderLabel(await WebSearchApi.getProviders());
    return label
      ? `${label} is now the default web search provider.`
      : 'No search provider is left, so web search is off until you choose one.';
  } catch {
    // Unknown is better than wrong: an unread setting must not be reported as a provider.
    return 'The next search provider you added is now the default. With none left, web search is off.';
  }
}

// ============================================================
// Page
// ============================================================

export default function WebSearchPage() {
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

  // ── State ─────────────────────────────────────────────────
  const [configuredProviders, setConfiguredProviders] = useState<ConfiguredWebSearchProvider[]>([]);
  const [inherited, setInherited] = useState(false);
  const [isSetUp, setIsSetUp] = useState<boolean | undefined>(undefined);
  const [enabled, setEnabled] = useState(true);
  const [isTogglingEnabled, setIsTogglingEnabled] = useState(false);
  // Moves when the switch is changed and again when that settles: a read begun before it holds the old value.
  const enabledRevision = useRef(0);

  const [isLoading, setIsLoading] = useState(true);
  // Only a failed first read (or retry): a failed background reload keeps the rows already shown.
  const [loadFailed, setLoadFailed] = useState(false);
  const [settingDefaultType, setSettingDefaultType] = useState<WebSearchProviderType | null>(null);

  // Configure panel
  const [panelOpen, setPanelOpen] = useState(false);
  const [panelProvider, setPanelProvider] = useState<ConfigurableProvider | null>(null);

  // Delete (from row) dialog
  const [deleteTarget, setDeleteTarget] = useState<ConfiguredWebSearchProvider | null>(null);
  const [isDeleting, setIsDeleting] = useState(false);
  const [deleteUsageAgents, setDeleteUsageAgents] = useState<WebSearchProviderAgentUsage[]>([]);
  const [isCheckingUsage, setIsCheckingUsage] = useState(false);

  // Images on fetched pages ("Send images to LLM"); off until an admin turns them on.
  const onImageSettingsSaved = useCallback(
    (title: string) => addToast({ variant: 'success', title, duration: 3000 }),
    [addToast],
  );
  const onImageSettingsFailed = useCallback(
    (error: unknown) => {
      toastApiFailure(error, t('workspace.webSearch.toasts.updateError'));
    },
    [t],
  );
  const imageSettings = useImageSettings({
    save: WebSearchApi.updateSettings,
    onSaved: onImageSettingsSaved,
    onFailed: onImageSettingsFailed,
  });
  const { settings, beginLoad, applyLoaded, update: updateImageSettings } = imageSettings;

  const anyActionInProgress = isLoading || settingDefaultType !== null || isDeleting;

  // ── Derived ───────────────────────────────────────────────
  const providerMap = useMemo(() => {
    const map = new Map<string, ConfiguredWebSearchProvider>();
    for (const p of configuredProviders) map.set(p.provider, p);
    return map;
  }, [configuredProviders]);

  const defaultProviderType = useMemo(
    () => (configuredProviders.find((p) => p.isDefault)?.provider ?? null) as WebSearchProviderType | null,
    [configuredProviders],
  );

  // ── Data loading ──────────────────────────────────────────
  const loadData = useCallback(
    async (showLoading = true) => {
      if (showLoading) setIsLoading(true);
      const loadStartedAt = beginLoad();
      const enabledAt = enabledRevision.current;
      try {
        const config = await WebSearchApi.getConfig();
        setLoadFailed(false);
        setConfiguredProviders(config.providers);
        setInherited(config?.inherited ?? false);
        if (enabledRevision.current === enabledAt) {
          setIsSetUp(config.configured);
          setEnabled(config.enabled !== false);
        }
        applyLoaded(config.settings, loadStartedAt);
        // Chat reads the same setting to decide whether its web search switch can be turned on.
        revalidateSwrNamespace(SWR_NS.webSearchConfig);

      } catch {
        // The API client's toast already gives the reason.
        if (showLoading) setLoadFailed(true);
        // Whether it is set up is unknown now: do not keep the answer read while web search was off.
        setIsSetUp(undefined);
      } finally {
        if (showLoading) setIsLoading(false);
      }
    },
    [beginLoad, applyLoaded],
  );

  const handleEnabledToggle = useCallback(
    async (next: boolean) => {
      setIsTogglingEnabled(true);
      enabledRevision.current += 1;
      try {
        await WebSearchApi.setEnabled(next);
        setEnabled(next);
        // `configured` (chat's switch, the "not set up" notice) depends on the flag, so read it again.
        await loadData(false);
        addToast({
          variant: 'success',
          title: t(next ? 'workspace.webSearch.toasts.enabled' : 'workspace.webSearch.toasts.disabled'),
          duration: 3000,
        });
      } catch (error) {
        onImageSettingsFailed(error);
      } finally {
        enabledRevision.current += 1;
        setIsTogglingEnabled(false);
      }
    },
    [loadData, addToast, t, onImageSettingsFailed],
  );

  // ── Handlers: images on fetched pages ─────────────────────
  const handleSendImagesToggle = useCallback(
    (includeImages: boolean) =>
      updateImageSettings(
        { ...settings, includeImages },
        t(includeImages ? 'workspace.webSearch.toasts.imagesEnabled' : 'workspace.webSearch.toasts.imagesDisabled'),
      ),
    [settings, updateImageSettings, t],
  );

  const handleMaxImagesCommit = useCallback(
    (maxImages: number) =>
      updateImageSettings({ ...settings, maxImages }, t('workspace.webSearch.toasts.maxImagesUpdated', { count: maxImages })),
    [settings, updateImageSettings, t],
  );

  useEffect(() => {
    loadData();
  }, [loadData]);

  // ── Handlers: provider actions ────────────────────────────
  const handleConfigure = useCallback((provider: ConfigurableProvider) => {
    setPanelProvider(provider);
    setPanelOpen(true);
  }, []);

  const handlePanelClose = useCallback(() => {
    setPanelOpen(false);
    setPanelProvider(null);
  }, []);

  const handleConfigureSaveSuccess = useCallback(
    ({ provider, isEdit }: { provider: ConfigurableProvider; isEdit: boolean }) => {
      const meta = WEB_SEARCH_PROVIDER_META.find((m) => m.type === provider);
      const label = meta?.label ?? provider;
      // The server makes the first search provider the default; a later one waits for "Set as default".
      const becomesDefault = !!meta?.searches && !configuredProviders.some((p) => p.isDefault);
      addToast({
        variant: 'success',
        title: isEdit ? `${label} updated` : `${label} added`,
        description: isEdit
          ? 'Configuration saved successfully.'
          : becomesDefault
            ? `${label} is now the default web search provider. Web search is on for everyone.`
            : meta?.searches
              ? `${label} is now configured. Click "Set as default" to start using it.`
              : `${label} is now configured. It reads pages for web search${
                  configuredProviders.some((p) => p.isDefault) ? '.' : '; add a search provider to turn web search on.'
                }`,
        duration: 5000,
      });
      loadData(false);
    },
    [addToast, loadData, configuredProviders],
  );

  const handleConfigureDeleteSuccess = useCallback(
    async ({ provider, wasDefault }: { provider: ConfigurableProvider; wasDefault: boolean }) => {
      const meta = WEB_SEARCH_PROVIDER_META.find((m) => m.type === provider);
      const label = meta?.label ?? provider;
      addToast({
        variant: 'success',
        title: `${label} removed`,
        description: wasDefault ? await newDefaultNotice() : 'Configuration deleted successfully.',
        duration: 4000,
      });
      loadData(false);
    },
    [addToast, loadData],
  );

  const handleSetDefault = useCallback(
    async (type: WebSearchProviderType) => {
      setSettingDefaultType(type);
      try {
        const meta = WEB_SEARCH_PROVIDER_META.find((m) => m.type === type);
        const label = meta?.label ?? type;

        const configured = providerMap.get(type);
        let warning: string | undefined;
        if (configured) {
          ({ warning } = await WebSearchApi.setDefaultProvider(configured.providerKey));
        } else if (type === DUCKDUCKGO_PROVIDER_ID) {
          ({ warning } = await WebSearchApi.setDefaultProvider(DUCKDUCKGO_PROVIDER_ID));
        } else {
          addToast({
            variant: 'error',
            title: t('workspace.webSearch.toasts.configureFirst', { provider: label }),
            duration: 4000,
          });
          return;
        }

        addToast(
          warning
            ? {
                variant: 'warning',
                title: `${label} is now the default, but it may not work`,
                description: warning,
                duration: 10000,
              }
            : { variant: 'success', title: `${label} is now the default`, duration: 3000 },
        );
        await loadData(false);
      } catch (err: unknown) {
        toastApiFailure(err, t('workspace.webSearch.toasts.setDefaultError'));
      } finally {
        setSettingDefaultType(null);
      }
    },
    [providerMap, addToast, loadData, t],
  );

  const handleRowDelete = useCallback(async (configured: ConfiguredWebSearchProvider) => {
    setDeleteTarget(configured);
    setDeleteUsageAgents([]);
    setIsCheckingUsage(true);
    try {
      const agents = await WebSearchApi.getProviderUsage(configured.provider);
      setDeleteUsageAgents(agents);
    } finally {
      setIsCheckingUsage(false);
    }
  }, []);

  const handleDeleteConfirm = useCallback(async () => {
    if (!deleteTarget) return;
    const type = deleteTarget.provider as WebSearchProviderType;
    const meta = WEB_SEARCH_PROVIDER_META.find((m) => m.type === type);
    const label = meta?.label ?? type;
    const wasDefault = deleteTarget.isDefault;

    setIsDeleting(true);
    try {
      await WebSearchApi.deleteProvider(deleteTarget.providerKey);
      addToast({
        variant: 'success',
        title: `${label} removed`,
        description: wasDefault ? await newDefaultNotice() : 'Configuration deleted successfully.',
        duration: 4000,
      });
      setDeleteTarget(null);
      setDeleteUsageAgents([]);
      await loadData(false);
    } catch (err: unknown) {
      toastApiFailure(err, t('workspace.webSearch.toasts.deleteError'));
    } finally {
      setIsDeleting(false);
    }
  }, [deleteTarget, addToast, loadData, t]);

  // ── Panel data ────────────────────────────────────────────
  const panelMeta = panelProvider
    ? WEB_SEARCH_PROVIDER_META.find((m) => m.type === panelProvider) ?? null
    : null;
  const existingPanelProvider = panelProvider ? providerMap.get(panelProvider) ?? null : null;

  // ── Guard ─────────────────────────────────────────────────
  if (!isProfileInitialized || isAdmin === false) {
    return null;
  }

  // ── Loading state ─────────────────────────────────────────
  if (isLoading) {
    return (
      <WebSearchSkeleton label={t('workspace.webSearch.loading')} />
    );
  }

  // ── Render ────────────────────────────────────────────────
  return (
    <ServiceGate services={['query']}>
    <Box style={{ height: '100%', overflowY: 'auto', position: 'relative' }}>
      <SettingsPageContainer>
        <SettingsPageHeader
          title={t('workspace.webSearch.heading')}
          subtitle={t('workspace.webSearch.subtitle')}
          actions={
            <Button
              intent="secondary"
              icon="open_in_new"
              onClick={() => window.open('https://docs.pipeshub.com/workspace/web-search', '_blank')}
            >
              {t('workspace.bots.documentation')}
            </Button>
          }
        />

        <Flex direction="column" gap="5">
          <SettingsSection>
            <SwitchRow
              label={t('workspace.webSearch.enabledTitle')}
              description={t('workspace.webSearch.enabledDescription')}
              checked={enabled}
              disabled={isTogglingEnabled || inherited || !imageSettings.hasLoaded}
              onChange={handleEnabledToggle}
            />
          </SettingsSection>

          {!enabled && (
            <Notice tone="warning" icon="info" role="status" title={t('workspace.webSearch.disabledNotice.title')}>
              {t('workspace.webSearch.disabledNotice.description')}
            </Notice>
          )}

          {enabled && isSetUp === false && (
            <Notice tone="warning" icon="info" role="status" title={t('workspace.webSearch.notSetUp.title')}>
              {t('workspace.webSearch.notSetUp.description')}
            </Notice>
          )}

          <SettingsSection
            title={t('workspace.webSearch.providersHeading')}
            description={t('workspace.webSearch.providersSubtitle')}
          >
            {loadFailed ? (
              <Notice
                tone="danger"
                role="alert"
                action={
                  <Button intent="secondary" size="sm" onClick={() => loadData()}>
                    {t('action.tryAgain')}
                  </Button>
                }
              >
                {t('workspace.webSearch.loadError')}
              </Notice>
            ) : (
              // Off keeps the providers but they are not used: show them as inactive.
              <Flex className="enter-fade" direction="column" gap="2" style={{ opacity: enabled ? 1 : 0.55 }}>
                {WEB_SEARCH_PROVIDER_META.map((meta) => {
                  const configured = providerMap.get(meta.type) ?? null;
                  const isDefault = defaultProviderType === meta.type;
                  return (
                    <WebSearchProviderRow
                      key={meta.type}
                      meta={meta}
                      configured={configured}
                      isDefault={isDefault}
                      isSettingDefault={settingDefaultType === meta.type}
                      anyActionInProgress={anyActionInProgress}
                      inherited={inherited ?? false}
                      onSetDefault={() => handleSetDefault(meta.type)}
                      onConfigure={handleConfigure}
                      onDelete={() => configured && handleRowDelete(configured)}
                    />
                  );
                })}
              </Flex>
            )}
          </SettingsSection>

          <SettingsSection
            title={t('workspace.webSearch.imageSettingsTitle')}
            description={t('workspace.webSearch.imageSettingsDescription')}
            gap="4"
          >
            {!imageSettings.hasLoaded && (
              <Notice
                tone="warning"
                icon="info"
                role="status"
                action={
                  <Button intent="secondary" size="sm" onClick={() => loadData(false)}>
                    {t('action.tryAgain')}
                  </Button>
                }
              >
                {t('workspace.webSearch.imageSettingsUnavailable')}
              </Notice>
            )}
            <SendImagesRow
              enabled={settings.includeImages}
              maxImages={settings.maxImages}
              onToggle={handleSendImagesToggle}
              onMaxImagesCommit={handleMaxImagesCommit}
              disabled={imageSettings.isSaving || inherited || !imageSettings.hasLoaded}
            />
          </SettingsSection>

        </Flex>
      </SettingsPageContainer>

      <ConfigurePanel
        open={panelOpen}
        provider={panelProvider}
        providerMeta={panelMeta}
        existingProvider={existingPanelProvider}
        inherited={inherited}
        onClose={handlePanelClose}
        onSaveSuccess={handleConfigureSaveSuccess}
        onDeleteSuccess={handleConfigureDeleteSuccess}
      />

      <ConfirmationDialog
        open={!!deleteTarget}
        onOpenChange={(open) => {
          if (!open) {
            setDeleteTarget(null);
            setDeleteUsageAgents([]);
          }
        }}
        title={
          deleteTarget
            ? !isCheckingUsage && deleteUsageAgents.length > 0
              ? `Cannot delete ${
                  WEB_SEARCH_PROVIDER_META.find((m) => m.type === deleteTarget.provider)?.label ??
                  deleteTarget.provider
                }`
              : `Delete ${
                  WEB_SEARCH_PROVIDER_META.find((m) => m.type === deleteTarget.provider)?.label ??
                  deleteTarget.provider
                } configuration?`
            : 'Delete provider?'
        }
        message={
          <Flex direction="column" gap="2">
            {isCheckingUsage && (
              <Text size="2" style={{ color: 'var(--text-secondary)' }}>
                Checking agent usage…
              </Text>
            )}
            {!isCheckingUsage && deleteUsageAgents.length > 0 && <ProviderInUse agents={deleteUsageAgents} />}
            {!isCheckingUsage && deleteUsageAgents.length === 0 && (
              <Text size="2" style={{ color: 'var(--text-primary)' }}>
                {deleteTarget?.isDefault
                  ? 'This provider is currently the default. Deleting it makes the next search provider you added the default. With none left, web search is turned off for everyone.'
                  : 'This will permanently remove the provider configuration. You can reconfigure it later.'}
              </Text>
            )}
          </Flex>
        }
        hideConfirm={isCheckingUsage || deleteUsageAgents.length > 0}
        confirmLabel="Delete"
        confirmLoadingLabel="Deleting..."
        confirmVariant="danger"
        isLoading={isDeleting}
        onConfirm={handleDeleteConfirm}
      />
    </Box>
    </ServiceGate>
  );
}
