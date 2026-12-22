'use client';

import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Handle, Position, useReactFlow, useStore, useNodeConnections } from '@xyflow/react';
import { Box, Flex, Text, IconButton, Dialog, Button, TextArea, Badge, Switch } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { ConnectorIcon } from '@/app/components/ui';
import { ThemeableAssetIcon, themeableAssetIconPresets } from '@/app/components/ui/themeable-asset-icon';
import type { ReasoningEffort } from '@/chat/types';
import { skillDisplayName } from '@/chat/utils/tool-display';
import { REASONING_EFFORT_OPTIONS } from '@/chat/components/chat-panel/expansion-panels/model-selector/model-selector-panel';
import {
  useFeatureFlagsStore,
  selectActionsEnabled,
  selectAgentHarnessOn,
  selectSkillsEnabled,
} from '@/lib/store/feature-flags-store';
import { McpServerIcon } from '@/app/(main)/workspace/mcp-servers/components';
import type { FlowNodeData } from '../types';
import {
  AGENT_KNOWLEDGE_FALLBACK_ICON,
  AGENT_LLM_FALLBACK_ICON,
  AGENT_TOOLSET_FALLBACK_ICON,
  mcpNodeServer,
  normalizeDisplayName,
  normalizePaletteLabel,
  resolveNodeConnectorType,
  resolveNodeHeaderIconUrl,
  webSearchMaterialIcon,
} from '../display-utils';
import { FLOW_NODE_CARD, FLOW_NODE_PANEL_BG, FLOW_NODE_WELL } from '../flow-theme';
import { AgentRuntimeExtras, AgentRuntimeTailExtras } from '@/config';
import { AgentCodingEngine } from './agent-coding-engine';
import { AgentSchedules } from './agent-schedules';
import { AgentRuntimeGroup } from './agent-runtime-group';
import { Section } from './core-node-section';
import { SubAgentModelsSection } from './sub-agent-models';
import { AgentSafetyChecks } from './agent-safety-checks';
import { AgentEnvironmentSection } from './agent-environment-section';
import { agentEnvironmentOf } from '../../agent-environment';
import { agentGatesOf } from '../../agent-gates';
import { toRoleModels } from '../role-models';
import { useInstructionsDraft } from '../instructions-draft';

type ChipIconKind = 'knowledge' | 'toolset' | 'llm';

const CHIP_ICON_FALLBACK: Record<ChipIconKind, string> = {
  knowledge: AGENT_KNOWLEDGE_FALLBACK_ICON,
  toolset: AGENT_TOOLSET_FALLBACK_ICON,
  llm: AGENT_LLM_FALLBACK_ICON,
};

function CoreHandle({
  type,
  position,
  id,
  nodeDataId,
  offsetStyle,
}: {
  type: 'source' | 'target';
  position: Position;
  id: string;
  nodeDataId: string;
  offsetStyle: React.CSSProperties;
}) {
  const connections = useNodeConnections({ id: nodeDataId, handleType: type, handleId: id });
  const isConnected = connections.length > 0;

  return (
    <Handle
      type={type}
      position={position}
      id={id}
      className="agent-builder-node-handle"
      data-connected={isConnected ? 'true' : 'false'}
      style={{
        top: '50%',
        width: 13,
        height: 13,
        background: FLOW_NODE_PANEL_BG,
        border: '1.5px solid var(--gray-6)',
        boxShadow: `0 0 0 1px ${FLOW_NODE_PANEL_BG}, 0 1px 2px var(--gray-a4)`,
        borderRadius: '50%',
        zIndex: 50,
        ...offsetStyle,
      }}
    />
  );
}

function getModelLabel(cfg: Record<string, unknown> | undefined): string {
  if (!cfg) return '';
  const f = (cfg.modelFriendlyName as string)?.trim();
  if (f) return f;
  return ((cfg.modelName as string) || '').trim();
}

/** Prefer configured instance name so multiple toolsets of the same type stay distinguishable. */
function toolsetConnectionChipLabel(n: FlowNodeData): string {
  const c = (n.config || {}) as Record<string, unknown>;
  const inst = String(c.instanceName ?? '').trim();
  const disp = String(c.displayName ?? '').trim();
  return normalizePaletteLabel(inst || disp || n.label);
}

