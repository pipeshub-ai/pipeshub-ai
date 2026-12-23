'use client';

import React, { useCallback, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Flex, IconButton, Text, Tooltip } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import {
  ThemeableAssetIcon,
  themeableAssetIconPresets,
} from '@/app/components/ui/themeable-asset-icon';
import { useUserStore, selectIsAdmin } from '@/lib/store/user-store';
import { ConfigurePanel } from '../../../workspace/web-search/components';
import {
  WEB_SEARCH_PROVIDER_META,
  type ConfigurableProvider,
  type ConfiguredWebSearchProvider,
  type WebSearchProviderMeta,
} from '../../../workspace/web-search/types';
import { SidebarCategoryRow } from './sidebar-category-row';
import { PALETTE_ROW_DISABLED_OPACITY, TapAddButton, usePaletteTapAdd } from './sidebar-draggable-row';
import type { UseWebSearchConfigResult } from '../hooks/use-web-search-config';
import type { AgentWebSearchAttachment } from '../types';
import { filterPaletteGroup } from '../sidebar-utils';
import { useSearchAwareExpanded } from '../sidebar-expand-utils';

export interface AgentBuilderWebSearchSectionProps {
  attached: AgentWebSearchAttachment | null;
  onNotify: (message: string) => void;
  structureLocked?: boolean;
  /** Palette search query: matches the group label and provider names/descriptions. */
  search?: string;
  /** Web search config, loaded once by the sidebar so its match check sees the same providers. */
  config: UseWebSearchConfigResult;
}

/**
 * Providers an agent can attach that this user may see: searching providers only (Crawl4AI just
 * reads pages), and for non-admins only those an admin has already set up (DuckDuckGo too).
 */
export function visibleWebSearchProviders(
  isAdmin: boolean,
  configuredProviders: ConfiguredWebSearchProvider[],
): WebSearchProviderMeta[] {
  const searchers = WEB_SEARCH_PROVIDER_META.filter((meta) => meta.searches);
  if (isAdmin) return searchers;
  const configured = new Set(configuredProviders.map((p) => p.provider));
  return searchers.filter((meta) => configured.has(meta.type));
}

function buildWebSearchDragData(
  meta: WebSearchProviderMeta,
  configured: ConfiguredWebSearchProvider | null,
): Record<string, string> {
  return {
    'application/reactflow': 'web-search',
    provider: meta.type,
    providerKey: configured?.providerKey ?? '',
    providerLabel: meta.label,
    iconPath: meta.icon,
  };
}

