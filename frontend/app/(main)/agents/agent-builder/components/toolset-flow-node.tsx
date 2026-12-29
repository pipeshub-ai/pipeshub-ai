'use client';

import React, { useCallback, useMemo } from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Flex, Text } from '@radix-ui/themes';
import { Badge } from '@/app/components/ui/badge';
import { IconButton } from '@/app/components/ui/icon-button';
import { useReactFlow } from '@xyflow/react';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { ConnectorIcon } from '@/app/components/ui';
import type { FlowNodeData } from '../types';
import { AGENT_TOOLSET_FALLBACK_ICON, normalizePaletteLabel, resolveNodeConnectorType } from '../display-utils';
import { ThemeableAssetIcon, themeableAssetIconPresets } from '@/app/components/ui/themeable-asset-icon';
import { AddToolsPopover, FlowNodeNoTools, FlowNodeToolList } from './flow-node-tools';
import { NodeHandles } from './node-handles';
import { FLOW_NODE_CARD, FLOW_NODE_PANEL_BG, getFlowNodeChrome } from '../flow-theme';

export type ToolsetFlowTool = {
  name: string;
  fullName: string;
  description?: string;
  toolsetName?: string;
};

function toolKey(t: ToolsetFlowTool): string {
  return t.fullName || t.name;
}

function mergeToolsUnique(a: ToolsetFlowTool[], b: ToolsetFlowTool[]): ToolsetFlowTool[] {
  const map = new Map<string, ToolsetFlowTool>();
  [...a, ...b].forEach((t) => {
    const k = toolKey(t);
    if (k) map.set(k, t);
  });
  return Array.from(map.values());
}

export function ToolsetFlowNode({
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
  const chrome = useMemo(() => getFlowNodeChrome(data.type), [data.type]);

  const cfg = (data.config || {}) as Record<string, unknown>;
  const instanceName = String(cfg.instanceName ?? '').trim();
  const productLabel = String(cfg.displayName ?? '').trim() || String(cfg.toolsetName ?? '').trim();
  // Names people typed (an instance, an API action) keep their casing; slugs are title-cased.
  const primaryTitle = normalizePaletteLabel(instanceName || productLabel || data.label);
  const productLine = productLabel ? normalizePaletteLabel(productLabel) : '';
  const secondarySubtitle =
    instanceName && productLine && primaryTitle !== productLine
      ? productLine
      : t('agentBuilder.toolsetNodeSubtitle');

  const tools = (cfg.tools as ToolsetFlowTool[]) || [];
  const availableTools = useMemo(() => {
    const c = (data.config || {}) as Record<string, unknown>;
    const tList = (c.tools as ToolsetFlowTool[]) || [];
    const avail = (c.availableTools as ToolsetFlowTool[]) || [];
    return avail.length > 0 ? avail : tList;
  }, [data.config]);

  const toolsToAdd = useMemo(
    () => availableTools.filter((a) => !tools.some((t) => toolKey(t) === toolKey(a))),
    [availableTools, tools]
  );

  const isIconUrl = (icon: string | undefined) =>
    Boolean(icon && (icon.startsWith('/') || icon.startsWith('http')));

  const handleAddTool = useCallback(
    (tool: ToolsetFlowTool) => {
      setNodes((nodes) =>
        nodes.map((node) => {
          if (node.id !== id) return node;
          const c = (node.data.config || {}) as Record<string, unknown>;
          const cur = (c.tools as ToolsetFlowTool[]) || [];
          const sel = (c.selectedTools as string[]) || [];
          const key = tool.name;
          if (cur.some((t) => toolKey(t) === toolKey(tool))) return node;
          return {
            ...node,
            data: {
              ...node.data,
              config: {
                ...c,
                tools: [...cur, tool],
                selectedTools: sel.includes(key) ? sel : [...sel, key],
                availableTools: mergeToolsUnique((c.availableTools as ToolsetFlowTool[]) || [], [tool]),
              },
            },
          };
        })
      );
    },
    [id, setNodes]
  );

  const handleRemoveTool = useCallback(
    (toolName: string) => {
      setNodes((nodes) =>
        nodes.map((node) => {
          if (node.id !== id) return node;
          const c = (node.data.config || {}) as Record<string, unknown>;
          const cur = (c.tools as ToolsetFlowTool[]) || [];
          const sel = (c.selectedTools as string[]) || [];
          return {
            ...node,
            data: {
              ...node.data,
              config: {
                ...c,
                tools: cur.filter((t) => t.name !== toolName),
                selectedTools: sel.filter((s) => s !== toolName),
              },
            },
          };
        })
      );
    },
    [id, setNodes]
  );

  const icon = (data.icon as string) || (cfg.iconPath as string) || 'extension';
  const headerConnectorType = resolveNodeConnectorType(data);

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
              {headerConnectorType ? (
                <ConnectorIcon type={headerConnectorType} size={22} color={chrome.iconColor} />
              ) : isIconUrl(icon) ? (
                <ThemeableAssetIcon
                  {...themeableAssetIconPresets.flowNodeHeader}
                  src={icon}
                  size={22}
                  color={chrome.iconColor}
                  fallbackSrc={AGENT_TOOLSET_FALLBACK_ICON}
                />
              ) : (
                <MaterialIcon name={icon} size={22} color={chrome.iconColor} />
              )}
            </Flex>
            <Flex direction="column" gap="1" style={{ minWidth: 0 }}>
              <Text
                weight="medium"
                style={{ color: 'var(--agent-flow-text)', lineHeight: '20px', fontSize: 'var(--font-size-2)' }}
              >
                {primaryTitle}
              </Text>
              <Text size="1" style={{ color: 'var(--agent-flow-text-muted)', lineHeight: '16px' }}>
                {secondarySubtitle}
              </Text>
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
        <Flex align="center" justify="between" gap="2" mb="2">
          <Flex align="center" gap="2">
            <MaterialIcon name="build" size={16} color="var(--agent-flow-text-muted)" />
            <Text size="1" weight="medium" style={{ color: 'var(--agent-flow-text)' }}>
              {t('agentBuilder.toolsLabel')}
            </Text>
            <Badge>{tools.length}</Badge>
          </Flex>
          {!readOnly ? (
            <AddToolsPopover
              tools={toolsToAdd.map((tool) => ({ key: toolKey(tool), name: tool.name, description: tool.description }))}
              onAdd={(key) => {
                const tool = toolsToAdd.find((candidate) => toolKey(candidate) === key);
                if (tool) handleAddTool(tool);
              }}
            />
          ) : null}
        </Flex>

        {tools.length === 0 ? (
          <FlowNodeNoTools
            title={t('agentBuilder.noToolsSelected')}
            hint={!readOnly && toolsToAdd.length > 0 ? t('agentBuilder.addToolsHint') : undefined}
          />
        ) : (
          <FlowNodeToolList
            tools={tools.map((tool) => ({ key: toolKey(tool), name: tool.name, description: tool.description }))}
            readOnly={readOnly}
            onRemove={handleRemoveTool}
          />
        )}
      </Box>
    </Box>
    </div>
  );
}
