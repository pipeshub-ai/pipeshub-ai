'use client';

import React, { useCallback, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Text } from '@radix-ui/themes';
import type { McpMyServerEntry } from '../../../workspace/mcp-servers/types';
import { isPersonalMcpInstance } from '../../../workspace/mcp-servers/types';
import {
  buildMcpServerDragPayload,
  buildMcpToolDragPayload,
  collectActiveMcpTypeIdsFromNodes,
  getMcpSidebarStatus,
  isAttachableMcpTool,
  isMcpAttachConflict,
} from '../sidebar-mcp-utils';
import { selectInstanceToolIds, useToolIdentityStore } from '@/app/(main)/toolsets/api/tool-identity';
import type { McpInstanceIdFlowNode } from '../sidebar-mcp-utils';
import { filterMcpServerTools } from '../sidebar-utils';
import { useSearchAwareExpanded } from '../sidebar-expand-utils';
import { SidebarCategoryRow } from './sidebar-category-row';
import { CapabilityBadge, type Grantable } from './capability-badge';
import { SidebarToolDragRow } from './sidebar-draggable-row';
import { AgentBuilderPaletteSkeletonList } from './agent-builder-palette-skeleton';
import { McpCredentialsDialog } from './agent-mcp-credentials-dialog';
import { AgentBuilderMcpDiscovery } from './sidebar-mcp-discovery';
import { isMcpOAuthSuccessMessageType } from '../../../workspace/mcp-servers/oauth/mcp-oauth-window-messages';