export function AgentBuilderWebSearchSection({
  attached,
  onNotify,
  structureLocked = false,
  search = '',
  config,
}: AgentBuilderWebSearchSectionProps) {
  const { t } = useTranslation();
  const { isOpen, toggle } = useSearchAwareExpanded(search.trim() !== '');
  const expanded = isOpen('web-search', false);
  const [configurePanel, setConfigurePanel] = useState<{
    provider: ConfigurableProvider;
    meta: WebSearchProviderMeta;
  } | null>(null);

  const isAdmin = useUserStore(selectIsAdmin);
  const { configuredProviders, loading, error, reload } = config;

  const providerMap = useMemo(() => {
    const map = new Map<string, ConfiguredWebSearchProvider>();
    for (const p of configuredProviders) map.set(p.provider, p);
    return map;
  }, [configuredProviders]);

  const visibleProviders = useMemo(
    () => visibleWebSearchProviders(Boolean(isAdmin), configuredProviders),
    [isAdmin, configuredProviders]
  );

  const groupLabel = t('agentBuilder.webSearch');
  const shownProviders = filterPaletteGroup(search, [groupLabel], visibleProviders, (meta) => [
    meta.label,
    t(meta.descriptionKey),
  ]);

  const handleToggle = useCallback(() => toggle('web-search', false), [toggle]);

  const handleConfigureClick = useCallback(
    (meta: WebSearchProviderMeta) => {
      if (!meta.configurable) return;
      if (structureLocked) {
        onNotify(t('agentBuilder.webSearchLocked'));
        return;
      }
      setConfigurePanel({
        provider: meta.type as ConfigurableProvider,
        meta,
      });
    },
    [onNotify, structureLocked, t],
  );

  const handlePanelClose = useCallback(() => {
    setConfigurePanel(null);
  }, []);

  const handlePanelSaveSuccess = useCallback(async () => {
    setConfigurePanel(null);
    await reload();
  }, [reload]);

  const handlePanelDeleteSuccess = useCallback(async () => {
    setConfigurePanel(null);
    await reload();
  }, [reload]);

  const existingConfigureProvider = configurePanel
    ? (providerMap.get(configurePanel.provider) ?? null)
    : null;

  const parentStatus = attached ? ('authenticated' as const) : undefined;

  return (
    <>
      {shownProviders === null ? null : (
      <SidebarCategoryRow
        groupLabel={groupLabel}
        groupMaterialIcon="public"
        groupMaterialIconColor="var(--blue-11)"
        itemCount={shownProviders.length}
        isExpanded={expanded}
        onToggle={handleToggle}
        toolsetStatus={parentStatus}
      >
        {loading || shownProviders.length === 0 ? (
          // A member sees only providers an admin has set up: say why the list is empty.
          <Text
            as="p"
            size="1"
            style={{
              color: 'var(--slate-11)',
              padding: '4px 8px',
            }}
          >
            {loading
              ? t('agentBuilder.webSearchLoading')
              : error
                ? t('agentBuilder.webSearchLoadFailed')
                : t('agentBuilder.webSearchNotSetUp')}
          </Text>
        ) : (
          shownProviders.map((meta) => {
            const configured = providerMap.get(meta.type) ?? null;
            const isAttached = attached?.provider === meta.type;
            const isConfigured = !meta.configurable || Boolean(configured);
            const dragBlocked =
              structureLocked || !isConfigured || Boolean(attached);

            return (
              <ProviderRow
                key={meta.type}
                meta={meta}
                configured={configured}
                isConfigured={isConfigured}
                isAttached={isAttached}
                dragBlocked={dragBlocked}
                structureLocked={structureLocked}
                anotherAttached={Boolean(attached) && !isAttached}
                onDragBlocked={() => {
                  if (structureLocked) {
                    onNotify(t('agentBuilder.webSearchLocked'));
                  } else if (!isConfigured) {
                    onNotify(
                      t('agentBuilder.webSearchConfigureFirst', {
                        name: meta.label,
                      }),
                    );
                  } else if (attached) {
                    onNotify(t('agentBuilder.webSearchOnlyOne'));
                  }
                }}
                isAdmin={Boolean(isAdmin)}
                onConfigure={() => handleConfigureClick(meta)}
              />
            );
          })
        )}
      </SidebarCategoryRow>
      )}

      {isAdmin && (
        <ConfigurePanel
          open={Boolean(configurePanel)}
          provider={configurePanel?.provider ?? null}
          providerMeta={configurePanel?.meta ?? null}
          existingProvider={existingConfigureProvider}
          onClose={handlePanelClose}
          onSaveSuccess={handlePanelSaveSuccess}
          onDeleteSuccess={handlePanelDeleteSuccess}
        />
      )}
    </>
  );
}

