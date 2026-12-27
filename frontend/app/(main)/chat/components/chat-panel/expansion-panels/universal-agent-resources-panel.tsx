'use client';

import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import { Link } from '@/lib/navigation';
import {
  Badge,
  Box,
  Button,
  Callout,
  Checkbox,
  Flex,
  IconButton,
  Text,
} from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { SegmentedTabs } from '@/app/components/ui/segmented-tabs';
import { SkeletonBar, SkeletonGlyph } from '@/app/components/ui/list-skeleton';
import { SrLabel } from '@/app/components/data-display/page-skeletons';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { Fold } from '@/app/components/ui/fold';
import { ConnectorIcon, resolveConnectorType } from '@/app/components/ui/ConnectorIcon';
import { UniversalToolsetRowIcon } from './universal-toolset-row-icon';
import { PanelSearchInput } from './panel-search-input';
import { useChatStore, ASSISTANT_CTX } from '@/chat/store';
import { MAX_TOOLSETS_LIST_LIMIT, ToolsetsApi } from '@/app/(main)/toolsets/api';
import type { BuilderSidebarToolset } from '@/app/(main)/toolsets/api';
import {
  useFeatureFlagsStore,
  selectMcpEnabled,
  selectActionsEnabled,
  selectApiToolsetsEnabled,
} from '@/lib/store/feature-flags-store';
import { ApiToolsetsApi } from '@/app/(main)/workspace/api-toolsets/api';
import type { ApiToolset } from '@/app/(main)/workspace/api-toolsets/types';
import { McpServersApi } from '@/app/(main)/workspace/mcp-servers/api';
import { McpServerIcon } from '@/app/(main)/workspace/mcp-servers/components';
import type { McpMyServerEntry } from '@/app/(main)/workspace/mcp-servers/types';
import { useUserStore, selectIsAdmin } from '@/lib/store/user-store';
import { toastApiFailure } from '@/lib/api/error-toast';
import { onSessionEnd } from '@/lib/api/session-cache';
import { CollectionsTab } from './connectors-collections/collections-tab';
import { McpConnectRows, mcpServersToConnect } from './mcp-connect-rows';
import { ToolsetConnectRows, actionName, actionsToConnect } from './toolset-connect-rows';
import { ApiActionConnectRows, apiActionsToConnect } from './api-action-connect-rows';
import type { AgentCapabilities } from '@/chat/types';
import type { CollectionScopeSelection } from './connectors-collections/collections-tab';
import { FilterPanelFooterExtras, useFilterPanelExtraTab } from '@/config';
import {
  bareToolFullName,
  buildApiActionGroups,
  buildCatalogMcpGroups,
  buildCatalogToolGroups,
  type CatalogToolGroupRow,
} from '@/chat/tool-groups';

type ExpansionViewMode = 'inline' | 'overlay';

// 'extra' is the tab an edition may add (useFilterPanelExtraTab), shown first; hidden when there is none.
const TAB_VALUES = ['extra', 'connectors', 'collections', 'actions', 'mcp'] as const;
type TabValue = (typeof TAB_VALUES)[number];

function UniversalAgentFilterTablist({
  value,
  onValueChange,
  labels,
  disabledTabs = [],
  hiddenTabs = [],
}: {
  value: TabValue;
  onValueChange: (next: TabValue) => void;
  labels: Record<TabValue, string>;
  disabledTabs?: TabValue[];
  /** Tabs excluded entirely (not just disabled) — e.g. 'mcp' when ENABLE_MCP is off. */
  hiddenTabs?: TabValue[];
}) {
  const { t } = useTranslation();
  const items = useMemo(
    () =>
      TAB_VALUES.filter((v) => !hiddenTabs.includes(v)).map((v) => ({
        value: v,
        label: labels[v],
        disabled: disabledTabs.includes(v),
      })),
    [hiddenTabs, disabledTabs, labels]
  );

  return (
    // The one segmented control of the apps panel: segments hug their labels and one pill slides between them.
    <SegmentedTabs
      size="1"
      aria-label={t('chat.agentResources.filterTabsLabel', { defaultValue: 'What to show' })}
      value={value}
      onValueChange={onValueChange}
      items={items}
    />
  );
}

const OLIVE_ROW = {
  backgroundColor: 'var(--olive-2)',
  border: '1px solid var(--olive-3)',
  borderRadius: '3px',
} as const;

const GROUP_SKELETON_WIDTHS = [150, 104, 182, 128];

/**
 * Placeholder rows while the Actions or MCP list loads: the same box and padding as a group row, with
 * its checkbox, icon, name, count badge and expand button, so nothing moves when the real rows arrive.
 */
function ResourceGroupsSkeleton({ label }: { label: string }) {
  return (
    <Flex direction="column" gap="2" role="status" aria-busy="true" style={{ position: 'relative' }}>
      <SrLabel label={label} />
      {GROUP_SKELETON_WIDTHS.map((width, i) => (
        <Flex
          key={i}
          aria-hidden="true"
          align="center"
          justify="between"
          gap="2"
          style={{ ...OLIVE_ROW, padding: 'var(--space-2)' }}
        >
          <Flex align="center" gap="2" style={{ flex: 1, minWidth: 0 }}>
            <SkeletonGlyph size={16} />
            <SkeletonGlyph size={20} />
            <SkeletonBar width={width} style={{ maxWidth: '60%' }} />
          </Flex>
          <Flex align="center" gap="1" style={{ flexShrink: 0 }}>
            <SkeletonBar width={56} style={{ height: 20 }} />
            <Box style={{ width: 24, height: 24, display: 'grid', placeItems: 'center' }}>
              <SkeletonGlyph size={12} />
            </Box>
          </Flex>
        </Flex>
      ))}
    </Flex>
  );
}

const CHECKBOX_ALIGN: React.CSSProperties = {
  display: 'flex',
  alignItems: 'center',
  justifyContent: 'center',
  flexShrink: 0,
  lineHeight: 0,
};

function humanizeUnderscores(value: string): string {
  return value.replace(/_/g, ' ');
}