/** MCP server instances are named at attach time (no logical "type" grouping to fall back to). */
function mcpConnectionChipLabel(n: FlowNodeData): string {
  const c = (n.config || {}) as Record<string, unknown>;
  const disp = String(c.displayName ?? '').trim();
  return normalizeDisplayName(disp || n.label);
}

function mcpChipIcon(n: FlowNodeData): React.ReactNode {
  return <McpServerIcon {...mcpNodeServer(n)} size={14} color="var(--agent-flow-text)" />;
}

/** `config.skillName` is the catalog identity; `label` is only its display form,
 *  kept as the fallback for flows persisted before skillName was stored. */
function skillConnectionChipLabel(n: FlowNodeData): string {
  const c = (n.config || {}) as Record<string, unknown>;
  const name = String(c.skillName ?? '').trim();
  return name ? skillDisplayName(name) : normalizeDisplayName(n.label);
}

type CoreInboundHandle = 'input' | 'llms' | 'knowledge' | 'toolsets' | 'skills' | 'mcpServers';

function inboundHandleForEdge(
  targetHandle: string | null | undefined,
  source: FlowNodeData
): CoreInboundHandle | null {
  const h = targetHandle as CoreInboundHandle | undefined;
  if (
    h === 'input' ||
    h === 'llms' ||
    h === 'knowledge' ||
    h === 'toolsets' ||
    h === 'skills' ||
    h === 'mcpServers'
  ) {
    return h;
  }

  const t = source.type;
  if (t === 'user-input') return 'input';
  if (t.startsWith('llm-')) return 'llms';
  if (
    t.startsWith('toolset-') ||
    t.startsWith('tool-group-') ||
    (t.startsWith('tool-') && !t.startsWith('tool-group-'))
  ) {
    return 'toolsets';
  }
  if (t === 'kb-group' || t.startsWith('kb-') || t === 'app-group' || t.startsWith('app-')) {
    return 'knowledge';
  }
  if (t.startsWith('skill-')) return 'skills';
  if (t.startsWith('mcp-')) return 'mcpServers';
  return null;
}

/** Explicit surface so labels stay visible inside React Flow + nested panels (avoids soft-Badge contrast issues). */
function ConnectionChip({
  label,
  variant = 'default',
  onClick,
  iconSrc,
  iconFallbackSrc = AGENT_KNOWLEDGE_FALLBACK_ICON,
  connectorType,
  icon,
}: {
  label: string;
  variant?: 'default' | 'more';
  /** When set (e.g. overflow chip), the chip is keyboard-activatable and expands/collapses the list. */
  onClick?: () => void;
  /** Connector / collection icon (legacy agent builder parity). */
  iconSrc?: string;
  /** Replacement if the image fails to load (knowledge vs toolsets use different neutrals). */
  iconFallbackSrc?: string;
  /** When set, render `ConnectorIcon` (theme-aware brand SVG handling) instead of `ThemeableAssetIcon`. */
  connectorType?: string | null;
  /** A ready icon (an MCP server's logo), used before `connectorType` and `iconSrc`. */
  icon?: React.ReactNode;
}) {
  const isMore = variant === 'more';
  const surfaceStyle: React.CSSProperties = {
    display: 'inline-flex',
    alignItems: 'center',
    maxWidth: '100%',
    minWidth: 0,
    boxSizing: 'border-box',
    padding: '4px 10px',
    borderRadius: 'var(--radius-full)',
    border: isMore ? '1px dashed var(--gray-8)' : '1px solid var(--gray-7)',
    background: isMore ? 'var(--gray-a3)' : 'var(--gray-a4)',
    boxShadow: isMore ? 'none' : 'inset 0 1px 0 var(--gray-a2)',
    cursor: onClick ? 'pointer' : undefined,
    font: 'inherit',
    color: 'inherit',
  };

  const iconEl =
    variant === 'default' && icon ? (
      icon
    ) : variant === 'default' && connectorType ? (
      <ConnectorIcon type={connectorType} size={14} color="var(--agent-flow-text)" />
    ) : iconSrc && variant === 'default' ? (
      <ThemeableAssetIcon
        {...themeableAssetIconPresets.flowNodeWell}
        src={iconSrc}
        size={14}
        color="var(--agent-flow-text)"
        fallbackSrc={iconFallbackSrc}
      />
    ) : null;

  const text = (
    <Text
      as="span"
      size="1"
      weight="medium"
      style={{
        color: 'var(--agent-flow-text)',
        lineHeight: '18px',
        overflow: 'hidden',
        textOverflow: 'ellipsis',
        whiteSpace: 'nowrap',
        minWidth: 0,
      }}
    >
      {label}
    </Text>
  );

  const body = (
    <Flex align="center" gap="2" style={{ minWidth: 0 }}>
      {iconEl}
      {text}
    </Flex>
  );

  if (onClick) {
    return (
      <button
        type="button"
        className="agent-core-connection-chip"
        title={label}
        aria-label={label}
        onClick={onClick}
        style={surfaceStyle}
      >
        {body}
      </button>
    );
  }

  return (
    <Box className="agent-core-connection-chip" title={label} style={surfaceStyle}>
      {body}
    </Box>
  );
}

