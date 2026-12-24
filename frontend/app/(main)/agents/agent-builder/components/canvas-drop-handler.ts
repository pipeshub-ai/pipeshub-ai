import type { Edge, Node } from '@xyflow/react';
import type { TFunction } from 'i18next';
import type { Connector } from '@/app/(main)/workspace/connectors/types';
import type { FlowNodeData, NodeTemplate } from '../types';
import { normalizeDisplayName, normalizePaletteLabel } from '../display-utils';
import {
  collectActiveToolsetTypeKeysFromNodes,
  findMergeTargetToolsetNode,
  isToolsetTypeConflict,
} from '../sidebar-toolset-utils';
import { useToolIdentityStore } from '@/app/(main)/toolsets/api/tool-identity';
import { NODE_TYPES_WITHOUT_INPUT_HANDLES } from './node-constants';
import {
  collectActiveMcpTypeIdsFromNodes,
  isMcpAttachConflict,
  mergeMcpDropIntoConfig,
  type McpFlowTool,
} from '../sidebar-mcp-utils';
import { applyAutoConnectToEdges } from '../connection-rules';
import { resolvePremiumDropPosition } from '../drop-position';
import { PALETTE_GROUP_ROWS } from '../sidebar-utils';

type SetNodes = React.Dispatch<React.SetStateAction<Node<FlowNodeData>[]>>;
type SetEdges = React.Dispatch<React.SetStateAction<Edge[]>>;

function parseJson<T>(raw: string, fallback: T): T {
  try {
    return JSON.parse(raw) as T;
  } catch {
    return fallback;
  }
}

type NormalizedSidebarTool = {
  name: string;
  fullName: string;
  description: string;
  toolsetName: string;
};

function mergeToolsByKey(a: NormalizedSidebarTool[], b: NormalizedSidebarTool[]): NormalizedSidebarTool[] {
  const map = new Map<string, NormalizedSidebarTool>();
  [...a, ...b].forEach((tool) => {
    const k = tool.fullName || tool.name;
    if (k) map.set(k, tool);
  });
  return Array.from(map.values());
}

/** @see findMergeTargetToolsetNode — same merge target as sidebar single-tool drag gate. */
function findExistingToolsetNodeForMerge(
  nodes: Node<FlowNodeData>[],
  toolsetName: string,
  instanceIdRaw: string | undefined
): Node<FlowNodeData> | undefined {
  return findMergeTargetToolsetNode(nodes, toolsetName, instanceIdRaw) as Node<FlowNodeData> | undefined;
}

/** If the canvas already has this toolset type (and may hold only one), notify and return true (caller should return). */
function rejectIfDuplicateToolsetType(
  nodes: Node<FlowNodeData>[],
  toolsetName: string,
  instanceId: string | undefined,
  fallbackName: string,
  t: TFunction,
  onError?: (message: string) => void
): boolean {
  const instanceScoped = useToolIdentityStore.getState().instanceToolIds;
  if (isToolsetTypeConflict(collectActiveToolsetTypeKeysFromNodes(nodes), toolsetName, instanceId, instanceScoped)) {
    onError?.(
      t('agentBuilder.toolsetDuplicateNotify', {
        name: normalizePaletteLabel(toolsetName || fallbackName || ''),
      })
    );
    return true;
  }
  return false;
}

type DropContext = {
  /** Drop point in flow coordinates (from `screenToFlowPosition`). */
  flowPointer: { x: number; y: number };
  nodes: Node<FlowNodeData>[];
  setNodes: SetNodes;
  setEdges: SetEdges;
  nodeTemplates: NodeTemplate[];
  configuredConnectors: Connector[];
  activeAgentConnectors: Connector[];
  readOnly: boolean;
  t: TFunction;
  onError?: (message: string) => void;
  /** Set while the agent's MCP servers couldn't be read: a save leaves them out, so an MCP
   * server dropped now would be lost without a word. */
  mcpDropBlockedMessage?: string;
};

/** The part of a drop event the handler reads, so a tap can stand in for a drag. */
type DropEventLike = { preventDefault: () => void; dataTransfer: { getData: (key: string) => string } };