function ProviderRow({
  meta,
  configured,
  isConfigured,
  isAttached,
  dragBlocked,
  structureLocked,
  anotherAttached,
  isAdmin,
  onDragBlocked,
  onConfigure,
}: {
  meta: WebSearchProviderMeta;
  configured: ConfiguredWebSearchProvider | null;
  isConfigured: boolean;
  isAttached: boolean;
  dragBlocked: boolean;
  structureLocked: boolean;
  anotherAttached: boolean;
  isAdmin: boolean;
  onDragBlocked: () => void;
  onConfigure: () => void;
}) {
  const { t } = useTranslation();
  const dimmed = (dragBlocked && !isAttached) || (anotherAttached && !isAttached);
  const tapAdd = usePaletteTapAdd(buildWebSearchDragData(meta, configured), dragBlocked);

  return (
    <Box mb="1">
      <Flex
        align="center"
        gap="2"
        px="2"
        py="1"
        mx="1"
        draggable
        onDragStart={(e) => {
          if (dragBlocked) {
            e.preventDefault();
            onDragBlocked();
            return;
          }
          e.dataTransfer.effectAllowed = 'move';
          const data = buildWebSearchDragData(meta, configured);
          Object.entries(data).forEach(([k, v]) => {
            e.dataTransfer.setData(k, v);
          });
        }}
        // Height from `.agent-builder-draggable-row` (36px, 44px on phones), as every other palette row: an inline
        // 32px here made these rows shorter and, on phones, smaller than a touch target.
        style={{
          borderRadius: 'var(--radius-2)',
          userSelect: 'none',
          cursor: dragBlocked
            ? isAttached
              ? 'default'
              : 'not-allowed'
            : 'grab',
          opacity: dimmed ? PALETTE_ROW_DISABLED_OPACITY : 1,
        }}
        className={
          dragBlocked
            ? 'agent-builder-draggable-row agent-builder-draggable-row--disabled'
            : 'agent-builder-draggable-row'
        }
      >
        {meta.iconType === 'image' ? (
          <ThemeableAssetIcon
            {...themeableAssetIconPresets.agentBuilderCategoryRow}
            src={meta.icon}
            size={18}
          />
        ) : (
          <MaterialIcon
            name={meta.icon}
            size={18}
            color="var(--slate-11)"
            style={{ flexShrink: 0 }}
          />
        )}

        <Text
          size="2"
          style={{
            flex: 1,
            minWidth: 0,
            color: 'var(--slate-12)',
            overflow: 'hidden',
            textOverflow: 'ellipsis',
            whiteSpace: 'nowrap',
          }}
        >
          {meta.label}
        </Text>

        {isAttached ? (
          <Tooltip content={t('agentBuilder.attached')}>
            <span
              style={{
                display: 'inline-flex',
                alignItems: 'center',
                flexShrink: 0,
              }}
            >
              <MaterialIcon
                name="check_circle"
                size={16}
                color="var(--accent-11)"
              />
            </span>
          </Tooltip>
        ) : isConfigured ? (
          <Tooltip content={t('workspace.webSearch.badges.configured')}>
            <span
              style={{
                display: 'inline-flex',
                alignItems: 'center',
                flexShrink: 0,
              }}
            >
              <MaterialIcon
                name="check_circle"
                size={16}
                color="var(--green-11)"
              />
            </span>
          </Tooltip>
        ) : null}

        <TapAddButton onTap={tapAdd} />

        {meta.configurable && isAdmin ? (
          <Box
            onClick={(e) => e.stopPropagation()}
            onPointerDown={(e) => e.stopPropagation()}
            style={{
              display: 'inline-flex',
              alignItems: 'center',
              flexShrink: 0,
            }}
          >
            <Tooltip
              content={
                isConfigured
                  ? t('action.edit')
                  : t('agentBuilder.configureShort')
              }
            >
              <IconButton
                aria-label={isConfigured ? t('action.edit') : t('agentBuilder.configureShort')}
                type="button"
                size="1"
                variant="ghost"
                color="gray"
                onClick={(e) => {
                  e.stopPropagation();
                  onConfigure();
                }}
                disabled={structureLocked}
              >
                <MaterialIcon
                  name="settings"
                  size={16}
                  color={
                    isConfigured ? 'var(--slate-11)' : 'var(--amber-11)'
                  }
                />
              </IconButton>
            </Tooltip>
          </Box>
        ) : null}
      </Flex>
    </Box>
  );
}
