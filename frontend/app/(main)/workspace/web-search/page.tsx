'use client';

import { WebSearchSkeleton } from '@/app/(main)/workspace/components/settings-skeletons';
import { useTranslation } from 'react-i18next';
import React, { useState, useEffect, useCallback, useMemo, useRef } from 'react';
import { useRouter } from 'next/navigation';
import { Box, Callout, Flex, Text, Heading, Button, IconButton, Switch } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { SettingsSaveBar } from '../components/settings-save-bar';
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
      // The server makes the first search provider the default; later ones can also serve fallback searches.
      const becomesDefault = !!meta?.searches && !configuredProviders.some((p) => p.isDefault);
      addToast({
        variant: 'success',
        title: isEdit ? `${label} updated` : `${label} added`,
        description: isEdit
          ? 'Configuration saved successfully.'
          : becomesDefault
            ? `${label} is now the default web search provider. Web search is on for everyone.`
            : meta?.searches
              ? provider === 'context'
                ? t('workspace.webSearch.context.configuredFallback')
                : `${label} is now configured. Click "Set as default" to start using it.`
              : `${label} is now configured. It reads pages for web search${
                  configuredProviders.some((p) => p.isDefault) ? '.' : '; add a search provider to turn web search on.'
                }`,
        duration: 5000,
      });
      loadData(false);
    },
    [addToast, loadData, configuredProviders, t],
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
        {/* ── Page header ── */}
        <Flex align="start" justify="between" wrap="wrap" gap="3" style={{ marginBottom: 'var(--space-6)' }}>
          <Box style={{ flex: '1 1 240px', minWidth: 0 }}>
            <Heading size="5" weight="medium" style={{ color: 'var(--slate-12)' }}>
              {t('workspace.webSearch.heading')}
            </Heading>
            <Text size="2" style={{ color: 'var(--slate-11)', marginTop: 'var(--space-1)', display: 'block' }}>
             {t('workspace.webSearch.subtitle')}
            </Text>
          </Box>

          <Button
            variant="outline"
            color="gray"
            size="2"
            onClick={() =>
              window.open('https://docs.pipeshub.com/workspace/web-search', '_blank')
            }
            style={{ cursor: 'pointer', flexShrink: 0, gap: 6 }}
          >
            <span className="material-icons-outlined" style={{ fontSize: 15 }}>
              open_in_new
            </span>
            {t('workspace.bots.documentation')}
          </Button>
        </Flex>

        {/* ── Enable toggle: off keeps every configured provider ── */}
        <Flex
          align="center"
          gap="3"
          style={{
            border: '1px solid var(--olive-3)',
            borderRadius: 'var(--radius-1)',
            background: 'var(--olive-2)',
            padding: '14px 16px',
            marginBottom: 'var(--space-4)',
          }}
        >
          <Box style={{ flex: 1, minWidth: 0 }}>
            <Text as="label" htmlFor="web-search-enabled" size="3" weight="medium" style={{ color: 'var(--slate-12)', display: 'block' }}>
              {t('workspace.webSearch.enabledTitle')}
            </Text>
            <Text size="1" style={{ color: 'var(--slate-11)', display: 'block', marginTop: 2, fontWeight: 300 }}>
              {t('workspace.webSearch.enabledDescription')}
            </Text>
          </Box>
          <Flex align="center" style={{ flexShrink: 0, minHeight: 44 }}>
            <Switch
              id="web-search-enabled"
              color="jade"
              size="2"
              checked={enabled}
              disabled={isTogglingEnabled || inherited || !imageSettings.hasLoaded}
              onCheckedChange={handleEnabledToggle}
            />
          </Flex>
        </Flex>

        {!enabled && (
          <Callout.Root color="amber" size="1" role="status" style={{ marginBottom: 'var(--space-4)' }}>
            <Callout.Icon>
              <MaterialIcon name="info" size={16} color="var(--amber-11)" />
            </Callout.Icon>
            <Callout.Text>
              <Text weight="medium">{t('workspace.webSearch.disabledNotice.title')}</Text>{' '}
              {t('workspace.webSearch.disabledNotice.description')}
            </Callout.Text>
          </Callout.Root>
        )}

        {enabled && isSetUp === false && (
          <Callout.Root color="amber" size="1" role="status" style={{ marginBottom: 'var(--space-4)' }}>
            <Callout.Icon>
              <MaterialIcon name="info" size={16} color="var(--amber-11)" />
            </Callout.Icon>
            <Callout.Text>
              <Text weight="medium">{t('workspace.webSearch.notSetUp.title')}</Text>{' '}
              {t('workspace.webSearch.notSetUp.description')}
            </Callout.Text>
          </Callout.Root>
        )}

        {/* ── Providers section ── */}
        <Flex
          direction="column"
          style={{
            border: '1px solid var(--olive-3)',
            borderRadius: 'var(--radius-1)',
            background: 'var(--olive-2)',
            marginBottom: 'var(--space-5)',
            // Off keeps the providers but they are not used: show them as inactive.
            opacity: enabled ? 1 : 0.55,
          }}
        >
          <Flex
            align="center"
            justify="between"
            style={{ padding: '14px 16px' }}
          >
            <Box>
              <Text size="3" weight="medium" style={{ color: 'var(--slate-12)', display: 'block' }}>
                {t('workspace.webSearch.providersHeading')}
              </Text>
              <Text
                size="1"
                style={{ color: 'var(--slate-11)', display: 'block', marginTop: 2, fontWeight: 300 }}
              >
                {t('workspace.webSearch.providersSubtitle')}
              </Text>
            </Box>
          </Flex>
           <Box px="4">
                      <Box style={{ height: 1, background: 'var(--olive-3)' }} />
                    </Box>

          {isLoading ? (
            <Flex align="center" justify="center" style={{ padding: '40px 0' }}>
              <Text size="2" style={{ color: 'var(--slate-11)' }}>
                {t('workspace.webSearch.loading')}
              </Text>
            </Flex>
          ) : loadFailed ? (
            <Box style={{ padding: '12px 14px' }}>
              <Callout.Root color="red" size="1" role="alert">
                <Callout.Icon>
                  <MaterialIcon name="error_outline" size={16} color="var(--red-11)" />
                </Callout.Icon>
                <Callout.Text>
                  {t('workspace.webSearch.loadError')}{' '}
                  <Button variant="ghost" size="1" onClick={() => loadData()} style={{ cursor: 'pointer' }}>
                    {t('action.tryAgain')}
                  </Button>
                </Callout.Text>
              </Callout.Root>
            </Box>
          ) : (
            <Flex direction="column" gap="2" style={{ padding: '12px 14px' }}>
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
        </Flex>

        {/* ── Images section ── */}
        <Flex
          direction="column"
          style={{
            border: '1px solid var(--olive-3)',
            borderRadius: 'var(--radius-1)',
            background: 'var(--olive-2)',
            marginBottom: 'var(--space-5)',
          }}
        >
          <Box style={{ padding: '14px 16px' }}>
            <Text size="3" weight="medium" style={{ color: 'var(--slate-12)', display: 'block' }}>
              {t('workspace.webSearch.imageSettingsTitle')}
            </Text>
            <Text size="1" style={{ color: 'var(--slate-11)', display: 'block', marginTop: 2, fontWeight: 300 }}>
              {t('workspace.webSearch.imageSettingsDescription')}
            </Text>
          </Box>
          <Box px="4">
            <Box style={{ height: 1, background: 'var(--olive-3)' }} />
          </Box>
          <Box style={{ padding: '12px 14px' }}>
            {!isLoading && !imageSettings.hasLoaded && (
              <Callout.Root color="amber" size="1" role="status" style={{ marginBottom: 'var(--space-3)' }}>
                <Callout.Icon>
                  <MaterialIcon name="info" size={16} color="var(--amber-11)" />
                </Callout.Icon>
                <Callout.Text>
                  {t('workspace.webSearch.imageSettingsUnavailable')}{' '}
                  <Button variant="ghost" size="1" onClick={() => loadData(false)} style={{ cursor: 'pointer' }}>
                    {t('action.tryAgain')}
                  </Button>
                </Callout.Text>
              </Callout.Root>
            )}
            <SendImagesRow
              enabled={settings.includeImages}
              maxImages={settings.maxImages}
              onToggle={handleSendImagesToggle}
              onMaxImagesCommit={handleMaxImagesCommit}
              disabled={isLoading || imageSettings.isSaving || inherited || !imageSettings.hasLoaded}
            />
          </Box>
        </Flex>

      </SettingsPageContainer>

      {/* ── Configure side panel ── */}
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

      {/* ── Row-level delete confirmation ── */}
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
              <Text size="2" style={{ color: 'var(--slate-11)', fontStyle: 'italic' }}>
                Checking agent usage…
              </Text>
            )}
            {!isCheckingUsage && deleteUsageAgents.length > 0 && (
              <Flex
                direction="column"
                gap="1"
                style={{
                  padding: '10px 12px',
                  borderRadius: 'var(--radius-2)',
                  border: '1px solid var(--red-5)',
                  backgroundColor: 'var(--red-2)',
                }}
              >
                <Text size="1" weight="medium" style={{ color: 'var(--red-11)' }}>
                  This provider is currently used by {deleteUsageAgents.length}{' '}
                  {deleteUsageAgents.length === 1 ? 'agent' : 'agents'}:
                </Text>
                <Flex direction="column" gap="1" style={{ paddingLeft: 4 }}>
                  {deleteUsageAgents.map((agent) => (
                    <Text key={agent._key} size="1" style={{ color: 'var(--slate-12)' }}>
                      • <Text weight="medium" size="1">{agent.name}</Text>
                      {agent.creatorName && (
                        <Text size="1" style={{ color: 'var(--slate-11)' }}>
                          {' '}(created by {agent.creatorName})
                        </Text>
                      )}
                    </Text>
                  ))}
                </Flex>
                <Text size="1" style={{ color: 'var(--red-11)', marginTop: 2 }}>
                  Please remove the web search configuration from these agents before deleting this provider.
                </Text>
              </Flex>
            )}
            {!isCheckingUsage && deleteUsageAgents.length === 0 && (
              <Text size="2" style={{ color: 'var(--slate-12)', lineHeight: '20px' }}>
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