const MAX_VISIBLE = { models: 5, knowledge: 5, toolsets: 5, skills: 5, mcpServers: 5, input: 4 } as const;

function ConnectedChips({
  nodes,
  max,
  labelOf,
  chipIconKind,
  iconOf,
}: {
  nodes: FlowNodeData[];
  max: number;
  labelOf: (n: FlowNodeData) => string;
  /** When set, chips show connector/collection icons with the correct error fallback. */
  chipIconKind?: ChipIconKind;
  /** Each chip's own icon, for nodes the kinds above don't cover (MCP servers). */
  iconOf?: (n: FlowNodeData) => React.ReactNode;
}) {
  const { t } = useTranslation();
  const [showAll, setShowAll] = useState(false);
  if (!nodes.length) return null;
  const overflow = nodes.length - max;
  const limit = showAll ? nodes.length : max;
  const shown = nodes.slice(0, limit);
  const iconFallback = chipIconKind ? CHIP_ICON_FALLBACK[chipIconKind] : undefined;
  const iconSrcFor = chipIconKind
    ? (node: FlowNodeData) => resolveNodeHeaderIconUrl(node) ?? CHIP_ICON_FALLBACK[chipIconKind]
    : undefined;
  return (
    <Flex wrap="wrap" gap="2" style={{ alignSelf: 'stretch' }}>
      {shown.map((n) => {
        const material = webSearchMaterialIcon(n);
        return (
        <ConnectionChip
          key={n.id}
          label={labelOf(n)}
          iconSrc={iconSrcFor?.(n)}
          iconFallbackSrc={iconFallback}
          connectorType={resolveNodeConnectorType(n)}
          icon={
            material ? <MaterialIcon name={material} size={14} color="var(--agent-flow-text)" /> : iconOf?.(n)
          }
        />
        );
      })}
      {overflow > 0 ? (
        <ConnectionChip
          variant="more"
          label={
            showAll ? t('agentBuilder.showFewerTools') : t('agentBuilder.moreItems', { count: overflow })
          }
          onClick={() => setShowAll((v) => !v)}
        />
      ) : null}
    </Flex>
  );
}

function clampedTextareaRows(text: string, min: number, max: number): number {
  const lines = text ? text.split('\n').length : 0;
  return Math.max(min, Math.min(max, lines + 1));
}

