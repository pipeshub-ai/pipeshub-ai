'use client';

import React, { useCallback, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Flex, Text, TextField, ScrollArea, IconButton, Tooltip } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { Fold } from '@/app/components/ui/fold';
import { ConnectorIcon } from '@/app/components/ui';
import { CONTENT_PADDING } from '@/app/components/sidebar';
import type { Connector } from '@/app/(main)/workspace/connectors/types';
import type { SkillForBuilder } from '../../types';
import type { BuilderSidebarToolset } from '@/app/(main)/toolsets/api';
import type { NodeTemplate } from '../types';
import {
  filterMcpServerTools,
  filterPaletteGroup,
  filterToolsetTools,
  groupConnectorInstances,
  matchesPaletteSearch,
  PALETTE_GROUP_ROWS,
  prepareDragData,
} from '../sidebar-utils';
import type { ToolsetTypeKeyFlowNode } from '../sidebar-toolset-utils';
import { useSearchAwareExpanded } from '../sidebar-expand-utils';
import { useUserStore, selectIsAdmin } from '@/lib/store/user-store';
import { useWebSearchConfig } from '../hooks/use-web-search-config';
import { AGENT_LLM_FALLBACK_ICON, resolveLlmProviderIconPath } from '../display-utils';
import { ThemeableAssetIcon, themeableAssetIconPresets } from '@/app/components/ui/themeable-asset-icon';
import {
  useFeatureFlagsStore,
  selectMcpEnabled,
  selectActionsEnabled,
  selectSkillsEnabled,
} from '@/lib/store/feature-flags-store';
import { visibleWebSearchProviders } from './sidebar-web-search-section';
import { AgentBuilderToolsetsSection } from './sidebar-toolsets-section';
import { AgentBuilderMcpDiscovery } from './sidebar-mcp-discovery';
import { AgentBuilderMcpSection } from './sidebar-mcp-section';
import { AgentBuilderSkillsSection } from './sidebar-skills-section';
import { useGrantable } from './capability-badge';
import { SidebarCategoryRow } from './sidebar-category-row';
import { PaletteShowMore } from './palette-show-more';
import type { BuilderCatalogPaging } from '../hooks/use-agent-builder-data';
import { DraggableRow } from './sidebar-draggable-row';
import { AgentBuilderPaletteSkeletonList } from './agent-builder-palette-skeleton';
import type { McpMyServerEntry } from '../../../workspace/mcp-servers/types';
import type { McpInstanceIdFlowNode } from '../sidebar-mcp-utils';
import type { AgentWebSearchAttachment } from '../types';

const PALETTE_ICON_SIZE = 18;

/** Default open state for accordion keys not seeded up front (e.g. `knowledge-connector-*`). */
const DEFAULT_KNOWLEDGE_NEST_EXPANDED = false;

const paletteRowLabelStyle: React.CSSProperties = {
  flex: 1,
  minWidth: 0,
  fontSize: 14,
  fontWeight: 400,
  lineHeight: '20px',
  color: 'var(--olive-12)',
  whiteSpace: 'normal',
  overflowWrap: 'anywhere',
  wordBreak: 'break-word',
  textAlign: 'left',
};

const PALETTE_SEARCH_DEBOUNCE_MS = 300;