/** Adds each row as its own "+" would. One that is on the canvas already is passed over, and said only when nothing was added. */
function dropPaletteRows(rows: Record<string, string>[], ctx: DropContext): void {
  let nodes = ctx.nodes;
  const refusals: string[] = [];
  for (const row of rows) {
    handleFlowCanvasDrop(
      { preventDefault: () => {}, dataTransfer: buildTapDropPayload(row) },
      {
        ...ctx,
        nodes,
        setNodes: (u) => {
          nodes = typeof u === 'function' ? u(nodes) : u;
          ctx.setNodes(u);
        },
        onError: (message) => refusals.push(message),
      }
    );
  }
  if (nodes === ctx.nodes && refusals.length > 0) ctx.onError?.(refusals[0]);
}

/** Call from onDrop with event + deps */
export function handleFlowCanvasDrop(
  event: DropEventLike,
  ctx: DropContext
): void {
  if (ctx.readOnly) return;
  event.preventDefault();

  // Not a group card with fewer entries: the builder fills a group card up with the whole list.
  const groupRows = event.dataTransfer.getData(PALETTE_GROUP_ROWS);
  if (groupRows) {
    dropPaletteRows(parseJson<Record<string, string>[]>(groupRows, []), ctx);
    return;
  }

  const type = event.dataTransfer.getData('application/reactflow');
  const connectorId = event.dataTransfer.getData('connectorId');
  const connectorType = event.dataTransfer.getData('connectorType');
  const connectorScope = event.dataTransfer.getData('scope');
  const toolAppName = event.dataTransfer.getData('toolAppName');
  const connectorName = event.dataTransfer.getData('connectorName');
  const connectorIconPath = event.dataTransfer.getData('connectorIconPath');
  const allToolsStr = event.dataTransfer.getData('allTools');
  const toolCount = event.dataTransfer.getData('toolCount');

  const toolsetInstanceId = event.dataTransfer.getData('instanceId');
  const toolsetInstanceName = event.dataTransfer.getData('instanceName');
  const toolsetName = event.dataTransfer.getData('toolsetName');
  let toolsetDisplayName = event.dataTransfer.getData('displayName');
  if (toolsetDisplayName?.includes(' - ')) {
    toolsetDisplayName = toolsetDisplayName.split(' - ')[0].trim();
  }
  const toolsetIconPath = event.dataTransfer.getData('iconPath');
  const toolsetCategory = event.dataTransfer.getData('category');
  const toolsetType = event.dataTransfer.getData('type');
  const toolFullName = event.dataTransfer.getData('fullName');
  const toolName = event.dataTransfer.getData('toolName');
  const toolDescription = event.dataTransfer.getData('description');
  const isToolsetConfigured = event.dataTransfer.getData('isConfigured') === 'true';
  const isToolsetAuthenticated = event.dataTransfer.getData('isAuthenticated') === 'true';

  const {
    flowPointer,
    nodes,
    setNodes,
    setEdges,
    nodeTemplates,
    configuredConnectors,
    activeAgentConnectors,
    onError,
    t,
  } = ctx;

  const place = (plannedType: string) => resolvePremiumDropPosition(flowPointer, plannedType, nodes);

  const appendNodeWithAutoConnect = (newNode: Node<FlowNodeData>) => {
    setNodes((nds) => [...nds, newNode]);
    setEdges((eds) => applyAutoConnectToEdges(newNode, [...nodes, newNode], eds));
  };

  const normalizeTool = (toolset: string, row: Record<string, unknown>) => ({
    name: (row.toolName as string) || (row.name as string) || '',
    fullName:
      (row.fullName as string) ||
      `${toolset}.${(row.toolName as string) || (row.name as string) || ''}`,
    description: (row.description as string) || '',
    toolsetName: toolset,
  });

  if (type.startsWith('toolset-') || toolsetType === 'toolset') {
    if (!isToolsetConfigured || !isToolsetAuthenticated) {
      onError?.(
        t('agentBuilder.toolsetNotReadyNotify', {
          name: toolsetDisplayName || toolsetName,
          reason: !isToolsetConfigured
            ? t('agentBuilder.notConfiguredReason')
            : t('agentBuilder.notAuthenticatedReason'),
        })
      );
      return;
    }
    if (!allToolsStr) {
      onError?.(t('agentBuilder.dropNoToolsInToolset'));
      return;
    }
    const allTools = parseJson<Record<string, unknown>[]>(allToolsStr, []);
    const selectedToolsStr = event.dataTransfer.getData('selectedTools');
    const selectedTools = selectedToolsStr
      ? parseJson<string[]>(selectedToolsStr, [])
      : allTools.map((t) => (t.toolName as string) || (t.name as string) || '');
    const normalizedTools = allTools.map((t) => normalizeTool(toolsetName, t));

    const existingToolsetNode = findExistingToolsetNodeForMerge(nodes, toolsetName, toolsetInstanceId);

    if (existingToolsetNode) {
      const existingTools = (existingToolsetNode.data.config?.tools as typeof normalizedTools) || [];
      const existingAvail =
        (existingToolsetNode.data.config?.availableTools as typeof normalizedTools) || existingTools;
      const mergedAvail = mergeToolsByKey(existingAvail, normalizedTools);
      const existingNames = new Set(existingTools.map((t) => t.fullName || t.name));
      // Only what the drop selects, as for a new node: on a service account agent that leaves out the tools that
      // list people, which are added one at a time.
      const dropped = new Set(selectedTools);
      const newTools = normalizedTools.filter(
        (t) => dropped.has(t.name) && !existingNames.has(t.fullName) && !existingNames.has(t.name)
      );
      if (newTools.length > 0) {
        ctx.setNodes((nds) =>
          nds.map((node) =>
            node.id === existingToolsetNode!.id
              ? {
                  ...node,
                  data: {
                    ...node.data,
                    config: {
                      ...node.data.config,
                      tools: [...existingTools, ...newTools],
                      selectedTools: [
                        ...((node.data.config?.selectedTools as string[]) || []),
                        ...newTools.map((t) => t.name),
                      ],
                      availableTools: mergedAvail,
                    },
                  },
                }
              : node
          )
        );
      } else {
        ctx.setNodes((nds) =>
          nds.map((node) =>
            node.id === existingToolsetNode!.id
              ? {
                  ...node,
                  data: {
                    ...node.data,
                    config: {
                      ...node.data.config,
                      availableTools: mergedAvail,
                    },
                  },
                }
              : node
          )
        );
      }
      return;
    }

    if (rejectIfDuplicateToolsetType(nodes, toolsetName, toolsetInstanceId, toolsetDisplayName || '', t, onError)) return;

    const resolvedSelectedNames =
      selectedTools.length > 0
        ? selectedTools.map((sel) => {
            const tool = normalizedTools.find((nt) => nt.name === sel);
            return tool ? tool.name : sel;
          })
        : normalizedTools.map((t) => t.name);
    const toolsOnNode = normalizedTools.filter((t) => resolvedSelectedNames.includes(t.name));
    const toolsForNewNode = toolsOnNode.length > 0 ? toolsOnNode : normalizedTools;

    const tsType = `toolset-${toolsetName}`;
    const tsNodeId = `${tsType}-${Date.now()}`;
    const instanceLabel =
      (toolsetInstanceName && String(toolsetInstanceName).trim()) ||
      toolsetDisplayName ||
      toolsetName;
    const newNode: Node<FlowNodeData> = {
      id: tsNodeId,
      type: 'flowNode',
      position: place(tsType),
      data: {
        id: tsNodeId,
        type: tsType,
        label: normalizeDisplayName(instanceLabel),
        description: t('agentBuilder.toolsetNodeDescriptionTools', {
          name: toolsetDisplayName || toolsetName,
          count: (() => {
            const n = parseInt(String(toolCount || '').trim(), 10);
            return Number.isFinite(n) && n >= 0 ? n : normalizedTools.length;
          })(),
        }),
        icon: toolsetIconPath || 'extension',
        category: 'toolset',
        config: {
          instanceId: toolsetInstanceId || undefined,
          instanceName: toolsetInstanceName || undefined,
          toolsetName,
          displayName: toolsetDisplayName || toolsetName,
          iconPath: toolsetIconPath,
          category: toolsetCategory || 'app',
          tools: toolsForNewNode,
          availableTools: normalizedTools,
          selectedTools: toolsForNewNode.map((t) => t.name),
          isConfigured: isToolsetConfigured,
          isAuthenticated: isToolsetAuthenticated,
        },
        inputs: [],
        outputs: ['output'],
        isConfigured: true,
      },
    };
    appendNodeWithAutoConnect(newNode);
    return;
  }

  const constructedToolFullName =
    toolFullName || (toolsetName && toolName ? `${toolsetName}.${toolName}` : '');
  const isToolsetTool =
    toolsetType === 'tool' && toolsetName && (constructedToolFullName || toolName);

  if (isToolsetTool) {
    if (!isToolsetConfigured || !isToolsetAuthenticated) {
      onError?.(t('agentBuilder.dropToolsetNotReady', { name: toolsetDisplayName || toolsetName }));
      return;
    }
    const finalToolFullName = constructedToolFullName || `${toolsetName}.${toolName}`;
    let allAvailableTools: Record<string, unknown>[] = [];
    if (allToolsStr) {
      allAvailableTools = parseJson(allToolsStr, []);
    }
    if (allAvailableTools.length === 0) {
      allAvailableTools = [
        {
          toolName: toolName || '',
          fullName: finalToolFullName,
          toolsetName,
          description: toolDescription || '',
        },
      ];
    }
    const normalizedAvailable = allAvailableTools.map((t) => normalizeTool(toolsetName, t));
    const droppedTool =
      normalizedAvailable.find(
        (t) => t.fullName === finalToolFullName || t.name === toolName
      ) ||
      normalizeTool(toolsetName, {
        toolName: toolName || '',
        fullName: finalToolFullName,
        description: toolDescription || '',
      });

    const existingToolsetNode = findExistingToolsetNodeForMerge(nodes, toolsetName, toolsetInstanceId);

    if (existingToolsetNode) {
      const existingTools = (existingToolsetNode.data.config?.tools as typeof normalizedAvailable) || [];
      const exists = existingTools.some(
        (t) => t.fullName === droppedTool.fullName || t.name === droppedTool.name
      );
      if (!exists) {
        setNodes((nds) =>
          nds.map((node) =>
            node.id === existingToolsetNode!.id
              ? {
                  ...node,
                  data: {
                    ...node.data,
                    config: {
                      ...node.data.config,
                      tools: [...existingTools, droppedTool],
                      selectedTools: [
                        ...((node.data.config?.selectedTools as string[]) || []),
                        droppedTool.name,
                      ],
                      availableTools: mergeToolsByKey(
                        (node.data.config?.availableTools as typeof normalizedAvailable) || [],
                        normalizedAvailable.length > 0 ? normalizedAvailable : []
                      ),
                    },
                  },
                }
              : node
          )
        );
      }
      return;
    }

    if (rejectIfDuplicateToolsetType(nodes, toolsetName, toolsetInstanceId, toolsetDisplayName || '', t, onError)) return;

    const tsId = `toolset-${toolsetName}-${Date.now()}`;
    const tsTypeSingle = `toolset-${toolsetName}`;
    const instanceLabelSingle =
      (toolsetInstanceName && String(toolsetInstanceName).trim()) ||
      toolsetDisplayName ||
      toolsetName;
    appendNodeWithAutoConnect({
      id: tsId,
      type: 'flowNode',
      position: place(tsTypeSingle),
      data: {
        id: tsId,
        type: tsTypeSingle,
        label: normalizeDisplayName(instanceLabelSingle),
        description: toolsetDisplayName || toolsetName,
        icon: toolsetIconPath || 'extension',
        category: 'toolset',
        config: {
          instanceId: toolsetInstanceId || undefined,
          instanceName: toolsetInstanceName || undefined,
          toolsetName,
          displayName: toolsetDisplayName || toolsetName,
          iconPath: toolsetIconPath,
          category: toolsetCategory || 'app',
          tools: [droppedTool],
          availableTools: normalizedAvailable.length > 0 ? normalizedAvailable : [droppedTool],
          selectedTools: [droppedTool.name],
          isConfigured: isToolsetConfigured,
          isAuthenticated: isToolsetAuthenticated,
        },
        inputs: [],
        outputs: ['output'],
        isConfigured: true,
      },
    });
    return;
  }

  if (type.startsWith('mcp-')) {
    const mcpInstanceId = event.dataTransfer.getData('instanceId');
    const mcpName = event.dataTransfer.getData('name');
    const mcpDisplayName = event.dataTransfer.getData('displayName') || mcpName;
    const mcpTypeId = event.dataTransfer.getData('typeId');
    const mcpIsAuthenticated = event.dataTransfer.getData('isAuthenticated') === 'true';
    const mcpToolsStr = event.dataTransfer.getData('tools');
    const droppedTool =
      toolsetType === 'mcp-tool' ? parseJson<McpFlowTool | null>(event.dataTransfer.getData('tool'), null) : null;
    if (toolsetType === 'mcp-tool' && !droppedTool?.name) return;

    if (!mcpInstanceId || !mcpName) return;

    if (ctx.mcpDropBlockedMessage) {
      onError?.(ctx.mcpDropBlockedMessage);
      return;
    }

    if (!mcpIsAuthenticated) {
      onError?.(
        t('agentBuilder.toolsetNotReadyNotify', {
          name: mcpDisplayName,
          reason: t('agentBuilder.notAuthenticatedReason'),
        })
      );
      return;
    }

    if (
      isMcpAttachConflict(
        collectActiveMcpTypeIdsFromNodes(nodes),
        mcpInstanceId,
        mcpTypeId || undefined,
        useToolIdentityStore.getState().instanceToolIds
      )
    ) {
      onError?.(t('agentBuilder.mcpServerAlreadyAttachedNotify', { name: mcpDisplayName }));
      return;
    }

    const serverTools = mcpToolsStr ? parseJson<McpFlowTool[]>(mcpToolsStr, []) : [];

    const existingMcpNode = nodes.find(
      (n) => n.data?.type?.startsWith('mcp-') && n.data.config?.instanceId === mcpInstanceId
    );
    if (existingMcpNode) {
      setNodes((nds) =>
        nds.map((node) =>
          node.id === existingMcpNode.id
            ? {
                ...node,
                data: {
                  ...node.data,
                  config: mergeMcpDropIntoConfig(node.data.config || {}, serverTools, droppedTool),
                },
              }
            : node
        )
      );
      return;
    }

    const mcpTools = droppedTool ? [droppedTool] : serverTools;
    const availableTools =
      droppedTool && !serverTools.some((tool) => tool.name === droppedTool.name)
        ? [...serverTools, droppedTool]
        : serverTools;

    const mcpNodeType = `mcp-${mcpInstanceId}`;
    const mcpNodeId = `${mcpNodeType}-${Date.now()}`;
    appendNodeWithAutoConnect({
      id: mcpNodeId,
      type: 'flowNode',
      position: place(mcpNodeType),
      data: {
        id: mcpNodeId,
        type: mcpNodeType,
        label: normalizeDisplayName(mcpDisplayName),
        description: t('agentBuilder.mcpServerWithToolCount', { count: mcpTools.length }),
        icon: 'hub',
        category: 'mcp-server',
        config: {
          instanceId: mcpInstanceId,
          name: mcpName,
          displayName: mcpDisplayName,
          typeId: mcpTypeId || undefined,
          allTools: !droppedTool,
          tools: mcpTools,
          availableTools,
          isAuthenticated: mcpIsAuthenticated,
        },
        inputs: [],
        outputs: ['output'],
        isConfigured: true,
      },
    });
    return;
  }

  if (type === 'web-search') {
    const existingWebSearch = nodes.find((n) => n.data?.type === 'web-search');
    if (existingWebSearch) {
      onError?.(t('agentBuilder.webSearchOnlyOne'));
      return;
    }
    const wsProvider = event.dataTransfer.getData('provider');
    const wsProviderKey = event.dataTransfer.getData('providerKey');
    const wsProviderLabel = event.dataTransfer.getData('providerLabel');
    const wsIconPath = event.dataTransfer.getData('iconPath');
    const wsTemplate = nodeTemplates.find((tmpl) => tmpl.type === 'web-search');
    const wsId = `web-search-${Date.now()}`;
    appendNodeWithAutoConnect({
      id: wsId,
      type: 'flowNode',
      position: place('web-search'),
      data: {
        id: wsId,
        type: 'web-search',
        label: wsProviderLabel || 'Web Search',
        description: wsTemplate?.description ?? '',
        icon: 'public',
        category: 'tools',
        config: {
          provider: wsProvider,
          providerKey: wsProviderKey,
          providerLabel: wsProviderLabel,
          iconPath: wsIconPath,
        },
        inputs: wsTemplate?.inputs ?? ['query'],
        outputs: wsTemplate?.outputs ?? ['results'],
        isConfigured: true,
      },
    });
    return;
  }

  const template = nodeTemplates.find((t) => t.type === type);
  if (!template) return;

  const isConnectorConfigured = event.dataTransfer.getData('isConfigured') === 'true';
  const isConnectorAgentActive = event.dataTransfer.getData('isAgentActive') === 'true';

  const findConnector = (): { id: string; name: string } | null => {
    if (connectorId) {
      const connector =
        configuredConnectors.find((c) => c._key === connectorId) ||
        activeAgentConnectors.find((c) => c._key === connectorId);
      return {
        id: connectorId,
        name: connector?.name || connectorName || connectorType || toolAppName || 'Connector',
      };
    }
    const appName = (template.defaultConfig?.appName as string) || toolAppName || connectorType;
    if (appName) {
      const connector =
        configuredConnectors.find(
          (c) => c.name?.toUpperCase() === appName.toUpperCase() || c.type?.toUpperCase() === appName.toUpperCase()
        ) ||
        activeAgentConnectors.find(
          (c) => c.name?.toUpperCase() === appName.toUpperCase() || c.type?.toUpperCase() === appName.toUpperCase()
        );
      if (connector?._key) {
        return { id: connector._key, name: connector.name || appName };
      }
    }
    return null;
  };

  if (template.type.startsWith('tool-') && !template.type.startsWith('tool-group-')) {
    const appName = (template.defaultConfig?.appName as string) || toolAppName;
    if (!isConnectorConfigured || !isConnectorAgentActive) {
      const connector = findConnector();
      onError?.(
        connector
          ? t('agentBuilder.dropConnectorMustEnableNamed', { name: connector.name })
          : t('agentBuilder.dropConnectorMustEnableApp', { app: appName || '' })
      );
      return;
    }
  }

  if (template.type.startsWith('tool-group-')) {
    if (!isConnectorAgentActive) {
      onError?.(t('agentBuilder.dropEnableConnectorToolGroup'));
      return;
    }
    const connectorAppType = connectorType || (template.defaultConfig?.appName as string);
    if (connectorAppType) {
      const dup = nodes.some(
        (n) =>
          n.data?.type?.startsWith('tool-group-') &&
          (n.data.config?.connectorType === connectorAppType ||
            n.data.config?.appName === connectorAppType)
      );
      if (dup) {
        onError?.(t('agentBuilder.dropOnlyOneToolGroup', { type: connectorAppType }));
        return;
      }
    }
  }

  if (template.type.startsWith('tool-group-') && allToolsStr && connectorId) {
    const allTools = parseJson<Record<string, unknown>[]>(allToolsStr, []);
    const tgId = `${type}-${Date.now()}`;
    appendNodeWithAutoConnect({
      id: tgId,
      type: 'flowNode',
      position: place(template.type),
      data: {
        id: tgId,
        type: template.type,
        label: normalizeDisplayName(connectorName || template.label),
        description: t('agentBuilder.connectorToolGroupTools', {
          type: connectorType,
          count: (() => {
            const n = parseInt(String(toolCount || '').trim(), 10);
            return Number.isFinite(n) && n >= 0 ? n : allTools.length;
          })(),
        }),
        icon: template.icon,
        config: {
          ...template.defaultConfig,
          connectorInstanceId: connectorId,
          connectorType,
          connectorName,
          iconPath: connectorIconPath || template.defaultConfig?.iconPath,
          tools: allTools,
          selectedTools: allTools.map((t) => t.toolId as string),
          appName: connectorType,
          appDisplayName: connectorName || connectorType,
          scope: connectorScope,
        },
        inputs: template.inputs || ['input'],
        outputs: template.outputs || ['output'],
        isConfigured: true,
      },
    });
    return;
  }

  if (template.type === 'app-group') {
    const selectedAppsStr = event.dataTransfer.getData('selectedApps');
    const appDetailsStr = event.dataTransfer.getData('appDetails');
    let selectedApps: string[] = (template.defaultConfig?.selectedApps as string[]) || [];
    let apps = (template.defaultConfig?.apps as unknown[]) || [];
    if (selectedAppsStr) selectedApps = parseJson(selectedAppsStr, selectedApps);
    if (appDetailsStr) apps = parseJson(appDetailsStr, apps);
    const appFilters: Record<string, { recordGroups: string[]; records: string[] }> = {};
    selectedApps.forEach((id) => {
      appFilters[id] = { recordGroups: [], records: [] };
    });
    const agId = `${type}-${Date.now()}`;
    appendNodeWithAutoConnect({
      id: agId,
      type: 'flowNode',
      position: place(template.type),
      data: {
        id: agId,
        type: template.type,
        label: normalizeDisplayName(template.label),
        description: template.description,
        icon: template.icon,
        config: { ...template.defaultConfig, apps, selectedApps, appFilters },
        inputs: template.inputs,
        outputs: template.outputs,
        isConfigured: true,
      },
    });
    return;
  }

  if (template.type === 'kb-group') {
    const selectedKBsStr = event.dataTransfer.getData('selectedKBs');
    const kbConnectorIdsStr = event.dataTransfer.getData('kbConnectorIds');
    let selectedKBs: string[] = (template.defaultConfig?.selectedKBs as string[]) || [];
    let kbConnectorIds: Record<string, string> =
      (template.defaultConfig?.kbConnectorIds as Record<string, string>) || {};
    if (selectedKBsStr) selectedKBs = parseJson(selectedKBsStr, selectedKBs);
    if (kbConnectorIdsStr) kbConnectorIds = parseJson(kbConnectorIdsStr, kbConnectorIds);
    const kbgId = `${type}-${Date.now()}`;
    appendNodeWithAutoConnect({
      id: kbgId,
      type: 'flowNode',
      position: place(template.type),
      data: {
        id: kbgId,
        type: template.type,
        label: normalizeDisplayName(template.label),
        description: template.description,
        icon: template.icon,
        config: { ...template.defaultConfig, selectedKBs, kbConnectorIds },
        inputs: template.inputs,
        outputs: template.outputs,
        isConfigured: true,
      },
    });
    return;
  }

  // Check for duplicates: prevent adding the same connector app or KB multiple times.
  // For individual connector apps (type starts with 'app-'), check connectorInstanceId.
  // For individual KBs (type starts with 'kb-' but not 'kb-group'), check kbId.
  if (template.type.startsWith('app-') && connectorId) {
    const duplicate = nodes.find(
      (n) =>
        n.data?.type?.startsWith('app-') &&
        n.data.config?.connectorInstanceId === connectorId
    );
    if (duplicate) {
      const connector = findConnector();
      onError?.(
        t('agentBuilder.dropDuplicateConnector', {
          name: connector?.name || connectorName || template.label,
        })
      );
      return;
    }
  }

  // Check for duplicate KB nodes
  const kbId = event.dataTransfer.getData('kbId') || template.defaultConfig?.kbId;
  if (template.type.startsWith('kb-') && !template.type.startsWith('kb-group') && kbId) {
    const duplicate = nodes.find(
      (n) =>
        n.data?.type?.startsWith('kb-') &&
        !n.data.type.startsWith('kb-group') &&
        n.data.config?.kbId === kbId
    );
    if (duplicate) {
      onError?.(
        t('agentBuilder.dropDuplicateKB', {
          name: template.label,
        })
      );
      return;
    }
  }

  // A model goes on once: a second node of the same configured model adds nothing but another edge.
  if (NODE_TYPES_WITHOUT_INPUT_HANDLES.LLM_MODELS(template.type)) {
    const { modelKey, modelName } = template.defaultConfig ?? {};
    const duplicate = nodes.some(
      (n) =>
        NODE_TYPES_WITHOUT_INPUT_HANDLES.LLM_MODELS(n.data?.type ?? '') &&
        n.data.config?.modelKey === modelKey &&
        n.data.config?.modelName === modelName
    );
    if (duplicate) {
      onError?.(t('agentBuilder.dropDuplicateModel', { name: template.label }));
      return;
    }
  }

  // Check for duplicate skill nodes (each skill is dragged individually, unlike KB-group's multi-select).
  if (template.type.startsWith('skill-')) {
    const skillName = template.defaultConfig?.skillName as string | undefined;
    const duplicate =
      skillName &&
      nodes.some((n) => n.data?.type?.startsWith('skill-') && n.data.config?.skillName === skillName);
    if (duplicate) {
      onError?.(t('agentBuilder.dropDuplicateSkill', { name: template.label }));
      return;
    }
  }

  let fallbackId = `${type}-${Date.now()}`;
  // Two connectors of one name have one type, and a searched group adds them in the same moment.
  if (nodes.some((n) => n.id === fallbackId)) fallbackId += `-${nodes.length}`;
  appendNodeWithAutoConnect({
    id: fallbackId,
    type: 'flowNode',
    position: place(template.type),
    data: {
      id: fallbackId,
      type: template.type,
      // Model names (e.g. "gpt-5.6-luna") already have their own official
      // casing — normalizeDisplayName's snake_case title-casing would mangle
      // them (-> "gpt-5.6-luna"), so only apply it to identifier-style labels.
      label: NODE_TYPES_WITHOUT_INPUT_HANDLES.LLM_MODELS(template.type) || template.type.startsWith('skill-')
        ? template.label
        : normalizeDisplayName(template.label),
      description: template.description,
      icon: template.icon,
      config: {
        ...template.defaultConfig,
        ...(connectorId ? { connectorInstanceId: connectorId } : {}),
        ...(connectorType ? { connectorType } : {}),
        ...(template.type.startsWith('tool-') && !template.type.startsWith('tool-group-')
          ? {
              connectorInstanceId: connectorId || template.defaultConfig?.connectorInstanceId,
              connectorType: connectorType || template.defaultConfig?.appName,
              connectorName: connectorName || connectorType || template.defaultConfig?.appName,
              iconPath: connectorIconPath || template.defaultConfig?.iconPath,
              scope: connectorScope || template.defaultConfig?.scope,
            }
          : {}),
      },
      inputs: template.inputs,
      outputs: template.outputs,
      isConfigured:
        template.type.startsWith('app-') ||
        template.type.startsWith('tool-group-') ||
        template.type.startsWith('skill-')
          ? true
          : false,
    },
  });
}