export function AgentCoreNode({
  data,
  selected,
  readOnly,
}: {
  id?: string;
  data: FlowNodeData;
  selected: boolean;
  readOnly?: boolean;
}) {
  const { t } = useTranslation();
  const { setNodes } = useReactFlow();
  const storeNodes = useStore((s) => s.nodes);
  const storeEdges = useStore((s) => s.edges);
  const skillsEnabled = useFeatureFlagsStore(selectSkillsEnabled);
  const actionsEnabled = useFeatureFlagsStore(selectActionsEnabled);
  // A coding engine, gates and environment came with the agent harness: only where it is on for the org (ADR-OPS-08).
  const harnessOn = useFeatureFlagsStore(selectAgentHarnessOn);

  const [promptOpen, setPromptOpen] = useState(false);
  const [systemPrompt, setSystemPrompt] = useState(
    (data.config?.systemPrompt as string) || t('agentBuilder.defaultSystemPrompt')
  );
  const [instructions, setInstructions] = useState((data.config?.instructions as string) || '');
  const [startMessage, setStartMessage] = useState(
    (data.config?.startMessage as string) || t('agentBuilder.defaultStartMessage')
  );
  const [defaultReasoningEffort, setDefaultReasoningEffort] = useState<ReasoningEffort | null>(
    (data.config?.defaultReasoningEffort as ReasoningEffort | null) ?? null
  );
  const [sendUserContext, setSendUserContext] = useState(
    data.config?.sendUserContext !== false
  );

  const connected = useMemo(() => {
    const incoming = storeEdges.filter((e) => e.target === data.id);
    const map: Record<CoreInboundHandle, FlowNodeData[]> = {
      input: [],
      toolsets: [],
      knowledge: [],
      llms: [],
      skills: [],
      mcpServers: [],
    };
    incoming.forEach((e) => {
      const source = storeNodes.find((n) => n.id === e.source);
      const fd = source?.data as FlowNodeData | undefined;
      if (!fd) return;
      const handle = inboundHandleForEdge(e.targetHandle, fd);
      if (handle) {
        const list = map[handle];
        if (!list.some((x) => x.id === fd.id)) list.push(fd);
      }
    });
    return map;
  }, [data.id, storeEdges, storeNodes]);

  const hasReasoningModel = useMemo(
    () => connected.llms.some((n) => Boolean(n.config?.isReasoning)),
    [connected.llms]
  );

  const savePrompts = useCallback(() => {
    setNodes((nodes) =>
      nodes.map((node) =>
        node.id === data.id
          ? {
              ...node,
              data: {
                ...node.data,
                config: {
                  ...((node.data.config as Record<string, unknown>) || {}),
                  systemPrompt,
                  instructions,
                  startMessage,
                  defaultReasoningEffort,
                  sendUserContext,
                },
              },
            }
          : node
      )
    );
    setPromptOpen(false);
  }, [data.id, defaultReasoningEffort, instructions, sendUserContext, setNodes, startMessage, systemPrompt]);

  const [drafted, setDrafted] = useState(false);
  const openPrompts = () => {
    setDrafted(false);
    setSystemPrompt((data.config?.systemPrompt as string) || t('agentBuilder.defaultSystemPrompt'));
    setInstructions((data.config?.instructions as string) || '');
    setStartMessage((data.config?.startMessage as string) || t('agentBuilder.defaultStartMessage'));
    setDefaultReasoningEffort((data.config?.defaultReasoningEffort as ReasoningEffort | null) ?? null);
    setSendUserContext(data.config?.sendUserContext !== false);
    setPromptOpen(true);
  };

  // `/init` (SLASH2 C4) drafted instructions in a chat: open them here, unsaved, for this agent's editor.
  const openPromptsRef = useRef(openPrompts);
  openPromptsRef.current = openPrompts;
  useEffect(() => {
    // The edit page's own query param; read here, not with useSearchParams, so /agents/new needs no Suspense.
    const agentKey = new URLSearchParams(window.location.search).get('agentKey');
    if (readOnly || !agentKey) return;
    const draft = useInstructionsDraft.getState().take(agentKey);
    if (draft === null) return;
    openPromptsRef.current();
    setInstructions(draft);
    setDrafted(true);
  }, [readOnly]);

  return (
    <>
      <div className="flow-node-card">
      <Box
        className="flow-node-surface"
        style={{
          width: 340,
          boxSizing: 'border-box',
          borderRadius: FLOW_NODE_CARD.radius,
          border: selected ? '1px solid var(--gray-11)' : FLOW_NODE_CARD.borderIdle,
          background: FLOW_NODE_PANEL_BG,
          boxShadow: selected ? FLOW_NODE_CARD.shadowSelected : FLOW_NODE_CARD.shadow,
          overflow: 'visible',
        }}
      >
        <Flex
          align="center"
          justify="between"
          px="3"
          py="2"
          gap="2"
          style={{
            borderBottom: '1px solid var(--agent-flow-node-border)',
            background: 'var(--agent-flow-node-header-bg)',
          }}
        >
          <Flex align="center" gap="2" style={{ minWidth: 0 }}>
            <Box
              style={{
                width: 40,
                height: 40,
                borderRadius: 'var(--radius-2)',
                background: 'var(--gray-a2)',
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'center',
                border: '1px solid var(--gray-6)',
                flexShrink: 0,
                boxShadow: 'inset 0 1px 0 var(--gray-a3)',
              }}
            >
              <MaterialIcon name="auto_awesome" size={22} color="var(--agent-flow-text)" />
            </Box>
            <Flex direction="column" gap="1" style={{ minWidth: 0 }}>
              <Flex align="center" gap="2" wrap="wrap">
                <Text weight="bold" style={{ color: 'var(--agent-flow-text)', lineHeight: '22px', fontSize: 15 }}>
                  {t('agentBuilder.coreNodeTitle')}
                </Text>
                <Badge size="1" variant="soft" color="gray" highContrast>
                  {t('agentBuilder.coreNodeBadge')}
                </Badge>
              </Flex>
              <Text size="1" style={{ color: 'var(--agent-flow-text-muted)', lineHeight: '16px' }}>
                {t('agentBuilder.coreNodeSubtitle')}
              </Text>
            </Flex>
          </Flex>
          {!readOnly ? (
            <IconButton size="2" variant="soft" color="gray" onClick={openPrompts} aria-label={t('agentBuilder.editPrompts')}>
              <MaterialIcon name="edit" size={18} color="var(--agent-flow-text)" />
            </IconButton>
          ) : null}
        </Flex>

        <Box
          p="3"
          style={{
            display: 'flex',
            flexDirection: 'column',
            gap: 10,
            alignItems: 'stretch',
            background: FLOW_NODE_PANEL_BG,
          }}
        >
          <Box style={{ width: '100%', minWidth: 0 }}>
            <Text
              size="1"
              weight="medium"
              style={{ display: 'block', color: 'var(--agent-flow-text-muted)', lineHeight: '16px' }}
            >
              {t('agentBuilder.systemPromptLabel')}
            </Text>
            <Box
              p="2"
              mt="1"
              style={{
                width: '100%',
                boxSizing: 'border-box',
                minHeight: 44,
                maxHeight: 80,
                overflowY: 'auto',
                borderRadius: FLOW_NODE_WELL.radius,
                border: FLOW_NODE_WELL.border,
                background: FLOW_NODE_WELL.background,
              }}
            >
              <Text
                as="p"
                size="1"
                style={{
                  whiteSpace: 'pre-wrap',
                  color: 'var(--agent-flow-text)',
                  lineHeight: 1.5,
                  margin: 0,
                }}
              >
                {(data.config?.systemPrompt as string) || '—'}
              </Text>
            </Box>
          </Box>
          <Box style={{ width: '100%', minWidth: 0 }}>
            <Text
              size="1"
              weight="medium"
              style={{ display: 'block', color: 'var(--agent-flow-text-muted)', lineHeight: '16px' }}
            >
              {t('agentBuilder.startMessageLabel')}
            </Text>
            <Box
              p="2"
              mt="1"
              style={{
                width: '100%',
                boxSizing: 'border-box',
                minHeight: 36,
                maxHeight: 52,
                overflowY: 'auto',
                borderRadius: FLOW_NODE_WELL.radius,
                border: FLOW_NODE_WELL.border,
                background: FLOW_NODE_WELL.background,
              }}
            >
              <Text
                as="p"
                size="1"
                style={{
                  whiteSpace: 'pre-wrap',
                  color: 'var(--agent-flow-text)',
                  lineHeight: 1.5,
                  margin: 0,
                }}
              >
                {(data.config?.startMessage as string) || '—'}
              </Text>
            </Box>
          </Box>

          <AgentRuntimeGroup>
            <Section title={t('agentBuilder.modelSection')} icon="psychology">
              {/* Inside the group the section is inset by its padding and border: the handle still sits on the card edge. */}
              <CoreHandle type="target" position={Position.Left} id="llms" nodeDataId={data.id} offsetStyle={{ left: -17 }} />
              {connected.llms.length ? (
                <ConnectedChips
                  nodes={connected.llms}
                  max={MAX_VISIBLE.models}
                  labelOf={(n) => getModelLabel(n.config) || n.label}
                  chipIconKind="llm"
                />
              ) : (
                <Text size="1" style={{ color: 'var(--agent-flow-text-muted)', fontStyle: 'italic' }}>
                  {t('agentBuilder.usingOrgDefault')}
                </Text>
              )}
            </Section>

            {harnessOn ? (
              <AgentCodingEngine nodeId={data.id} stored={data.config?.engineProfile} readOnly={readOnly} />
            ) : null}
            <AgentRuntimeExtras readOnly={readOnly} />
            <AgentSchedules readOnly={readOnly} />
            <AgentRuntimeTailExtras readOnly={readOnly} />
          </AgentRuntimeGroup>

          {harnessOn && (!readOnly || agentGatesOf(data.config?.gates) !== null) ? (
            <Section title={t('agentBuilder.gates.title')} icon="verified_user">
              <AgentSafetyChecks nodeId={data.id} stored={data.config?.gates} readOnly={readOnly} />
            </Section>
          ) : null}

          {harnessOn && (!readOnly || agentEnvironmentOf(data.config?.environment) !== null) ? (
            <Section title={t('agentBuilder.environment.title')} icon="build">
              <AgentEnvironmentSection nodeId={data.id} stored={data.config?.environment} readOnly={readOnly} />
            </Section>
          ) : null}

          {harnessOn && (!readOnly || Object.keys(toRoleModels(data.config?.roleModels)).length > 0) ? (
            <Section title={t('agentBuilder.subAgentModels.title')} icon="account_tree">
              <SubAgentModelsSection
                nodeId={data.id}
                stored={data.config?.roleModels}
                readOnly={readOnly}
                startsSubAgents={data.config?.maxChildren !== 0}
              />
            </Section>
          ) : null}

          <Section title={t('agentBuilder.knowledge')} icon="library_books">
            <CoreHandle type="target" position={Position.Left} id="knowledge" nodeDataId={data.id} offsetStyle={{ left: -8 }} />
            {connected.knowledge.length ? (
              <ConnectedChips
                nodes={connected.knowledge}
                max={MAX_VISIBLE.knowledge}
                labelOf={(n) =>
                  normalizeDisplayName(
                    (n.config?.kbName as string) || (n.config?.appName as string) || n.label
                  )
                }
                chipIconKind="knowledge"
              />
            ) : (
              <Text size="1" style={{ color: 'var(--agent-flow-text-muted)', fontStyle: 'italic' }}>
                {t('agentBuilder.optional')}
              </Text>
            )}
          </Section>

          {/* Kept visible for saved actions even with the flag off, so their edges still have a handle. */}
          {actionsEnabled || connected.toolsets.length ? (
            <Section title={t('agentBuilder.toolsetsSection')} icon="extension">
              <CoreHandle type="target" position={Position.Left} id="toolsets" nodeDataId={data.id} offsetStyle={{ left: -8 }} />
              {connected.toolsets.length ? (
                <ConnectedChips
                  nodes={connected.toolsets}
                  max={MAX_VISIBLE.toolsets}
                  labelOf={toolsetConnectionChipLabel}
                  chipIconKind="toolset"
                />
              ) : (
                <Text size="1" style={{ color: 'var(--agent-flow-text-muted)', fontStyle: 'italic' }}>
                  {t('agentBuilder.optional')}
                </Text>
              )}
            </Section>
          ) : null}

          {/* Kept visible for saved skills even with the flag off, so their edges still have a handle. */}
          {skillsEnabled || connected.skills.length ? (
            <Section title={t('agentBuilder.skillsSection')} icon="psychology">
              <CoreHandle type="target" position={Position.Left} id="skills" nodeDataId={data.id} offsetStyle={{ left: -8 }} />
              {connected.skills.length ? (
                <ConnectedChips
                  nodes={connected.skills}
                  max={MAX_VISIBLE.skills}
                  labelOf={skillConnectionChipLabel}
                />
              ) : (
                <Text size="1" style={{ color: 'var(--agent-flow-text-muted)', fontStyle: 'italic' }}>
                  {t('agentBuilder.optional')}
                </Text>
              )}
            </Section>
          ) : null}

          <Section title={t('agentBuilder.mcpServersSection')} icon="hub">
            <CoreHandle type="target" position={Position.Left} id="mcpServers" nodeDataId={data.id} offsetStyle={{ left: -8 }} />
            {connected.mcpServers.length ? (
              <ConnectedChips
                nodes={connected.mcpServers}
                max={MAX_VISIBLE.mcpServers}
                labelOf={mcpConnectionChipLabel}
                iconOf={mcpChipIcon}
              />
            ) : (
              <Text size="1" style={{ color: 'var(--agent-flow-text-muted)', fontStyle: 'italic' }}>
                {t('agentBuilder.optional')}
              </Text>
            )}
          </Section>

          <Section title={t('agentBuilder.inputSection')} icon="forum">
            <CoreHandle type="target" position={Position.Left} id="input" nodeDataId={data.id} offsetStyle={{ left: -8 }} />
            {connected.input.length ? (
              <ConnectedChips nodes={connected.input} max={MAX_VISIBLE.input} labelOf={(n) => n.label} />
            ) : (
              <Text size="1" style={{ color: 'var(--agent-flow-text-muted)', fontStyle: 'italic' }}>
                {t('agentBuilder.connectChatInput')}
              </Text>
            )}
          </Section>

          <Section title={t('agentBuilder.responseSection')} icon="reply">
            <CoreHandle type="source" position={Position.Right} id="response" nodeDataId={data.id} offsetStyle={{ right: -8 }} />
            <Flex align="center" gap="2">
              <MaterialIcon name="arrow_forward" size={14} color="var(--agent-flow-text-muted)" />
              <Text size="1" style={{ color: 'var(--agent-flow-text-muted)' }}>
                {t('agentBuilder.toChatOutput')}
              </Text>
            </Flex>
          </Section>
        </Box>
      </Box>
      </div>

      <Dialog.Root open={promptOpen} onOpenChange={setPromptOpen}>
        <Dialog.Content
          style={{
            maxWidth: 860,
            width: '95vw',
            maxHeight: '90vh',
            display: 'flex',
            flexDirection: 'column',
            padding: 0,
            overflow: 'hidden',
          }}
        >
          {/* Fixed header */}
          <Box px="5" pt="5" pb="3" style={{ flexShrink: 0, borderBottom: '1px solid var(--gray-4)' }}>
            <Dialog.Title mb="1">{t('agentBuilder.agentConfigTitle')}</Dialog.Title>
            <Text size="2" color="gray" style={{ display: 'block' }}>
              {t('agentBuilder.agentConfigSubtitle')}
            </Text>
          </Box>

          {/* Scrollable body */}
          <Box
            px="5"
            py="4"
            style={{ overflowY: 'auto', flex: 1, display: 'flex', flexDirection: 'column', gap: 16 }}
          >
            <PromptSection
              title={t('agentBuilder.systemPromptLabel')}
              value={systemPrompt}
              onChange={setSystemPrompt}
              minRows={3}
              maxRows={14}
              lineCountLabel={(n) => t('agentBuilder.lineCount', { count: n })}
              showAllLabel={(n) => t('agentBuilder.showAll', { count: n })}
              showLessLabel={t('agentBuilder.showLess')}
            />
            {drafted ? (
              <Text size="1" color="amber" role="status" data-testid="init-draft-note">
                {t('agentBuilder.initDraftNote')}
              </Text>
            ) : null}
            <PromptSection
              title={t('agentBuilder.instructionsLabel')}
              value={instructions}
              onChange={setInstructions}
              minRows={3}
              maxRows={12}
              lineCountLabel={(n) => t('agentBuilder.lineCount', { count: n })}
              showAllLabel={(n) => t('agentBuilder.showAll', { count: n })}
              showLessLabel={t('agentBuilder.showLess')}
            />
            <PromptSection
              title={t('agentBuilder.startingMessageLabel')}
              value={startMessage}
              onChange={setStartMessage}
              minRows={2}
              maxRows={8}
              lineCountLabel={(n) => t('agentBuilder.lineCount', { count: n })}
              showAllLabel={(n) => t('agentBuilder.showAll', { count: n })}
              showLessLabel={t('agentBuilder.showLess')}
            />
            {hasReasoningModel ? (
              <DefaultReasoningEffortSelector
                value={defaultReasoningEffort}
                onSelect={setDefaultReasoningEffort}
              />
            ) : null}
            <Flex align="start" justify="between" gap="3">
              <Box style={{ minWidth: 0 }}>
                <Text size="2" weight="bold">
                  {t('agentBuilder.sendUserContextLabel')}
                </Text>
                <Text size="1" color="gray" as="p" mt="1">
                  {t('agentBuilder.sendUserContextHint')}
                </Text>
              </Box>
              <Switch
                checked={sendUserContext}
                onCheckedChange={setSendUserContext}
                disabled={readOnly}
                aria-label={t('agentBuilder.sendUserContextLabel')}
              />
            </Flex>
          </Box>

          {/* Fixed footer */}
          <Flex
            gap="2"
            justify="end"
            px="5"
            py="3"
            style={{ borderTop: '1px solid var(--gray-4)', flexShrink: 0 }}
          >
            <Dialog.Close>
              <Button variant="soft" color="gray">
                {t('action.cancel')}
              </Button>
            </Dialog.Close>
            <Button onClick={savePrompts}>{t('action.save')}</Button>
          </Flex>
        </Dialog.Content>
      </Dialog.Root>
    </>
  );
}