export function AgentBuilderSidebar(props: {
  open: boolean;
  /** Inside the phone bottom sheet, which already shows the palette title. */
  inSheet?: boolean;
  width: number | string;
  loading: boolean;
  nodeTemplates: NodeTemplate[];
  availableSkills: SkillForBuilder[];
  configuredConnectors: Connector[];
  /** The org's catalogs a page at a time (R30-LAT-FU-1); absent: what is given is all there is. */
  catalogs?: { knowledgeBases: BuilderCatalogPaging; connectors: BuilderCatalogPaging; toolsets: BuilderCatalogPaging };
  /** Asks the server for each catalog's matches of a palette query ('' clears them). */
  onSearchCatalogs?: (query: string) => Promise<void>;
  toolsets: BuilderSidebarToolset[];
  activeToolsetTypeKeys: Set<string>;
  toolsetMergeCheckNodes: ToolsetTypeKeyFlowNode[];
  refreshToolsets: (
    agentKey?: string | null,
    isServiceAccount?: boolean,
    search?: string
  ) => Promise<void>;
  mcpServers: McpMyServerEntry[];
  mcpMergeCheckNodes: McpInstanceIdFlowNode[];
  refreshMcpServers: () => Promise<void>;
  onNotify: (message: string) => void;
  agentKey?: string | null;
  isServiceAccount?: boolean;
  shareWithOrg?: boolean;
  onManageAgentToolsetCredentials?: (toolset: BuilderSidebarToolset) => void;
  /** Viewer without edit: lock models/KB/apps palette (no drag onto canvas). */
  paletteStructureLocked?: boolean;
  /** Message when a palette drag is blocked (depends on SA vs individual viewer). */
  paletteDragBlockedMessage?: string;
  /** SA viewer without edit: lock org toolset credential UI inside Tools. */
  toolsetsOrgCredentialLocked?: boolean;
  /** Web-search provider currently attached to the agent (null if none). */
  webSearchAttached: AgentWebSearchAttachment | null;
  /** A service agent not bound to a service account: collections are not offered, and the group says why. */
  collectionsNeedBinding?: boolean;
  /** Hides the palette, from a button in its own header (as the chat sidebar hides). */
  onHide?: () => void;
}) {
  const {
    open,
    width,
    loading,
    nodeTemplates,
    availableSkills,
    configuredConnectors,
    catalogs,
    onSearchCatalogs,
    toolsets,
    activeToolsetTypeKeys,
    toolsetMergeCheckNodes,
    refreshToolsets,
    mcpServers,
    mcpMergeCheckNodes,
    refreshMcpServers,
    onNotify,
    agentKey = null,
    isServiceAccount = false,
    shareWithOrg = false,
    onManageAgentToolsetCredentials,
    paletteStructureLocked = false,
    paletteDragBlockedMessage = '',
    toolsetsOrgCredentialLocked = false,
    webSearchAttached,
    inSheet = false,
    collectionsNeedBinding = false,
    onHide,
  } = props;
  // Badges for what a run of this agent could not use (CPD-11 U6); a new agent has no key and none.
  const grantable = useGrantable(agentKey);

  const { t } = useTranslation();
  const mcpEnabled = useFeatureFlagsStore(selectMcpEnabled);
  const actionsEnabled = useFeatureFlagsStore(selectActionsEnabled);
  const skillsEnabled = useFeatureFlagsStore(selectSkillsEnabled);
  const onPaletteDragBlocked = useCallback(() => {
    if (paletteDragBlockedMessage) onNotify(paletteDragBlockedMessage);
  }, [paletteDragBlockedMessage, onNotify]);
  const [search, setSearch] = useState('');
  const searching = search.trim() !== '';
  // What the pages read do not hold, the server finds: one search per pause in typing, not per key.
  useEffect(() => {
    if (!onSearchCatalogs) return;
    const query = search.trim();
    const timer = setTimeout(() => void onSearchCatalogs(query), query === '' ? 0 : PALETTE_SEARCH_DEBOUNCE_MS);
    return () => clearTimeout(timer);
  }, [search, onSearchCatalogs]);
  // Sections and the groups inside them start closed, so each level reads as a short list; a search opens every match.
  const { isOpen, toggle: toggleKey, expand } = useSearchAwareExpanded(searching, {
    models: false,
    knowledge: false,
    'knowledge-apps': false,
    'knowledge-collections': false,
    tools: false,
    mcpServers: false,
    skills: false,
  });
  const toggle = (key: string) => toggleKey(key, DEFAULT_KNOWLEDGE_NEST_EXPANDED);
  // After adding a server from the catalog: a search could hide it and the sign-in it needs.
  const revealMcpServers = () => {
    setSearch('');
    expand('mcpServers');
  };
  const isSectionOpen = (key: string) => isOpen(key, DEFAULT_KNOWLEDGE_NEST_EXPANDED);

  // Every section filters by the palette query; a query that names a section or group shows all of it.
  const modelsTitle = t('agentBuilder.aiModels');
  const knowledgeTitle = t('agentBuilder.knowledge');
  const toolsTitle = t('agentBuilder.tools');
  const mcpTitle = t('agentBuilder.mcpServersSection');
  const skillsTitle = t('agentBuilder.skillsSection');
  const appsLabel = t('agentBuilder.groupApps');
  const collectionsLabel = t('agentBuilder.groupCollections');
  const webSearchLabel = t('agentBuilder.webSearch');
  const isAdmin = useUserStore(selectIsAdmin);
  // One load for the web search group and the match check below, so both see the same providers.
  const webSearchConfig = useWebSearchConfig(actionsEnabled);

  const llmTemplates = filterPaletteGroup(
    search,
    [modelsTitle],
    nodeTemplates.filter((tmpl) => tmpl.category === 'llm'),
    (tmpl) => [tmpl.label, tmpl.description, tmpl.defaultConfig?.provider as string, tmpl.defaultConfig?.modelName as string]
  );
  const visibleConnectors = filterPaletteGroup(
    search,
    [knowledgeTitle, appsLabel],
    configuredConnectors,
    (c) => [c.name, c.type, c.appGroup]
  );
  const connectorTypeEntries = Object.entries(groupConnectorInstances(visibleConnectors ?? []));

  const connectorDragData = (inst: Connector): Record<string, string> | null => {
    const tmpl = nodeTemplates.find((n) => n.type === `app-${(inst.name || '').toLowerCase().replace(/\s+/g, '-')}`);
    if (!tmpl) return null;
    return prepareDragData(tmpl, 'connectors', {
      connectorId: inst._key || '',
      connectorType: inst.type || '',
      scope: inst.scope || 'personal',
    });
  };
  /** What adding a knowledge group adds: one card for all of it, or the rows on screen when a search leaves some out. */
  const groupDrag = (type: string, rows: (Record<string, string> | null)[], showsAll: boolean, locked: boolean) => {
    if (locked) return {};
    if (!searching || showsAll) return { dragType: type };
    const shown = rows.filter((row) => row !== null);
    return shown.length > 0 ? { dragType: type, dragData: { [PALETTE_GROUP_ROWS]: JSON.stringify(shown) } } : {};
  };

  const kbGroup = nodeTemplates.find((t) => t.type === 'kb-group');
  const appGroup = nodeTemplates.find((t) => t.type === 'app-group');
  const kbTemplates = nodeTemplates.filter(
    (t) => t.category === 'knowledge' && t.type.startsWith('kb-') && t.type !== 'kb-group'
  );
  const kbIndividuals = filterPaletteGroup(
    search,
    [knowledgeTitle, collectionsLabel],
    kbTemplates,
    (tmpl) => [tmpl.label, tmpl.description]
  );
  const skillTemplates = filterPaletteGroup(
    search,
    [skillsTitle],
    nodeTemplates.filter((t) => t.category === 'skills'),
    (tmpl) => [
      tmpl.label,
      tmpl.description,
      tmpl.defaultConfig?.skillCategory as string,
      tmpl.defaultConfig?.skillName as string,
    ]
  );
  const toolsSearch = matchesPaletteSearch(search, toolsTitle) ? '' : search;
  const mcpSearch = matchesPaletteSearch(search, mcpTitle) ? '' : search;
  const toolsHasMatch =
    toolsets.some((ts) => filterToolsetTools(ts, toolsSearch) !== null) ||
    filterPaletteGroup(
      toolsSearch,
      [webSearchLabel],
      visibleWebSearchProviders(Boolean(isAdmin), webSearchConfig.configuredProviders),
      (meta) => [meta.label, t(meta.descriptionKey)]
    ) !== null;
  const mcpHasMatch = mcpServers.some((entry) => filterMcpServerTools(entry, mcpSearch) !== null);
  // While searching, sections with nothing to show are hidden (loading keeps them as skeletons).
  const showSection = (hasMatch: boolean) => !searching || loading || hasMatch;
  const showModels = showSection(llmTemplates !== null);
  const showKnowledge = showSection(
    (appGroup !== undefined && visibleConnectors !== null) || (kbGroup !== undefined && kbIndividuals !== null)
  );
  const showTools = actionsEnabled && showSection(toolsHasMatch);
  const showMcp = mcpEnabled && showSection(mcpHasMatch);
  const showSkills = skillsEnabled && showSection(skillTemplates !== null);
  // What each closed section holds, so its header says so; nothing while the palette loads.
  const count = (n: number) => (loading ? undefined : n);
  const webSearchCount = visibleWebSearchProviders(Boolean(isAdmin), webSearchConfig.configuredProviders).length;
  const counts = {
    models: count(llmTemplates?.length ?? 0),
    knowledge: count(
      (appGroup ? (visibleConnectors?.length ?? 0) : 0) +
        (kbGroup ? (searching ? (kbIndividuals?.length ?? 0) : (catalogs?.knowledgeBases.total ?? kbIndividuals?.length ?? 0)) : 0)
    ),
    tools: count(toolsets.filter((ts) => filterToolsetTools(ts, toolsSearch) !== null).length + (actionsEnabled ? webSearchCount : 0)),
    mcpServers: count(mcpServers.filter((entry) => filterMcpServerTools(entry, mcpSearch) !== null).length),
    skills: count(skillTemplates?.length ?? 0),
  };
  const nothingMatches = !showModels && !showKnowledge && !showTools && !showMcp && !showSkills;

  const SHOW_MORE_LIMIT = 5;
  const [showAllKbCollectionsState, setShowAllKbCollections] = useState(false);
  const [showAllConnectorsState, setShowAllConnectors] = useState(false);
  // Matches never hide behind "Show more".
  const showAllKbCollections = showAllKbCollectionsState || searching;
  const showAllConnectors = showAllConnectorsState || searching;

  if (!open) return null;

  return (
    <Box
      style={{
        width,
        flexShrink: 0,
        borderRight: inSheet ? undefined : '1px solid var(--olive-3)',
        background: inSheet ? 'transparent' : 'var(--olive-1)',
        display: 'flex',
        flexDirection: 'column',
        minHeight: 0,
        fontFamily: 'Manrope, sans-serif',
      }}
    >
      <Box
        style={{
          flexShrink: 0,
          borderBottom: '1px solid var(--olive-3)',
          background: inSheet ? 'transparent' : 'var(--olive-1)',
        }}
      >
        <Box px="3" pt={inSheet ? '1' : '3'} pb="2" style={{ minWidth: 0 }}>
          {inSheet ? null : (
            <Flex align="center" justify="between" gap="2">
              <Text as="p" size="2" weight="bold" style={{ color: 'var(--olive-12)', lineHeight: '20px' }}>
                {t('agentBuilder.palette')}
              </Text>
              {onHide ? (
                <Tooltip content={t('agentBuilder.hidePalette')} side="right">
                  <IconButton
                    type="button"
                    variant="ghost"
                    color="gray"
                    size="1"
                    className="touch-hit"
                    aria-label={t('agentBuilder.hidePalette')}
                    data-palette-toggle="hide"
                    onClick={onHide}
                    style={{ margin: 0 }}
                  >
                    <MaterialIcon name="left_panel_close" size={16} color="var(--text-secondary)" />
                  </IconButton>
                </Tooltip>
              ) : null}
            </Flex>
          )}
          <Text
            as="p"
            size="1"
            style={{
              color: 'var(--olive-11)',
              lineHeight: '16px',
              whiteSpace: 'normal',
              overflowWrap: 'anywhere',
              wordBreak: 'break-word',
            }}
          >
            {paletteStructureLocked
              ? toolsetsOrgCredentialLocked
                ? t('agentBuilder.paletteViewOnlyServiceAgent')
                : t('agentBuilder.paletteViewerAuthenticateInTools')
              : inSheet
                ? t('agentBuilder.paletteTapHint')
                : t('agentBuilder.paletteDragHint')}
          </Text>
        </Box>
        <Box px="3" pb="3" style={inSheet ? undefined : { background: 'var(--olive-1)' }}>
          <TextField.Root
            placeholder={t('agentBuilder.searchNodes')}
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            disabled={paletteStructureLocked}
            size="2"
            style={{ width: '100%' }}
          >
            <TextField.Slot side="left">
              <MaterialIcon name="search" size={18} color="var(--olive-11)" />
            </TextField.Slot>
          </TextField.Root>
        </Box>
      </Box>

      <ScrollArea style={{ flex: 1, minHeight: 0, minWidth: 0 }} type="hover">
        <Box
          style={{
            padding: CONTENT_PADDING,
            display: 'flex',
            flexDirection: 'column',
            gap: 4,
            overflowX: 'hidden',
            minWidth: 0,
            maxWidth: '100%',
          }}
        >
          {showModels ? (
          <SectionHeader
            title={modelsTitle}
            count={counts.models}
            icon="auto_awesome"
            open={isSectionOpen('models')}
            onToggle={() => toggle('models')}
          />
          ) : null}
          <Fold open={showModels && isSectionOpen('models')}>
            {loading ? (
              <Box className="agent-builder-palette-nest">
                <AgentBuilderPaletteSkeletonList count={5} />
              </Box>
            ) : (
              <Box className="agent-builder-palette-nest">
                {(llmTemplates ?? []).map((t) => {
                  const provider =
                    typeof t.defaultConfig?.provider === 'string' ? t.defaultConfig.provider : '';
                  const llmIconSrc = resolveLlmProviderIconPath(provider || undefined);
                  return (
                    <DraggableRow
                      key={t.type}
                      comfortable
                      data={prepareDragData(t)}
                      disabled={paletteStructureLocked}
                      onBlocked={paletteStructureLocked ? onPaletteDragBlocked : undefined}
                    >
                      <ThemeableAssetIcon
                        {...themeableAssetIconPresets.agentBuilderSidebar}
                        src={llmIconSrc}
                        size={PALETTE_ICON_SIZE}
                        fallbackSrc={AGENT_LLM_FALLBACK_ICON}
                      />
                      <span style={paletteRowLabelStyle}>{t.label}</span>
                    </DraggableRow>
                  );
                })}
              </Box>
            )}
          </Fold>

          {showKnowledge ? (
          <SectionHeader
            title={knowledgeTitle}
            count={counts.knowledge}
            icon="menu_book"
            open={isSectionOpen('knowledge')}
            onToggle={() => toggle('knowledge')}
          />
          ) : null}
          <Fold open={showKnowledge && isSectionOpen('knowledge')}>
            {loading ? (
              <Box className="agent-builder-palette-nest">
                <AgentBuilderPaletteSkeletonList count={7} />
              </Box>
            ) : (
            <Box className="agent-builder-palette-nest">
              {/* Apps group: the whole row adds all connected apps as one node; during a search, the apps it shows */}
              {appGroup && visibleConnectors !== null ? (
                <SidebarCategoryRow
                  groupLabel={appsLabel}
                  groupMaterialIcon="apps"
                  itemCount={visibleConnectors.length}
                  isExpanded={isSectionOpen('knowledge-apps')}
                  onToggle={() => toggle('knowledge-apps')}
                  {...groupDrag(
                    'app-group',
                    visibleConnectors.map(connectorDragData),
                    visibleConnectors.length === configuredConnectors.length && !catalogs?.connectors.hasMore,
                    paletteStructureLocked
                  )}
                >
                  {visibleConnectors.length === 0 ? (
                    <Text size="1" style={{ color: 'var(--olive-11)', padding: '4px 8px' }}>
                      {t('agentBuilder.noConnectors')}
                    </Text>
                  ) : (
                    <>
                    {(showAllConnectors ? connectorTypeEntries : connectorTypeEntries.slice(0, SHOW_MORE_LIMIT)).map(([connectorTypeLabel, { instances, icon }]) => {
                      const expandKey = `knowledge-connector-${connectorTypeLabel}`;
                      const groupConnectorType = instances[0]?.type;

                      const renderInstance = (inst: typeof instances[0], instIdx: number) => {
                        const dragData = connectorDragData(inst);
                        if (!dragData) return null;
                        return (
                          <DraggableRow
                            key={`${connectorTypeLabel}-${instIdx}-${inst._key ?? inst.name ?? 'connector'}`}
                            comfortable
                            data={dragData}
                            disabled={paletteStructureLocked}
                            onBlocked={paletteStructureLocked ? onPaletteDragBlocked : undefined}
                          >
                            <Box style={{ flexShrink: 0, lineHeight: 0 }}>
                              <ConnectorIcon
                                type={inst.type || 'generic'}
                                size={PALETTE_ICON_SIZE}
                              />
                            </Box>
                            <span style={paletteRowLabelStyle}>
                              {inst.name?.trim() || connectorTypeLabel}
                            </span>
                          </DraggableRow>
                        );
                      };

                      // Single instance: show the draggable row directly — no group wrapper or dropdown.
                      if (instances.length === 1) {
                        return (
                          <React.Fragment key={connectorTypeLabel}>
                            {renderInstance(instances[0], 0)}
                          </React.Fragment>
                        );
                      }

                      // Multiple instances: wrap in a collapsible group row.
                      return (
                        <SidebarCategoryRow
                          key={connectorTypeLabel}
                          groupLabel={connectorTypeLabel}
                          groupConnectorType={groupConnectorType}
                          groupIcon={icon || undefined}
                          itemCount={instances.length}
                          isExpanded={isSectionOpen(expandKey)}
                          onToggle={() => toggle(expandKey)}
                        >
                          {instances.map((inst, instIdx) => renderInstance(inst, instIdx))}
                        </SidebarCategoryRow>
                      );
                    })}
                    {!searching && (
                      <PaletteShowMore
                        expanded={showAllConnectors}
                        read={connectorTypeEntries.length}
                        visible={showAllConnectors ? connectorTypeEntries.length : Math.min(connectorTypeEntries.length, SHOW_MORE_LIMIT)}
                        paging={catalogs ? { ...catalogs.connectors, total: null } : undefined}
                        onToggle={setShowAllConnectors}
                      />
                    )}
                    </>
                  )}
                </SidebarCategoryRow>
              ) : null}

              {/* Collections group: the whole row adds all collections as one node; during a search, the ones it shows */}
              {kbGroup && kbIndividuals !== null ? (
                <SidebarCategoryRow
                  groupLabel={collectionsLabel}
                  groupMaterialIcon="folder"
                  itemCount={searching ? kbIndividuals.length : (catalogs?.knowledgeBases.total ?? kbIndividuals.length)}
                  isExpanded={isSectionOpen('knowledge-collections')}
                  onToggle={() => toggle('knowledge-collections')}
                  {...groupDrag(
                    'kb-group',
                    kbIndividuals.map((tmpl) => prepareDragData(tmpl)),
                    kbIndividuals.length === kbTemplates.length && !catalogs?.knowledgeBases.hasMore,
                    paletteStructureLocked || collectionsNeedBinding
                  )}
                >
                  {kbIndividuals.length === 0 ? (
                    <Text size="1" style={{ color: 'var(--olive-11)', padding: '4px 8px' }}>
                      {collectionsNeedBinding
                        ? t('agentBuilder.serviceAgentCollectionsNeedBinding')
                        : t('agentBuilder.noCollections')}
                    </Text>
                  ) : (
                    <>
                    {(showAllKbCollections ? kbIndividuals : kbIndividuals.slice(0, SHOW_MORE_LIMIT)).map((t) => (
                      <DraggableRow
                        key={t.type}
                        comfortable
                        data={prepareDragData(t)}
                        disabled={paletteStructureLocked}
                        onBlocked={paletteStructureLocked ? onPaletteDragBlocked : undefined}
                      >
                        <MaterialIcon
                          name="folder_open"
                          size={PALETTE_ICON_SIZE}
                          color="var(--olive-11)"
                          style={{ flexShrink: 0 }}
                        />
                        <span style={paletteRowLabelStyle}>{t.label}</span>
                      </DraggableRow>
                    ))}
                    {!searching && (
                      <PaletteShowMore
                        expanded={showAllKbCollections}
                        read={kbIndividuals.length}
                        visible={showAllKbCollections ? kbIndividuals.length : Math.min(kbIndividuals.length, SHOW_MORE_LIMIT)}
                        paging={catalogs?.knowledgeBases}
                        onToggle={setShowAllKbCollections}
                      />
                    )}
                    </>
                  )}
                </SidebarCategoryRow>
              ) : null}
            </Box>
            )}
          </Fold>

          {showTools ? (
            <>
              <SectionHeader
                title={toolsTitle}
                count={counts.tools}
                icon="handyman"
                open={isSectionOpen('tools')}
                onToggle={() => toggle('tools')}
              />
              <Fold open={isSectionOpen('tools')}>
                <Box className="agent-builder-palette-nest" style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                  <AgentBuilderToolsetsSection
                    toolsets={toolsets}
                    paging={catalogs ? { ...catalogs.toolsets, total: null } : undefined}
                    search={toolsSearch}
                    loading={loading}
                    refreshToolsets={refreshToolsets}
                    activeToolsetTypeKeys={activeToolsetTypeKeys}
                    toolsetMergeCheckNodes={toolsetMergeCheckNodes}
                    isServiceAccount={isServiceAccount}
                    agentKey={agentKey}
                    onManageAgentToolsetCredentials={onManageAgentToolsetCredentials}
                    onNotify={onNotify}
                    structureLocked={paletteStructureLocked}
                    orgCredentialUiLocked={toolsetsOrgCredentialLocked}
                    onPaletteStructureDragBlocked={onPaletteDragBlocked}
                    webSearchAttached={webSearchAttached}
                    grantable={grantable}
                    webSearchConfig={webSearchConfig}
                    agentShared={isServiceAccount || shareWithOrg}
                  />
                </Box>
              </Fold>
            </>
          ) : null}

          {showMcp ? (
            <>
              <SectionHeader
                title={mcpTitle}
                count={counts.mcpServers}
                icon="hub"
                open={isSectionOpen('mcpServers')}
                onToggle={() => toggle('mcpServers')}
              />
              <Fold open={isSectionOpen('mcpServers')}>
                <Box className="agent-builder-palette-nest" style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                  <AgentBuilderMcpSection
                    mcpServers={mcpServers}
                    search={mcpSearch}
                    loading={loading}
                    refreshMcpServers={refreshMcpServers}
                    mcpMergeCheckNodes={mcpMergeCheckNodes}
                    isServiceAccount={isServiceAccount}
                    agentShared={isServiceAccount || shareWithOrg}
                    isAdmin={Boolean(isAdmin)}
                    agentKey={agentKey}
                    onNotify={onNotify}
                    onServerAdded={revealMcpServers}
                    structureLocked={paletteStructureLocked}
                    onPaletteStructureDragBlocked={onPaletteDragBlocked}
                    grantable={grantable}
                  />
                </Box>
              </Fold>
            </>
          ) : null}

          {showSkills ? (
            <>
              <SectionHeader
                title={skillsTitle}
                count={counts.skills}
                icon="psychology"
                open={isSectionOpen('skills')}
                onToggle={() => toggle('skills')}
              />
              <Fold open={isSectionOpen('skills')}>
                <AgentBuilderSkillsSection
                  availableSkills={availableSkills}
                  skillTemplates={skillTemplates ?? []}
                  loading={loading}
                  structureLocked={paletteStructureLocked}
                  onPaletteStructureDragBlocked={onPaletteDragBlocked}
                  grantable={grantable}
                />
              </Fold>
            </>
          ) : null}

          {nothingMatches ? (
            <Text size="1" role="status" style={{ color: 'var(--olive-11)', padding: '4px 8px' }}>
              {t('message.noResults')}
            </Text>
          ) : null}

          {/* No added server matches, so the MCP section is hidden: the catalog still answers. */}
          {mcpEnabled && searching && !showMcp ? (
            <AgentBuilderMcpDiscovery
              search={mcpSearch}
              mcpServers={mcpServers}
              isAdmin={Boolean(isAdmin)}
              agentShared={isServiceAccount || shareWithOrg}
              refreshMcpServers={refreshMcpServers}
              onNotify={onNotify}
              onServerAdded={revealMcpServers}
            />
          ) : null}
        </Box>
      </ScrollArea>
    </Box>
  );
}

