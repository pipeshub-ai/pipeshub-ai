'use client';

import React, { useCallback, useContext, useMemo } from 'react';
import { useTranslation } from 'react-i18next';
import { useReactFlow } from '@xyflow/react';
import { Box, Flex, Text, Switch } from '@radix-ui/themes';
import { Badge } from '@/app/components/ui/badge';
import { IconButton } from '@/app/components/ui/icon-button';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import type { FlowNodeData } from '../types';
import { mcpNodeServer, normalizeDisplayName } from '../display-utils';
import type { McpFlowTool } from '../sidebar-mcp-utils';
import { AddToolsPopover, FlowNodeNoTools, FlowNodeToolList } from './flow-node-tools';
import { NodeHandles } from './node-handles';
import { FLOW_NODE_CARD, FLOW_NODE_PANEL_BG, getFlowNodeChrome } from '../flow-theme';
import { McpLiveServersContext, mcpLiveView, toolsMissingFromServer } from '../mcp-live-servers';
import { McpStatusBadge } from '../../../workspace/mcp-servers/connection-state';
import { McpServerIcon } from '../../../workspace/mcp-servers/components';
import { McpAgentApprovalsNotice } from '@/config';
import { selectMcpEnabled, useFeatureFlagsStore } from '@/lib/store/feature-flags-store';

/**
 * One attached MCP server instance. With "All tools" on, the agent gets whatever the server
 * offers at chat time, including tools it adds later; otherwise exactly the listed tools.
 * The server's live listing (`McpLiveServersContext`) decides what can be added and flags saved
 * tools it no longer offers; `availableTools`, what discovery returned when the server or its
 * tools were dropped, stands in until that listing arrives or when it couldn't list them.
 */