function PromptSection({
  title,
  value,
  onChange,
  minRows = 3,
  maxRows = 12,
  lineCountLabel,
  showAllLabel,
  showLessLabel,
}: {
  title: string;
  value: string;
  onChange: (v: string) => void;
  minRows?: number;
  maxRows?: number;
  lineCountLabel?: (count: number) => string;
  showAllLabel?: (count: number) => string;
  showLessLabel?: string;
}) {
  const [expanded, setExpanded] = useState(false);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const lineCount = value ? value.split('\n').length : 0;
  const isOverflowing = lineCount + 1 > maxRows;
  const rows = expanded
    ? Math.max(minRows, lineCount + 1)
    : clampedTextareaRows(value, minRows, maxRows);

  // When collapsing, clear any inline height that the browser set during
  // manual resize so the rows attribute can shrink the textarea back.
  useEffect(() => {
    if (!expanded && textareaRef.current) {
      textareaRef.current.style.height = '';
    }
  }, [expanded]);

  return (
    <Box style={{ flexShrink: 0 }}>
      <Flex align="center" gap="2" mb="1">
        <Text size="2" weight="bold">
          {title}
        </Text>
        {lineCountLabel && lineCount > 0 && (
          <Badge size="1" variant="soft" color="gray">
            {lineCountLabel(lineCount)}
          </Badge>
        )}
      </Flex>
      <TextArea
        ref={textareaRef}
        value={value}
        onChange={(e) => onChange(e.target.value)}
        rows={rows}
        resize="vertical"
        style={{ width: '100%', fontSize: 13, lineHeight: 1.6 }}
      />
      {isOverflowing && showAllLabel && showLessLabel && (
        <button
          type="button"
          aria-expanded={expanded}
          aria-label={expanded ? showLessLabel : showAllLabel(lineCount)}
          onClick={() => setExpanded((v) => !v)}
          style={{
            marginTop: 6,
            background: 'none',
            border: 'none',
            padding: 0,
            cursor: 'pointer',
            color: 'var(--accent-11)',
            fontSize: 12,
            fontWeight: 500,
            display: 'flex',
            alignItems: 'center',
            gap: 4,
          }}
        >
          <MaterialIcon name={expanded ? 'expand_less' : 'expand_more'} size={14} />
          {expanded ? showLessLabel : showAllLabel(lineCount)}
        </button>
      )}
    </Box>
  );
}