function SectionHeader({
  title,
  icon,
  open,
  onToggle,
  count,
}: {
  title: string;
  icon?: string;
  /** How many items the section holds; shown beside its title. */
  count?: number;
  open: boolean;
  onToggle: () => void;
}) {
  // One button for the whole row, named by its title and saying whether it is open: a chevron button inside a
  // row that was itself a button nested one control in another (axe `nested-interactive`).
  return (
    <Flex asChild align="center" justify="between" gap="2" className="agent-builder-section-header" style={{ width: '100%', minWidth: 0 }}>
      <button type="button" aria-expanded={open} onClick={onToggle}>
        <Flex align="center" gap="2" style={{ minWidth: 0, flex: 1 }}>
          {icon ? <MaterialIcon name={icon} size={18} color="var(--olive-11)" style={{ flexShrink: 0 }} /> : null}
          <span
            style={{
              fontSize: 13,
              fontWeight: 600,
              lineHeight: '20px',
              color: 'var(--olive-12)',
              minWidth: 0,
              whiteSpace: 'normal',
              overflowWrap: 'anywhere',
              wordBreak: 'break-word',
            }}
          >
            {title}
          </span>
        </Flex>
        {count !== undefined ? <span className="agent-builder-section-count">{count}</span> : null}
        <MaterialIcon
          name="expand_more"
          size={18}
          color="var(--olive-11)"
          className="agent-builder-section-chevron"
          style={{ flexShrink: 0 }}
        />
      </button>
    </Flex>
  );
}