function toolsetSubtitle(group: { fullNames: string[] }): string {
  const raw = group.fullNames[0];
  if (!raw) return '';
  const fn = bareToolFullName(raw);
  if (!fn.includes('.')) return '';
  return fn
    .slice(0, fn.indexOf('.'))
    .replace(/_/g, ' ')
    .trim();
}

/** Page size used for the paginated my-toolsets fetch in the Actions tab. */
const ACTIONS_PAGE_SIZE = 50;

/**
 * Module-level actions cache — survives tab switches (Actions ↔ Connectors/Collections)
 * within the same page session so we never re-fetch on every remount.
 *
 * `lastFetchedAt` is set on each successful page-1 fetch.  When the component mounts
 * and detects a stale cache (older than CACHE_TTL_MS) it re-fetches from page 1.
 * Emptied at session end, so the next person to sign in never sees these lists.
 */
const CACHE_TTL_MS = 5 * 60 * 1000; // 5 minutes
interface ActionsPageCache {
  toolsets: BuilderSidebarToolset[];
  page: number;
  hasMore: boolean;
  lastFetchedAt: number;
  /** The person's actions not signed in to yet, listed with a Connect button. */
  toConnect: BuilderSidebarToolset[];
  /** API actions, connected or not; not paginated, so reloaded with page 1. */
  apiActions: ApiToolset[];
  /** The API actions flag when `apiActions` was loaded: flags can arrive after the panel first loads. */
  apiActionsEnabled: boolean;
}

function emptyActionsCache(apiActionsEnabled = false): ActionsPageCache {
  return { toolsets: [], page: 0, hasMore: false, lastFetchedAt: 0, toConnect: [], apiActions: [], apiActionsEnabled };
}

let _actionsPageCache: ActionsPageCache = emptyActionsCache();

/** Without this list the tab still shows the connected actions, so a failure only hides Connect. */
async function loadActionsToConnect(): Promise<BuilderSidebarToolset[]> {
  try {
    const { toolsets } = await ToolsetsApi.getAllMyToolsets({
      authStatus: 'not-authenticated',
      limitPerPage: MAX_TOOLSETS_LIST_LIMIT,
    });
    return toolsets;
  } catch (err) {
    console.error('[UniversalAgentResourcesPanel] Failed to load actions to connect', err);
    return [];
  }
}

/**
 * Module-level MCP cache, mirroring `_actionsPageCache`. `getMyMcpServers` isn't paginated —
 * a single fetch on mount is enough — but the same TTL-based staleness check applies.
 * Holds every server, connected or not: the ones a sign-in keeps out are listed with a
 * Connect button.
 */
const EMPTY_MCP_CACHE: { instances: McpMyServerEntry[]; lastFetchedAt: number } = { instances: [], lastFetchedAt: 0 };
let _mcpCache = EMPTY_MCP_CACHE;

onSessionEnd(() => {
  _actionsPageCache = emptyActionsCache();
  _mcpCache = EMPTY_MCP_CACHE;
});

interface UniversalAgentResourcesPanelProps {
  onToggleView?: () => void;
  /** Closes the panel (passed to the extra tab). */
  onClose?: () => void;
  viewMode?: ExpansionViewMode;
  /**
   * The sources this composer's question is narrowed to, and where a change goes. Defaults to the chat's own filters.
   * The Collections and All records dock passes its own, so a pick there scopes only the question it sends.
   */
  selection?: CollectionScopeSelection;
  onSelectionChange?: (next: CollectionScopeSelection) => void;
  /** The switches this composer's question is sent with (`chatSwitches`). Defaults to the general ones. */
  switches?: AgentCapabilities;
}

/**
 * Connectors · Collections · Actions panel for universal agent mode
 * (main chat, `queryMode === 'agent'`, no `agentId` in URL).
 *
 * - Connectors / Collections: delegate to CollectionsTab (same data path as assistant;
 *   optional “all connectors by default” hint is derived there for main `/chat` without an agent).
 * - Actions: loads from GET /api/v1/toolsets/my-toolsets — connected instances' tools, then the
 *   ones still to sign in to, each with a Connect button.
 * - Tool selection is stored in `universalAgentStreamTools` (ASSISTANT_CTX, not agent-scoped).
 * - Shows a model-gate warning when no reasoning-capable model is configured.
 */