/** Agent-level fallback shown only when a connected LLM is reasoning-capable — mirrors the
 * per-request selector in chat/model-selector-panel.tsx so users see a familiar control. */
function DefaultReasoningEffortSelector({
  value,
  onSelect,
}: {
  value: ReasoningEffort | null;
  onSelect: (value: ReasoningEffort | null) => void;
}) {
  const { t } = useTranslation();
  return (
    <Box style={{ flexShrink: 0 }}>
      <Flex align="center" gap="2" mb="1">
        <Text size="2" weight="bold">
          {t('agentBuilder.defaultReasoningEffortLabel')}
        </Text>
      </Flex>
      <Flex align="center" gap="2" wrap="wrap" role="radiogroup" aria-label={t('agentBuilder.defaultReasoningEffortLabel')}>
        {REASONING_EFFORT_OPTIONS.map((option) => {
          const isActive = value === option.value;
          return (
            <Flex
              key={option.value}
              align="center"
              justify="center"
              role="radio"
              aria-checked={isActive}
              tabIndex={0}
              onClick={() => onSelect(isActive ? null : option.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter' || e.key === ' ') {
                  e.preventDefault();
                  onSelect(isActive ? null : option.value);
                }
              }}
              style={{
                padding: '4px 12px',
                borderRadius: 'var(--radius-6)',
                border: isActive ? '1px solid var(--accent-9)' : '1px solid var(--gray-6)',
                backgroundColor: isActive ? 'var(--accent-3)' : 'transparent',
                cursor: 'pointer',
              }}
            >
              <Text
                size="1"
                weight={isActive ? 'medium' : 'regular'}
                style={{ color: isActive ? 'var(--accent-11)' : 'var(--agent-flow-text-muted)' }}
              >
                {t(option.labelKey, option.defaultLabel)}
              </Text>
            </Flex>
          );
        })}
      </Flex>
      <Text size="1" style={{ color: 'var(--agent-flow-text-muted)', display: 'block', marginTop: 4 }}>
        {t('agentBuilder.defaultReasoningEffortHint')}
      </Text>
    </Box>
  );
}