export function McpFlowNode({
  id,
  data,
  selected,
  readOnly,
  onDelete,
}: {
  id: string;
  data: FlowNodeData;
  selected: boolean;
  readOnly?: boolean;
  onDelete?: (nodeId: string) => void;
}) {
  const { t } = useTranslation();
  const { setNodes } = useReactFlow();
  const mcpEnabled = useFeatureFlagsStore(selectMcpEnabled);
  const chrome = useMemo(() => getFlowNodeChrome(data.type), [data.type]);

  const cfg = (data.config || {}) as Record<string, unknown>;
  const displayName = String(cfg.displayName ?? '').trim() || String(cfg.name ?? '').trim();
  const primaryTitle = normalizeDisplayName(displayName || data.label);
  const allTools = cfg.allTools === true;
  const savedTools = useMemo(() => (cfg.tools as McpFlowTool[]) || [], [cfg.tools]);
  const liveServers = useContext(McpLiveServersContext);
  const live = useMemo(() => mcpLiveView(liveServers, String(cfg.instanceId ?? '')), [liveServers, cfg.instanceId]);
  const liveTools = live.kind === 'live' ? live.tools : null;
  // With "All tools" on, the agent gets what the server offers now, so that is what's shown.
  const tools = allTools && liveTools ? liveTools : savedTools;
  const availableTools = useMemo(() => {
    if (liveTools) return liveTools;
    const avail = (cfg.availableTools as McpFlowTool[]) || [];
    return avail.length > 0 ? avail : savedTools;
  }, [liveTools, cfg.availableTools, savedTools]);
  const missingTools = useMemo(
    () => (allTools ? new Set<string>() : toolsMissingFromServer(savedTools, liveTools)),
    [allTools, savedTools, liveTools]
  );
  const toolsToAdd = useMemo(
    () => (allTools ? [] : availableTools.filter((a) => !tools.some((tool) => tool.name === a.name))),
    [allTools, availableTools, tools]
  );

  const updateConfig = useCallback(
    (update: (config: Record<string, unknown>) => Record<string, unknown>) => {
      setNodes((nodes) =>
        nodes.map((node) =>
          node.id === id
            ? { ...node, data: { ...node.data, config: update((node.data.config || {}) as Record<string, unknown>) } }
            : node
        )
      );
    },
    [id, setNodes]
  );

  const setAllTools = useCallback(
    (on: boolean) => {
      updateConfig((c) => {
        const avail =
          liveTools ??
          (((c.availableTools as McpFlowTool[]) || []).length
            ? (c.availableTools as McpFlowTool[])
            : ((c.tools as McpFlowTool[]) || []));
        return on ? { ...c, allTools: true, tools: avail } : { ...c, allTools: false };
      });
    },
    [updateConfig, liveTools]
  );

  const handleAddTool = useCallback(
    (tool: McpFlowTool) => {
      updateConfig((c) => {
        const cur = (c.tools as McpFlowTool[]) || [];
        return cur.some((existing) => existing.name === tool.name) ? c : { ...c, tools: [...cur, tool] };
      });
    },
    [updateConfig]
  );

  // Taking a tool out of "All tools" leaves the rest selected, explicitly: the ones on show.
  const handleRemoveTool = useCallback(
    (toolName: string) => {
      updateConfig((c) => ({
        ...c,
        allTools: false,
        tools: (c.allTools === true && liveTools ? liveTools : (c.tools as McpFlowTool[]) || []).filter(
          (tool) => tool.name !== toolName
        ),
      }));
    },
    [updateConfig, liveTools]
  );

  return (
    <div className="flow-node-card">
      <Box
        className="flow-node-surface"
        style={{
          width: 340,
          maxWidth: 'min(360px, 92vw)',
          boxSizing: 'border-box',
          borderRadius: FLOW_NODE_CARD.radius,
          border: selected ? '1px solid var(--gray-11)' : FLOW_NODE_CARD.borderIdle,
          background: FLOW_NODE_PANEL_BG,
          boxShadow: selected ? FLOW_NODE_CARD.shadowSelected : FLOW_NODE_CARD.shadow,
          position: 'relative',
          overflow: 'visible',
        }}
        onClick={(e) => e.stopPropagation()}
      >
        <NodeHandles data={data} />

        <Box
          style={{
            borderBottom: '1px solid var(--agent-flow-node-border)',
            background: 'var(--agent-flow-node-header-bg)',
          }}
        >
          <Flex align="center" justify="between" gap="2" px="3" py="2">
            <Flex align="center" gap="2" style={{ minWidth: 0 }}>
              <Flex align="center" justify="center" style={{ flexShrink: 0, lineHeight: 0 }} aria-hidden>
                <McpServerIcon {...mcpNodeServer(data)} size={22} color={chrome.iconColor} />
              </Flex>
              <Flex direction="column" gap="1" style={{ minWidth: 0 }}>
                <Text weight="medium" style={{ color: 'var(--agent-flow-text)', lineHeight: '20px', fontSize: 'var(--font-size-2)' }}>
                  {primaryTitle}
                </Text>
                <Flex align="center" gap="2" wrap="wrap">
                  <Text size="1" style={{ color: 'var(--agent-flow-text-muted)', lineHeight: '16px' }}>
                    {t('agentBuilder.mcpServerNodeSubtitle')}
                  </Text>
                  {live.kind === 'unavailable' ? (
                    <Badge tone="danger">
                      {t('agentBuilder.mcpServerUnavailable')}
                    </Badge>
                  ) : live.kind === 'live' && live.state !== 'ready' ? (
                    <McpStatusBadge state={live.state} />
                  ) : null}
                </Flex>
              </Flex>
            </Flex>
            {!readOnly && onDelete ? (
              <span className="flow-node-delete" style={{ flexShrink: 0 }}>
                <IconButton
                  icon="close"
                  onClick={(e) => {
                    e.stopPropagation();
                    onDelete(id);
                  }}
                  aria-label={t('agentBuilder.removeNodeAriaLabel')}
                />
              </span>
            ) : null}
          </Flex>
        </Box>

        <Box px="3" py="3" style={{ background: FLOW_NODE_PANEL_BG }}>
          {live.kind === 'unavailable' ? (
            <Text as="div" size="1" mb="2" style={{ color: 'var(--red-11)' }}>
              {mcpEnabled ? t('agentBuilder.mcpServerUnavailableHint') : t('slashCommands.builtin.mcp.reason.off')}
            </Text>
          ) : null}
          <Flex align="center" justify="between" gap="2" mb="2">
            <Flex align="center" gap="2">
              <MaterialIcon name="build" size={16} color="var(--agent-flow-text-muted)" />
              <Text size="1" weight="medium" style={{ color: 'var(--agent-flow-text)' }}>
                {t('agentBuilder.toolsLabel')}
              </Text>
              <Badge>{tools.length}</Badge>
            </Flex>
            <Flex align="center" gap="2">
              <Text as="label" size="1" style={{ color: 'var(--agent-flow-text-muted)' }}>
                <Flex align="center" gap="1">
                  <Switch
                    size="1"
                    checked={allTools}
                    disabled={readOnly}
                    onCheckedChange={setAllTools}
                    onClick={(e) => e.stopPropagation()}
                  />
                  {t('agentBuilder.mcpAllTools')}
                </Flex>
              </Text>
              {!readOnly ? (
                <AddToolsPopover
                  tools={toolsToAdd.map((tool) => ({ key: tool.name, name: tool.name, description: tool.description }))}
                  onAdd={(key) => {
                    const tool = toolsToAdd.find((candidate) => candidate.name === key);
                    if (tool) handleAddTool(tool);
                  }}
                />
              ) : null}
            </Flex>
          </Flex>

          {allTools ? (
            <Text as="div" size="1" mb="2" style={{ color: 'var(--agent-flow-text-muted)' }}>
              {t('agentBuilder.mcpAllToolsHint')}
            </Text>
          ) : null}

          {tools.length === 0 ? (
            <FlowNodeNoTools
              title={allTools ? t('agentBuilder.mcpAllToolsNoneYet') : t('agentBuilder.mcpNoToolsSelected')}
              problem={!allTools}
            />
          ) : (
            <FlowNodeToolList
              tools={tools.map((tool) => ({
                key: tool.name,
                name: tool.name,
                description: tool.description,
                mark: missingTools.has(tool.name) ? (
                  <Badge tone="warning" title={t('agentBuilder.mcpToolNotOnServerHint')}>
                    {t('agentBuilder.mcpToolNotOnServer')}
                  </Badge>
                ) : null,
              }))}
              readOnly={readOnly}
              onRemove={handleRemoveTool}
            />
          )}
          <McpAgentApprovalsNotice />
        </Box>
      </Box>
    </div>
  );
}