/** A palette row's drag payload, read back the way a drop reads `dataTransfer`. */
export function buildTapDropPayload(data: Record<string, string>): { getData: (key: string) => string } {
  return { getData: (key) => data[key] ?? '' };
}

/** Tap-to-add: drop a palette row's payload at the centre of the visible canvas. */
export function addNodeAtViewportCenter(args: {
  data: Record<string, string>;
  reactFlow: { screenToFlowPosition: (p: { x: number; y: number }) => { x: number; y: number } };
  canvas: Element;
  nodes: Node<FlowNodeData>[];
  edges: Edge[];
  drop: Omit<DropContext, 'flowPointer' | 'nodes' | 'setNodes' | 'setEdges'>;
}): { nodes: Node<FlowNodeData>[]; edges: Edge[] } {
  let nodes = args.nodes;
  let edges = args.edges;
  const r = args.canvas.getBoundingClientRect();
  handleFlowCanvasDrop(
    { preventDefault: () => {}, dataTransfer: buildTapDropPayload(args.data) },
    {
      ...args.drop,
      flowPointer: args.reactFlow.screenToFlowPosition({ x: r.left + r.width / 2, y: r.top + r.height / 2 }),
      nodes,
      setNodes: (u) => {
        nodes = typeof u === 'function' ? u(nodes) : u;
      },
      setEdges: (u) => {
        edges = typeof u === 'function' ? u(edges) : u;
      },
    }
  );
  return { nodes, edges };
}