export function UniversalAgentResourcesPanel({
  onToggleView,
  onClose,
  viewMode = 'inline',
  selection: selectionProp,
  onSelectionChange,
  switches,
}: UniversalAgentResourcesPanelProps) {
  const { t } = useTranslation();
  const extraTab = useFilterPanelExtraTab();
  // Opens on the extra tab only when it asks to be first.
  const [tab, setTab] = useState<TabValue>(extraTab?.openFirst ? 'extra' : 'connectors');
  const [search, setSearch] = useState('');
  const [expandedGroups, setExpandedGroups] = useState<Record<string, boolean>>({});
  const mcpEnabled = useFeatureFlagsStore(selectMcpEnabled);
  const actionsEnabled = useFeatureFlagsStore(selectActionsEnabled);
  const apiActionsEnabled = useFeatureFlagsStore(selectApiToolsetsEnabled);
  const isAdmin = useUserStore(selectIsAdmin) ?? false;
  const [mcpInstances, setMcpInstances] = useState<McpMyServerEntry[]>(() => _mcpCache.instances);
  const [unconnectedActions, setUnconnectedActions] = useState<BuilderSidebarToolset[]>(
    () => _actionsPageCache.toConnect
  );
  const [apiActions, setApiActions] = useState<ApiToolset[]>(() => _actionsPageCache.apiActions);

  const settings = useChatStore((s) => s.settings);
  const setChatFilters = useChatStore((s) => s.setFilters);
  const selection = selectionProp ?? settings.filters;
  const setFilters = onSelectionChange ?? setChatFilters;
  const agentCapabilities = switches ?? settings.agentCapabilities;

  const toolGroups = useChatStore((s) => s.universalAgentToolGroups);
  const toolCatalog = useChatStore((s) => s.universalAgentToolCatalogFullNames);
  const selectedTools = useChatStore((s) => s.universalAgentStreamTools);
  const toolsLoading = useChatStore((s) => s.universalAgentToolsLoading);
  const toolsError = useChatStore((s) => s.universalAgentToolsError);
  const setSelectedTools = useChatStore((s) => s.setUniversalAgentStreamTools);
  const hydrateResources = useChatStore((s) => s.hydrateUniversalAgentResources);
  const setToolsLoading = useChatStore((s) => s.setUniversalAgentToolsLoading);
  const setToolsError = useChatStore((s) => s.setUniversalAgentToolsError);

  const mcpGroups = useChatStore((s) => s.universalAgentMcpGroups);
  const mcpCatalog = useChatStore((s) => s.universalAgentMcpCatalogFullNames);
  const mcpLoading = useChatStore((s) => s.universalAgentMcpLoading);
  const mcpError = useChatStore((s) => s.universalAgentMcpError);
  const hydrateMcpResources = useChatStore((s) => s.hydrateUniversalAgentMcpResources);
  const setMcpLoading = useChatStore((s) => s.setUniversalAgentMcpLoading);
  const setMcpError = useChatStore((s) => s.setUniversalAgentMcpError);

  /** Detect whether a reasoning model is available for the assistant context. */
  const hasReasoningModel = useMemo(() => {
    const ctxModels = settings.availableModels[ASSISTANT_CTX]?.models ?? [];
    return ctxModels.some((m) => m.isReasoning);
  }, [settings.availableModels]);

  /**
   * The model list may not have been fetched yet (availableModels is empty).
   * Only show the gate when we have at least one model entry AND none are reasoning.
   */
  const modelsLoaded = (settings.availableModels[ASSISTANT_CTX]?.models?.length ?? 0) > 0;
  const showModelGate = modelsLoaded && !hasReasoningModel;

  const selectedCount = useMemo(() => {
    if (selectedTools === null) return toolCatalog.length + mcpCatalog.length;
    return selectedTools.length;
  }, [selectedTools, toolCatalog.length, mcpCatalog.length]);

  // ── Pagination state ──
  const [isLoadingMore, setIsLoadingMore] = useState(false);
  const [hasNextPage, setHasNextPage] = useState(false);
  const isFetchingPageRef = useRef(false);

  /**
   * Load a single page and append it to the module-level cache then rebuild groups. Page 1 also
   * reloads the actions still to connect. `quiet` (after a sign-in): refresh in place, reloading
   * every page already shown, and keep what is shown if the refresh fails.
   */
  const loadPage = useCallback(
    async (page: number, { quiet = false }: { quiet?: boolean } = {}) => {
      if (isFetchingPageRef.current) return undefined;
      isFetchingPageRef.current = true;
      const previousApiActions = _actionsPageCache.apiActions;

      if (page === 1) {
        if (!quiet) {
          _actionsPageCache = emptyActionsCache(apiActionsEnabled);
          setToolsLoading(true);
        }
      } else {
        setIsLoadingMore(true);
      }

      const lastPage = quiet ? Math.max(page, _actionsPageCache.page) : page;
      try {
        const [results, toConnect, apiActions] = await Promise.all([
          Promise.all(
            Array.from({ length: lastPage - page + 1 }, (_, i) =>
              ToolsetsApi.getMyToolsets({
                page: page + i,
                limit: ACTIONS_PAGE_SIZE,
                authStatus: 'authenticated',
              })
            )
          ),
          page === 1 ? loadActionsToConnect() : Promise.resolve(_actionsPageCache.toConnect),
          // A failed request keeps the last list rather than emptying it; the cache's expiry
          // retries it. (Retrying at once would loop: this effect re-runs after every load.)
          page === 1 && apiActionsEnabled
            ? ApiToolsetsApi.listInstances().catch(() => previousApiActions)
            : Promise.resolve(_actionsPageCache.apiActions),
        ]);
        const result = results[results.length - 1]!;

        _actionsPageCache = {
          toolsets: [...(page === 1 ? [] : _actionsPageCache.toolsets), ...results.flatMap((r) => r.toolsets)],
          page: lastPage,
          hasMore: result.hasNext,
          lastFetchedAt: page === 1 ? Date.now() : _actionsPageCache.lastFetchedAt,
          toConnect,
          apiActions,
          apiActionsEnabled: page === 1 ? apiActionsEnabled : _actionsPageCache.apiActionsEnabled,
        };
        setUnconnectedActions(toConnect);
        setApiActions(apiActions);

        // Rebuild from full accumulated list so instanceId-based discriminators are stable.
        const groups = [
          ...buildCatalogToolGroups(_actionsPageCache.toolsets),
          ...buildApiActionGroups(apiActions.filter((action) => action.isConnected)),
        ];
        const catalogFullNames = groups.flatMap((g) => g.fullNames);
        hydrateResources({ toolGroups: groups, toolCatalogFullNames: catalogFullNames });
        setHasNextPage(result.hasNext);
        return groups;
      } catch (err) {
        console.error('[UniversalAgentResourcesPanel] Failed to load my-toolsets page', page, err);
        if (quiet) {
          toastApiFailure(err, t('chat.universalAgent.toolsLoadError', { defaultValue: 'Failed to load available actions.' }));
        } else if (page === 1) {
          // Mark cache so the initial-load effect does not retry in a tight loop on failure.
          _actionsPageCache = { ..._actionsPageCache, lastFetchedAt: Date.now() };
          setToolsError(
            t('chat.universalAgent.toolsLoadError', {
              defaultValue: 'Failed to load available actions.',
            })
          );
          setToolsLoading(false);
        }
        return undefined;
      } finally {
        if (page > 1) setIsLoadingMore(false);
        isFetchingPageRef.current = false;
      }
    },
    [apiActionsEnabled, hydrateResources, setToolsLoading, setToolsError, t]
  );

  // Initial load — skips re-fetch when the module cache has a fresh page-1 result
  // (including “success but zero actionable tools”, where toolGroups stay empty).
  // Refetches when the cache is older than CACHE_TTL_MS. Skipped entirely when
  // Actions is disabled — the tab is hidden, so there's nothing to render this
  // data into (mirrors the MCP load effect below).
  useEffect(() => {
    if (!actionsEnabled || toolsLoading) return;
    const lastAt = _actionsPageCache.lastFetchedAt;
    const cacheStale =
      lastAt <= 0 ||
      Date.now() - lastAt > CACHE_TTL_MS ||
      _actionsPageCache.apiActionsEnabled !== apiActionsEnabled;
    const hasFreshPage1 = lastAt > 0 && !cacheStale;
    if (hasFreshPage1) {
      setHasNextPage(_actionsPageCache.hasMore);
      return;
    }
    void loadPage(1);
  }, [actionsEnabled, apiActionsEnabled, toolsLoading, loadPage]);

  const handleLoadMore = useCallback(() => {
    if (!hasNextPage || isLoadingMore) return;
    void loadPage(_actionsPageCache.page + 1);
  }, [hasNextPage, isLoadingMore, loadPage]);

  // ── MCP servers (my-mcp-servers, authenticated instances, one-shot fetch) ──
  const isFetchingMcpRef = useRef(false);

  /** `quiet`: refresh in place (after a sign-in) instead of showing the loading state. */
  const loadMcp = useCallback(async ({ quiet = false }: { quiet?: boolean } = {}) => {
    if (isFetchingMcpRef.current) return undefined;
    isFetchingMcpRef.current = true;
    if (!quiet) setMcpLoading(true);
    try {
      const result = await McpServersApi.getMyMcpServers(true);
      const instances = result.instances || [];
      _mcpCache = { instances, lastFetchedAt: Date.now() };
      setMcpInstances(instances);

      const groups = buildCatalogMcpGroups(instances.filter((entry) => entry.isAuthenticated));
      const catalogFullNames = groups.flatMap((g) => g.fullNames);
      hydrateMcpResources({ mcpGroups: groups, mcpCatalogFullNames: catalogFullNames });
      return groups;
    } catch (err) {
      console.error('[UniversalAgentResourcesPanel] Failed to load my-mcp-servers', err);
      _mcpCache = { ..._mcpCache, lastFetchedAt: Date.now() };
      const message = t('chat.universalAgent.mcpLoadError', { defaultValue: 'Failed to load MCP servers.' });
      // A background refresh that fails keeps the servers already shown, like the Actions list does.
      if (quiet) toastApiFailure(err, message);
      else setMcpError(message);
      setMcpLoading(false);
      return undefined;
    } finally {
      isFetchingMcpRef.current = false;
    }
  }, [hydrateMcpResources, setMcpLoading, setMcpError, t]);

  // Initial load — skips re-fetch when the module cache has fresh data (including
  // "success but zero authenticated servers", where mcpGroups stay empty).
  // Skipped entirely when MCP is disabled — the tab is hidden, so there's
  // nothing to render this data into.
  useEffect(() => {
    if (!mcpEnabled || mcpLoading) return;
    const lastAt = _mcpCache.lastFetchedAt;
    const cacheStale = lastAt <= 0 || Date.now() - lastAt > CACHE_TTL_MS;
    if (!cacheStale) return;
    void loadMcp();
  }, [mcpEnabled, mcpLoading, loadMcp]);

  // Fresh on every visit to the Actions or MCP tab, including the one the panel opens on: one may have
  // been connected or removed since, which the cache above would otherwise hide for up to CACHE_TTL_MS.
  // A tab with nothing listed reloads with its skeleton; one with items refreshes them in place.
  const visitedTabRef = useRef<typeof tab | null>(null);
  useEffect(() => {
    if (visitedTabRef.current === tab) return;
    visitedTabRef.current = tab;
    if (tab === 'actions' && actionsEnabled) void loadPage(1, { quiet: toolCatalog.length > 0 });
    if (tab === 'mcp' && mcpEnabled) void loadMcp({ quiet: mcpCatalog.length > 0 });
  }, [tab, actionsEnabled, mcpEnabled, loadPage, loadMcp]);

  // ── Tool selection helpers (same semantics as AgentScopedResourcesPanel) ──

  // Like connectors and collections: nothing ticked (`null`) means every tool is used, and ticks show only the
  // tools picked by hand, which narrow the agent to them. Unticking the last one goes back to every tool.
  const isToolOn = useCallback(
    (fullName: string) => selectedTools !== null && selectedTools.includes(fullName),
    [selectedTools]
  );

  const toggleTool = useCallback(
    (fullName: string) => {
      const cur = useChatStore.getState().universalAgentStreamTools ?? [];
      const next = cur.includes(fullName) ? cur.filter((x) => x !== fullName) : [...cur, fullName];
      setSelectedTools(next.length > 0 ? next : null);
    },
    [setSelectedTools]
  );

  const groupCheckState = useCallback(
    (fullNames: string[]): boolean | 'indeterminate' => {
      const on = fullNames.filter((fn) => isToolOn(fn)).length;
      if (on === 0) return false;
      if (on === fullNames.length) return true;
      return 'indeterminate';
    },
    [isToolOn]
  );

  const setGroupToolsEnabled = useCallback(
    (fullNames: string[], enabled: boolean) => {
      const nextSet = new Set(useChatStore.getState().universalAgentStreamTools ?? []);
      for (const fn of fullNames) {
        if (enabled) nextSet.add(fn);
        else nextSet.delete(fn);
      }
      setSelectedTools(nextSet.size > 0 ? Array.from(nextSet) : null);
    },
    [setSelectedTools]
  );

  const resetToDefaults = useCallback(() => {
    setSelectedTools(null);
    setFilters({ apps: [], kb: [] });
  }, [setSelectedTools, setFilters]);

  // When internalSearch is turned off, snap tab to 'actions' if currently on a disabled tab.
  const internalSearchEnabled = agentCapabilities.internalSearch;
  // The "+" menu's Actions switch (toolsets and MCP servers) turns both tabs off the same way.
  const actionsOn = agentCapabilities.actions !== false;
  const disabledTabs = useMemo<TabValue[]>(
    () => [
      ...(!internalSearchEnabled ? (['connectors', 'collections', 'extra'] as TabValue[]) : []),
      ...(!actionsOn ? (['actions', 'mcp'] as TabValue[]) : []),
    ],
    [internalSearchEnabled, actionsOn]
  );
  const hasExtraTab = extraTab !== null;
  const hiddenTabs = useMemo<TabValue[]>(
    () => [
      ...(mcpEnabled ? [] : (['mcp'] as TabValue[])),
      ...(actionsEnabled ? [] : (['actions'] as TabValue[])),
      ...(hasExtraTab ? [] : (['extra'] as TabValue[])),
    ],
    [mcpEnabled, actionsEnabled, hasExtraTab]
  );

  // If the active tab becomes disabled or hidden, switch to the first tab that's neither.
  React.useEffect(() => {
    if (disabledTabs.includes(tab) || hiddenTabs.includes(tab)) {
      const fallback = TAB_VALUES.find((v) => !disabledTabs.includes(v) && !hiddenTabs.includes(v));
      if (fallback) setTab(fallback);
    }
  }, [disabledTabs, hiddenTabs, tab]);

  // Every tab off (Internal search and Actions both switched off): say so instead of a disabled tab's body.
  const allTabsOff = TAB_VALUES.every((v) => disabledTabs.includes(v) || hiddenTabs.includes(v));

  // ── Filtered views ──

  const filterGroupsBySearch = useCallback(
    (groups: CatalogToolGroupRow[]): CatalogToolGroupRow[] =>
      groups
        .map((g) => ({
          ...g,
          fullNames: g.fullNames.filter((key) => {
            if (!search.trim()) return true;
            const q = search.toLowerCase();
            // The row shows `toolLabels` (an API action's operation summary), so search it too.
            const desc = `${g.toolDescriptions?.[key] ?? ''} ${g.toolLabels?.[key] ?? ''}`.toLowerCase();
            // Strip the instanceId prefix when comparing against the search term
            const bare = bareToolFullName(key);
            return bare.toLowerCase().includes(q) || g.label.toLowerCase().includes(q) || desc.includes(q);
          }),
        }))
        .filter((g) => g.fullNames.length > 0),
    [search]
  );

  const filteredToolGroups = useMemo(
    () => filterGroupsBySearch(toolGroups),
    [filterGroupsBySearch, toolGroups]
  );

  const filteredMcpGroups = useMemo(
    () => filterGroupsBySearch(mcpGroups),
    [filterGroupsBySearch, mcpGroups]
  );

  const mcpToConnect = useMemo(
    () => mcpServersToConnect(mcpInstances, { isAdmin, listed: new Set(mcpGroups.map((g) => g.instanceId)) }),
    [mcpInstances, isAdmin, mcpGroups]
  );
  const filteredMcpToConnect = useMemo(() => {
    const q = search.trim().toLowerCase();
    return q ? mcpToConnect.filter(({ entry }) => entry.name.toLowerCase().includes(q)) : mcpToConnect;
  }, [mcpToConnect, search]);

  const toolsetsToConnect = useMemo(
    () => actionsToConnect(unconnectedActions, new Set(toolGroups.map((g) => g.instanceId))),
    [unconnectedActions, toolGroups]
  );
  const filteredToolsetsToConnect = useMemo(() => {
    const q = search.trim().toLowerCase();
    return q ? toolsetsToConnect.filter((ts) => actionName(ts).toLowerCase().includes(q)) : toolsetsToConnect;
  }, [toolsetsToConnect, search]);

  const apiActionsNotConnected = useMemo(() => apiActionsToConnect(apiActions), [apiActions]);
  const filteredApiActionsToConnect = useMemo(() => {
    const q = search.trim().toLowerCase();
    return q
      ? apiActionsNotConnected.filter((action) => action.name.toLowerCase().includes(q))
      : apiActionsNotConnected;
  }, [apiActionsNotConnected, search]);

  const handleActionConnected = useCallback(
    async (instanceId: string) => {
      // A Load more still running would turn this refresh away.
      while (isFetchingPageRef.current) await new Promise((resolve) => setTimeout(resolve, 100));
      const groups = await loadPage(1, { quiet: true });
      const connected = groups?.find((g) => g.instanceId === instanceId);
      // Someone who picked tools by hand gets the new action's on; "all tools" (null) already has them.
      if (connected && useChatStore.getState().universalAgentStreamTools !== null) {
        setGroupToolsEnabled(connected.fullNames, true);
      }
    },
    [loadPage, setGroupToolsEnabled]
  );

  const handleMcpConnected = useCallback(
    async (instanceId: string) => {
      // A refresh still running would turn this one away, and could land with the list from before the sign-in.
      while (isFetchingMcpRef.current) await new Promise((resolve) => setTimeout(resolve, 100));
      const groups = await loadMcp({ quiet: true });
      const connected = groups?.find((g) => g.instanceId === instanceId);
      // Someone who picked tools by hand gets the new server's on; "all tools" (null) already has them.
      if (connected && useChatStore.getState().universalAgentStreamTools !== null) {
        setGroupToolsEnabled(connected.fullNames, true);
      }
    },
    [loadMcp, setGroupToolsEnabled]
  );

  const tabPlaceholders = [
    '', // 'extra': the tab has its own search
    t('chat.agentResources.searchConnectors', { defaultValue: 'Search connectors' }),
    t('chat.agentResources.searchCollections', { defaultValue: 'Search collections' }),
    t('chat.agentResources.searchActions', { defaultValue: 'Search actions' }),
    t('chat.agentResources.searchMcp', { defaultValue: 'Search MCP servers' }),
  ];
  const tabIndex = TAB_VALUES.indexOf(tab);
  const searchPlaceholder = tabPlaceholders[tabIndex >= 0 ? tabIndex : 0];

  const tabLabels = useMemo(
    () => ({
      connectors: t('nav.connectors', { defaultValue: 'Connectors' }),
      collections: t('nav.collections', { defaultValue: 'Collections' }),
      extra: extraTab?.label ?? '',
      actions: t('chat.agentResources.actionsTab', { defaultValue: 'Actions' }),
      mcp: t('chat.agentResources.mcpTab', { defaultValue: 'MCP' }),
    }),
    [t, extraTab?.label]
  );

  const toggleGroupExpanded = (key: string) => {
    setExpandedGroups((prev) => ({ ...prev, [key]: !prev[key] }));
  };

  const handleCollectionSelectionChange = useCallback(
    (next: CollectionScopeSelection) => {
      setFilters(next);
    },
    [setFilters]
  );

  /** Footer/empty-state "browse more" row shared by the Actions and MCP tabs. */
  const renderBrowseMoreRow = (opts: { href: string; label: string; ariaLabel: string }) => (
    <Flex
      align="center"
      justify="between"
      gap="2"
      style={{
        ...OLIVE_ROW,
        padding: 'var(--space-2) var(--space-2) var(--space-2) var(--space-3)',
      }}
    >
      <Flex align="center" gap="2" style={{ minWidth: 0 }}>
        <MaterialIcon name="apps" size={18} color="var(--gray-11)" />
        <Text size="2" weight="medium" style={{ color: 'var(--gray-11)' }} truncate>
          {opts.label}
        </Text>
      </Flex>
      <IconButton asChild size="1" variant="soft" color="gray" style={{ flexShrink: 0 }}>
        <Link href={opts.href} aria-label={opts.ariaLabel}>
          <MaterialIcon name="open_in_new" size={16} color="var(--gray-11)" />
        </Link>
      </IconButton>
    </Flex>
  );

  /**
   * Shared tab body for Actions (toolsets) and MCP — identical loading/error/empty states and
   * group-row/checkbox/expand/footer-link structure, differing only in copy, footer link target,
   * icons, and optional pagination (`afterGroups`, used by Actions' "Load more").
   */
  const renderResourceGroupsTab = ({
    groups,
    keyPrefix,
    loading,
    error,
    hasAnyBeforeFilter,
    loadingText,
    noDataText,
    noMatchText,
    footerCaption,
    footerLinkHref,
    footerLinkText,
    footerLinkAriaLabel,
    renderGroupIcon,
    renderToolIcon,
    afterGroups,
    extraRows,
  }: {
    groups: CatalogToolGroupRow[];
    keyPrefix: string;
    loading: boolean;
    error: string | null;
    hasAnyBeforeFilter: boolean;
    loadingText: string;
    noDataText: string;
    noMatchText: string;
    footerCaption: string;
    footerLinkHref: string;
    footerLinkText: string;
    footerLinkAriaLabel: string;
    renderGroupIcon: (group: CatalogToolGroupRow) => React.ReactNode;
    renderToolIcon: (bareFn: string, group: CatalogToolGroupRow) => React.ReactNode;
    afterGroups?: React.ReactNode;
    /** Rows after the groups that aren't groups (the MCP servers still to connect). */
    extraRows?: React.ReactNode;
  }) => {
    if (loading) {
      return (
        <ResourceGroupsSkeleton label={loadingText} />
      );
    }

    if (error) {
      return (
        <Text size="2" style={{ color: 'var(--red-11)', padding: 'var(--space-3)' }}>
          {error}
        </Text>
      );
    }

    if (groups.length === 0 && !extraRows) {
      return (
        <Flex direction="column" gap="2" style={{ padding: 'var(--space-3)' }}>
          <Text size="2" style={{ color: 'var(--slate-11)' }}>
            {hasAnyBeforeFilter ? noMatchText : noDataText}
          </Text>
          {renderBrowseMoreRow({
            href: footerLinkHref,
            label: footerLinkText,
            ariaLabel: footerLinkAriaLabel,
          })}
        </Flex>
      );
    }

    return (
      <>
        {groups.map((group) => {
          const groupKey = `${keyPrefix}:${group.instanceId}`;
          const subtitle = toolsetSubtitle(group);
          const expanded = Boolean(expandedGroups[groupKey]);
          const checkState = groupCheckState(group.fullNames);

          return (
            <Flex key={groupKey} direction="column" gap="1">
              <Flex
                align="center"
                justify="between"
                gap="2"
                style={{
                  ...OLIVE_ROW,
                  padding: 'var(--space-2)',
                  cursor: 'pointer',
                }}
                onClick={() => toggleGroupExpanded(groupKey)}
              >
                <Flex align="center" gap="2" style={{ flex: 1, minWidth: 0 }}>
                  <div
                    onClick={(e) => e.stopPropagation()}
                    onKeyDown={(e) => e.stopPropagation()}
                    role="presentation"
                    style={CHECKBOX_ALIGN}
                  >
                    <Checkbox
                      size="1"
                      aria-label={subtitle ? `${group.label}, ${subtitle}` : group.label}
                      checked={checkState}
                      onCheckedChange={(v) => {
                        setGroupToolsEnabled(group.fullNames, v === true);
                      }}
                    />
                  </div>
                  {renderGroupIcon(group)}
                  <Flex align="center" gap="1" style={{ flex: 1, minWidth: 0, flexWrap: 'wrap' }}>
                    <Text size="2" weight="medium" style={{ color: 'var(--gray-11)' }} truncate>
                      {group.label}
                    </Text>
                    {subtitle ? (
                      <>
                        <Text size="2" weight="medium" style={{ color: 'var(--gray-11)' }}>
                          ·
                        </Text>
                        <Text size="2" weight="medium" style={{ color: 'var(--gray-11)' }} truncate>
                          {subtitle}
                        </Text>
                      </>
                    ) : null}
                  </Flex>
                </Flex>
                <Flex align="center" gap="1" style={{ flexShrink: 0 }}>
                  <Badge size="1" variant="soft" color="green" highContrast>
                    {t('chat.agentResources.actionsCount', {
                      count: group.fullNames.length,
                    })}
                  </Badge>
                  <IconButton
                    type="button"
                    size="1"
                    variant="ghost"
                    color="gray"
                    aria-expanded={expanded}
                    aria-label={expanded ? t('common.collapse') : t('common.expand')}
                    onClick={(e) => {
                      e.stopPropagation();
                      toggleGroupExpanded(groupKey);
                    }}
                  >
                    <MaterialIcon
                      name="chevron_right"
                      size={18}
                      color="var(--slate-11)"
                      style={{
                        transform: expanded ? 'rotate(90deg)' : undefined,
                        transition: 'transform 0.15s ease',
                      }}
                    />
                  </IconButton>
                </Flex>
              </Flex>

              <Fold open={expanded}>
                <Flex direction="column" gap="1">
                {group.fullNames.map((internalKey) => {
                  // Strip instanceId prefix for display and icon resolution
                  const fn = bareToolFullName(internalKey);
                  const shortRaw =
                    group.toolLabels?.[internalKey] ?? (fn.includes('.') ? fn.slice(fn.indexOf('.') + 1) : fn);
                  const short = humanizeUnderscores(shortRaw);
                  return (
                    <Flex
                      key={internalKey}
                      align="center"
                      gap="2"
                      onClick={() => toggleTool(internalKey)}
                      style={{
                        ...OLIVE_ROW,
                        marginLeft: 'var(--space-3)',
                        padding: 'var(--space-2) var(--space-3)',
                        cursor: 'pointer',
                      }}
                    >
                      <span style={CHECKBOX_ALIGN}>
                        <Checkbox
                          size="1"
                          aria-label={short}
                          checked={isToolOn(internalKey)}
                          onCheckedChange={() => toggleTool(internalKey)}
                          onClick={(e) => e.stopPropagation()}
                        />
                      </span>
                      {renderToolIcon(fn, group)}
                      <Flex direction="column" gap="0" style={{ flex: 1, minWidth: 0 }}>
                        <Text size="2" weight="medium" style={{ color: 'var(--gray-11)' }} truncate>
                          {short}
                        </Text>
                        <Text size="1" style={{ color: 'var(--gray-11)' }} truncate>
                          {fn}
                        </Text>
                      </Flex>
                    </Flex>
                  );
                })}
                </Flex>
              </Fold>
            </Flex>
          );
        })}

        {afterGroups}

        {extraRows}

        <Flex direction="column" gap="2" style={{ marginTop: 'var(--space-1)' }}>
          <Text size="1" style={{ color: 'var(--gray-11)' }}>
            {footerCaption}
          </Text>
          {renderBrowseMoreRow({
            href: footerLinkHref,
            label: footerLinkText,
            ariaLabel: footerLinkAriaLabel,
          })}
        </Flex>
      </>
    );
  };

  return (
    <Flex
      direction="column"
      gap="4"
      style={{ flex: 1, minHeight: 0, height: '100%', overflow: 'hidden' }}
    >
      {/* Model gate warning — non-dismissable; send button is disabled externally */}
      {showModelGate && (
        <Callout.Root color="amber" size="1" style={{ flexShrink: 0 }}>
          <Callout.Icon>
            <MaterialIcon name="warning" size={16} color="var(--amber-11)" />
          </Callout.Icon>
          <Callout.Text>
            {t('chat.universalAgent.noReasoningModel', {
              defaultValue:
                'No reasoning-capable model is configured. Configure one in Settings → AI Models before using Agent mode.',
            })}
          </Callout.Text>
        </Callout.Root>
      )}

      {/* Header: tabs + expand/collapse toggle */}
      <Flex align="center" justify="between" gap="2" style={{ width: '100%', flexShrink: 0 }}>
        <UniversalAgentFilterTablist
          value={tab}
          onValueChange={(next) => {
            setTab(next);
            setSearch('');
          }}
          labels={tabLabels}
          disabledTabs={disabledTabs}
          hiddenTabs={hiddenTabs}
        />
        <IconButton
          aria-label={viewMode === 'overlay' ? t('recordView.exitFullscreen') : t('recordView.openFullscreen')}
          variant="ghost"
          color="gray"
          size="1"
          onClick={onToggleView}
          style={{
            cursor: onToggleView ? 'pointer' : 'default',
            flexShrink: 0,
            // Radix pulls ghost buttons out by their padding; the header has its own.
            margin: 0,
            padding: 0,
            width: 32,
            height: 32,
          }}
        >
          <MaterialIcon
            name={viewMode === 'overlay' ? 'close_fullscreen' : 'open_in_full'}
            size={16}
            color="var(--slate-11)"
          />
        </IconButton>
      </Flex>

      {allTabsOff && (
        <Text size="2" role="note" style={{ color: 'var(--slate-11)', padding: 'var(--space-2) var(--space-1)' }}>
          {t('chat.agentResources.allTabsOff', {
            defaultValue: 'Internal search and Actions are off. Turn one on in the + menu to choose what this chat uses.',
          })}
        </Text>
      )}

      {/* Search (Actions + MCP tabs only) */}
      {!allTabsOff && (tab === 'actions' || tab === 'mcp') && (
        <Flex align="center" gap="2" style={{ width: '100%', flexShrink: 0 }}>
          <PanelSearchInput value={search} onChange={setSearch} placeholder={searchPlaceholder} />
        </Flex>
      )}

      {/* Like the Connectors note: with nothing ticked the agent may use every tool on the tab. */}
      {(tab === 'actions' || tab === 'mcp') &&
        selectedTools === null &&
        (tab === 'actions' ? toolGroups : mcpGroups).length > 0 && (
          <Text size="1" style={{ color: 'var(--slate-11)', padding: '0 var(--space-1)', flexShrink: 0 }}>
            {tab === 'actions' ? t('chat.actionsDefaultScopeHint') : t('chat.mcpDefaultScopeHint')}
          </Text>
        )}

      {/* Tab content */}
      <Flex
        direction="column"
        gap="2"
        style={{ flex: 1, minHeight: 0, overflowY: 'auto', width: '100%', display: allTabsOff ? 'none' : undefined }}
      >
        {/* Connectors + Collections share one CollectionsTab instance. Switching between the
            two tabs changes filterMode (a prop), which refetches the roots of that origin.
            The component only unmounts when the user switches to the Actions tab. */}
        {(tab === 'connectors' || tab === 'collections') && (
          <CollectionsTab
            selection={selection}
            onSelectionChange={handleCollectionSelectionChange}
            filterMode={tab}
            appearance="apps-panel"
          />
        )}

        {tab === 'extra' && extraTab && (
          <extraTab.Panel
            selection={selection}
            onSelectionChange={handleCollectionSelectionChange}
            onClose={onClose}
          />
        )}

        {/* Actions — from my-toolsets: connected actions' tools, then the ones to connect */}
        {tab === 'actions' &&
          renderResourceGroupsTab({
            groups: filteredToolGroups,
            keyPrefix: 'toolset',
            loading: toolsLoading,
            error: toolsError,
            hasAnyBeforeFilter:
              toolGroups.length > 0 || toolsetsToConnect.length > 0 || apiActionsNotConnected.length > 0,
            loadingText: t('chat.universalAgent.loadingTools', { defaultValue: 'Loading actions…' }),
            noDataText: t('chat.universalAgent.noActions', {
              defaultValue: 'No authenticated actions found. Connect integrations in Workspace → Actions.',
            }),
            noMatchText: t('chat.agentResources.noActionMatches', {
              defaultValue: 'No actions match your search.',
            }),
            footerCaption: t('chat.agentResources.configureMoreActions', {
              defaultValue: 'Configure more actions',
            }),
            footerLinkHref: '/workspace/actions',
            footerLinkText: t('chat.agentResources.browseWorkspaceActions', {
              defaultValue: 'Browse workspace actions',
            }),
            footerLinkAriaLabel: t('chat.agentResources.browseWorkspaceActionsAria', {
              defaultValue: 'Open workspace actions to add or manage integrations',
            }),
            renderGroupIcon: (group) => (
              <UniversalToolsetRowIcon
                toolsetSlug={group.toolsetSlug}
                label={group.label}
                iconPath={group.iconPath}
              />
            ),
            renderToolIcon: (fn) => {
              const toolPrefix = fn.includes('.') ? fn.slice(0, fn.indexOf('.')) : fn;
              return <ConnectorIcon type={resolveConnectorType(toolPrefix)} size={16} />;
            },
            afterGroups: hasNextPage ? (
              <Flex align="center" style={{ paddingTop: 'var(--space-1)' }}>
                <button
                  type="button"
                  onClick={handleLoadMore}
                  disabled={isLoadingMore}
                  style={{
                    background: 'none',
                    border: 'none',
                    cursor: isLoadingMore ? 'default' : 'pointer',
                    color: 'var(--olive-11)',
                    fontSize: 12,
                    padding: 0,
                    textAlign: 'left',
                  }}
                >
                  {isLoadingMore
                    ? t('agentBuilder.loadingMore', { defaultValue: 'Loading more…' })
                    : t('agentBuilder.loadMore', { defaultValue: 'Load more' })}
                </button>
              </Flex>
            ) : null,
            extraRows:
              filteredToolsetsToConnect.length > 0 || filteredApiActionsToConnect.length > 0 ? (
                <>
                  <ToolsetConnectRows
                    toolsets={filteredToolsetsToConnect}
                    rowStyle={OLIVE_ROW}
                    renderIcon={(ts) => (
                      <UniversalToolsetRowIcon
                        toolsetSlug={ts.toolsetType ?? ts.name}
                        label={actionName(ts)}
                        iconPath={ts.iconPath || undefined}
                      />
                    )}
                    onConnected={(id) => void handleActionConnected(id)}
                  />
                  <ApiActionConnectRows
                    actions={filteredApiActionsToConnect}
                    isAdmin={isAdmin}
                    rowStyle={OLIVE_ROW}
                    showHeading={filteredToolsetsToConnect.length === 0}
                    onConnected={(id) => void handleActionConnected(id)}
                  />
                </>
              ) : undefined,
          })}

        {/* MCP — from my-mcp-servers: connected servers' tools, then the ones to connect */}
        {tab === 'mcp' &&
          renderResourceGroupsTab({
            groups: filteredMcpGroups,
            keyPrefix: 'mcp',
            loading: mcpLoading,
            error: mcpError,
            hasAnyBeforeFilter: mcpGroups.length > 0 || mcpToConnect.length > 0,
            loadingText: t('chat.universalAgent.loadingMcp', { defaultValue: 'Loading MCP servers…' }),
            noDataText: t('chat.universalAgent.noMcpServers', {
              defaultValue: 'No authenticated MCP servers found. Connect one in Workspace → MCP Servers.',
            }),
            noMatchText: t('chat.agentResources.noMcpMatches', {
              defaultValue: 'No MCP servers match your search.',
            }),
            footerCaption: t('chat.agentResources.configureMoreMcp', {
              defaultValue: 'Configure more MCP servers',
            }),
            footerLinkHref: '/workspace/mcp-servers/personal',
            footerLinkText: t('chat.agentResources.browseWorkspaceMcp', {
              defaultValue: 'Browse MCP servers',
            }),
            footerLinkAriaLabel: t('chat.agentResources.browseWorkspaceMcpAria', {
              defaultValue: 'Open MCP servers to add or manage connections',
            }),
            renderGroupIcon: (group) => (
              <McpServerIcon instanceId={group.instanceId} typeId={group.typeId} name={group.label} size={18} />
            ),
            renderToolIcon: (_fn, group) => (
              <McpServerIcon instanceId={group.instanceId} typeId={group.typeId} name={group.label} size={16} color="var(--gray-11)" />
            ),
            extraRows:
              filteredMcpToConnect.length > 0 ? (
                <McpConnectRows
                  servers={filteredMcpToConnect}
                  rowStyle={OLIVE_ROW}
                  onConnected={(id) => void handleMcpConnected(id)}
                />
              ) : undefined,
          })}
      </Flex>

      {/* Footer */}
      <Flex align="center" justify="between" gap="2" style={{ flexShrink: 0 }}>
        <Button
          type="button"
          size="1"
          variant="ghost"
          color="gray"
          className="touch-size"
          onClick={resetToDefaults}
          style={{ height: 28, margin: 0, padding: '0 var(--space-2)', gap: 'var(--space-1)', cursor: 'pointer' }}
        >
          <MaterialIcon name="restart_alt" size={16} color="var(--slate-11)" />
          <Text size="1" weight="medium" style={{ color: 'var(--slate-11)' }}>
            {t('chat.agentResources.resetDefaults', { defaultValue: 'Reset to defaults' })}
          </Text>
        </Button>
        {tab !== 'actions' && tab !== 'mcp' && (
          <FilterPanelFooterExtras selection={selection} onSelectionChange={handleCollectionSelectionChange} />
        )}
        {(tab === 'actions' || tab === 'mcp') && (
          <Flex align="center" gap="2">
            <Text size="1" style={{ color: 'var(--gray-11)' }}>
              {t('chat.universalAgent.toolCount', {
                count: selectedCount,
                defaultValue: `{{count}} tools`,
              })}
            </Text>
          </Flex>
        )}
      </Flex>
    </Flex>
  );
}