export function AgentBuilderMcpSection(props: {
  mcpServers: McpMyServerEntry[];
  /** Palette search query: matches server names/descriptions and their tools. */
  search?: string;
  loading: boolean;
  refreshMcpServers: () => Promise<void>;
  mcpMergeCheckNodes: McpInstanceIdFlowNode[];
  agentKey?: string | null;
  isServiceAccount?: boolean;
  /** Shared with the org (or a service account): only org servers can be attached. */
  agentShared?: boolean;
  /** Admins add org servers from the catalog; everyone else adds their own. */
  isAdmin?: boolean;
  onNotify: (message: string) => void;
  /** A server was added from the catalog: the palette should show it. */
  onServerAdded?: () => void;
  /** Viewer without edit: block MCP drags onto the canvas. */
  structureLocked?: boolean;
  onPaletteStructureDragBlocked?: () => void;
  /** What a run of this (saved) agent could use, by installation id; null: no badges. */
  grantable?: Grantable | null;
}) {
  const {
    mcpServers,
    search = '',
    loading,
    refreshMcpServers,
    mcpMergeCheckNodes,
    agentKey = null,
    isServiceAccount = false,
    agentShared = false,
    isAdmin = false,
    onNotify,
    onServerAdded,
    structureLocked = false,
    onPaletteStructureDragBlocked,
    grantable = null,
  } = props;

  const { t } = useTranslation();
  const instanceScoped = useToolIdentityStore(selectInstanceToolIds);
  const { isOpen, toggle } = useSearchAwareExpanded(search.trim() !== '');
  const [credentialsDialogInstance, setCredentialsDialogInstance] = useState<McpMyServerEntry | null>(
    null
  );

  const activeTypeIds = collectActiveMcpTypeIdsFromNodes(mcpMergeCheckNodes);

  const notifyStructureDragBlocked = useCallback(() => {
    if (onPaletteStructureDragBlocked) onPaletteStructureDragBlocked();
    else onNotify(t('agentBuilder.viewerPaletteDragBlocked'));
  }, [onPaletteStructureDragBlocked, onNotify, t]);

  const notifyUnauthenticated = useCallback(
    (entry: McpMyServerEntry) => {
      onNotify(
        t('agentBuilder.toolsetNotReadyNotify', {
          name: entry.name,
          reason: t('agentBuilder.notAuthenticatedReason'),
        })
      );
    },
    [onNotify, t]
  );

  const notifyDuplicate = useCallback(
    (entry: McpMyServerEntry) => {
      onNotify(t('agentBuilder.mcpServerAlreadyAttachedNotify', { name: entry.name }));
    },
    [onNotify, t]
  );

  const notifyPersonalOnSharedAgent = useCallback(
    (entry: McpMyServerEntry) => {
      onNotify(t('agentBuilder.mcpPersonalOnSharedAgentNotify', { name: entry.name }));
    },
    [onNotify, t]
  );

  useEffect(() => {
    const onOAuthMessage = (event: MessageEvent) => {
      if (typeof window !== 'undefined' && event.origin !== window.location.origin) return;
      if (!isMcpOAuthSuccessMessageType(event.data?.type)) return;
      void refreshMcpServers();
    };
    window.addEventListener('message', onOAuthMessage);
    return () => window.removeEventListener('message', onOAuthMessage);
  }, [refreshMcpServers]);

  if (loading) {
    return <AgentBuilderPaletteSkeletonList count={3} />;
  }

  // The catalog is offered here, so a missing server is never a dead end.
  const discovery = (
    <AgentBuilderMcpDiscovery
      search={search}
      mcpServers={mcpServers}
      isAdmin={isAdmin}
      agentShared={agentShared}
      refreshMcpServers={refreshMcpServers}
      onNotify={onNotify}
      onServerAdded={onServerAdded}
    />
  );

  if (mcpServers.length === 0) {
    return (
      <Box>
        <Text as="p" size="1" style={{ color: 'var(--slate-11)', padding: '4px 8px' }}>
          {t('workspace.mcpServers.discover.emptyBuilder')}
        </Text>
        {discovery}
      </Box>
    );
  }

  const noneMatch = search.trim() !== '' && mcpServers.every((entry) => filterMcpServerTools(entry, search) === null);

  return (
    <Box>
      {mcpServers.map((entry) => {
        const shownTools = filterMcpServerTools(entry, search);
        if (shownTools === null) return null;
        const key = `mcp-row-${entry._id}`;
        const isExpanded = isOpen(key, false);
        const status = getMcpSidebarStatus(entry);
        const isPersonal = isPersonalMcpInstance(entry);
        const personalBlocked = isPersonal && agentShared;
        // Dropping the same instance again merges into its node; only another instance of
        // the same type is refused (none, once tool ids are instance-scoped).
        const isTypeConflict = isMcpAttachConflict(activeTypeIds, entry._id, entry.typeId, instanceScoped);
        const dragBlocked = structureLocked || !entry.isAuthenticated || isTypeConflict || personalBlocked;
        const dragPayload = buildMcpServerDragPayload(entry);
        const dragType = dragBlocked ? undefined : dragPayload['application/reactflow'];

        const onDragAttempt = structureLocked
          ? notifyStructureDragBlocked
          : personalBlocked
            ? () => notifyPersonalOnSharedAgent(entry)
            : isTypeConflict
              ? () => notifyDuplicate(entry)
              : !entry.isAuthenticated
                ? () => notifyUnauthenticated(entry)
                : undefined;

        const showConfigureIcon = entry.authMode !== 'none' && !entry.useAdminAuth;

        return (
          <SidebarCategoryRow
            key={entry._id}
            groupLabel={entry.name}
            groupMaterialIcon={isPersonal ? 'person' : entry.isCustom ? 'dns' : 'hub'}
            itemCount={shownTools.length}
            isExpanded={isExpanded}
            onToggle={() => toggle(key, false)}
            dragType={dragType}
            dragData={dragBlocked ? undefined : dragPayload}
            onDragAttempt={onDragAttempt}
            showConfigureIcon={showConfigureIcon}
            onConfigureClick={
              showConfigureIcon && !structureLocked ? () => setCredentialsDialogInstance(entry) : undefined
            }
            configureTooltip={
              isServiceAccount
                ? entry.isAuthenticated
                  ? t('agentBuilder.manageAgentMcpCredentialsTooltip')
                  : t('agentBuilder.setAgentMcpCredentialsTooltip')
                : entry.isAuthenticated
                  ? t('agentBuilder.configureMcpTooltip')
                  : t('agentBuilder.authenticateMcpTooltip')
            }
            configureUseKeyIcon={isServiceAccount}
            configureIconColor="var(--slate-11)"
            toolsetStatus={status}
            badge={grantable === null ? null : <CapabilityBadge item={grantable.get(entry._id)} />}
          >
            {shownTools.length === 0 ? (
              <Text size="1" style={{ color: 'var(--slate-11)', fontStyle: 'italic', padding: '4px 8px' }}>
                {t('agentBuilder.noToolsSelected')}
              </Text>
            ) : (
              shownTools.map((tool) => (
                <SidebarToolDragRow
                  key={tool.namespacedName || tool.name}
                  name={tool.name}
                  description={tool.description}
                  data={buildMcpToolDragPayload(entry, tool)}
                  disabled={dragBlocked || !isAttachableMcpTool(tool)}
                  onBlocked={dragBlocked ? onDragAttempt : undefined}
                  attrs={{ 'data-mcp-tool': tool.name }}
                  note={
                    tool.approval && tool.approval.status !== 'approved' ? (
                      <Text as="span" size="1" style={{ display: 'block', color: 'var(--amber-11)' }}>
                        {t(`agentBuilder.mcpToolApproval.${tool.approval.status}`)}
                      </Text>
                    ) : null
                  }
                />
              ))
            )}
          </SidebarCategoryRow>
        );
      })}

      {noneMatch && (
        <Text as="p" size="1" style={{ color: 'var(--slate-11)', padding: '4px 8px' }}>
          {t('workspace.mcpServers.discover.noAddedMatch')}
        </Text>
      )}
      {discovery}

      {credentialsDialogInstance ? (
        <McpCredentialsDialog
          instance={credentialsDialogInstance}
          agentKey={isServiceAccount ? agentKey : null}
          onClose={() => setCredentialsDialogInstance(null)}
          onSuccess={refreshMcpServers}
          onNotify={onNotify}
        />
      ) : null}
    </Box>
  );
}
