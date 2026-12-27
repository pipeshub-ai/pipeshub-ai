'use client';

import { useCallback } from 'react';
import { useTranslation } from 'react-i18next';
import { Node, Edge } from '@xyflow/react';
import {
  truncateText,
  normalizeDisplayName,
  normalizePaletteLabel,
  formattedProvider,
} from '../display-utils';
import { WEB_SEARCH_PROVIDER_META } from '../../../workspace/web-search/types';
import { FLOW_EDGE } from '../flow-theme';
import { llmNodeTypeSlug } from '../agent-model-utils';
import type {
  AgentConfiguredModel,
  AgentToolset,
  AgentToolDefinition,
  AgentSkillReference,
  AgentMcpServer,
} from '../../types';
import type { AgentReconstructionSource, FlowNodeData } from '../types';
import { skillNodeWarning } from '../skill-node-warning';
import { skillDisplayName } from '@/chat/utils/tool-display';
import { isEngineProfile } from '../agent-account';
import { agentGatesOf } from '../../agent-gates';
import { agentEnvironmentOf } from '../../agent-environment';
import { toRoleModels } from '../role-models';
import { apiToolsetsOnAgent } from '../api-toolset-attachments';
import type { ApiToolset } from '../../../workspace/api-toolsets/types';
import { flowLayerX } from '../flow-layout';

/** Toolset nodes: one per toolset, or one per app for agents saved with the legacy flat `tools` list. */
function countToolsetApps(agent: AgentReconstructionSource, toolsetCount: number): number {
  if (toolsetCount > 0) return toolsetCount;
  if (!agent.tools || agent.tools.length === 0) return 0;
  const uniqueApps = new Set<string>();
  agent.tools.forEach((toolName: string) => {
    if (typeof toolName !== 'string') return;
    uniqueApps.add(toolName.split('.')[0]);
  });
  return uniqueApps.size;
}

/** Reconstructed model config — unified shape for both object and legacy string entries. */
interface ModelConfigObject {
  modelKey: string;
  provider: string;
  modelName: string;
  /** The display name the agents API resolved (P2.2); a removed model's is "Unavailable model". */
  modelFriendlyName?: string;
  isReasoning?: boolean;
  isMultimodal?: boolean;
  isDefault?: boolean;
  modelType?: string;
}

/** Raw knowledge item shape from the agent API. Fields vary across API versions. */
interface KnowledgeItem {
  connectorId?: string;
  type?: string;
  name?: string;
  displayName?: string;
  _key?: string;
  filters?: Record<string, unknown> | string;
  filtersParsed?: Record<string, unknown>;
  recordGroups?: string[];
  records?: string[];
}

export function useAgentBuilderReconstruction(): {
  reconstructFlowFromAgent: (
    agent: AgentReconstructionSource,
    models: unknown[],
    tools: unknown[],
    knowledgeBases: { id: string; name: string; connectorId?: string }[],
    apiToolsets?: ApiToolset[]
  ) => { nodes: Node<FlowNodeData>[]; edges: Edge[] };
} {
  const { t } = useTranslation();
  const reconstructFlowFromAgent = useCallback(
    (
      agent: AgentReconstructionSource,
      models: unknown[],
      tools: unknown[],
      knowledgeBases: { id: string; name: string; connectorId?: string }[],
      apiToolsets: ApiToolset[] = []
    ) => {
      const nodes: Node<FlowNodeData>[] = [];
      const edges: Edge[] = [];
      let nodeCounter = 1;

      const modelCatalog = models as Array<{
        modelKey?: string;
        modelName?: string;
        provider?: string;
        modelFriendlyName?: string;
        modelType?: string;
        isMultimodal?: boolean;
        isDefault?: boolean;
        isReasoning?: boolean;
      }>;
      const toolCatalog = tools as Array<{
        full_name?: string;
        tool_name?: string;
        tool_id?: string;
        app_name?: string;
        description?: string;
      }>;

      // Layer columns left to right; skills and MCP servers share the tools column, below toolsets.
      // Empty layers take no column (see flowLayerX), so the counts are worked out first.
      // API toolsets are stored as a flat list but drawn as toolset nodes like any action.
      const agentToolsets: AgentToolset[] = [
        ...(agent.toolsets ?? []),
        ...apiToolsetsOnAgent(agent.apiToolsetTools ?? [], apiToolsets, t('agentBuilder.apiToolsets.section')),
      ];

      const counts = {
        // Agents saved with no models render with zero LLM nodes — see the
        // "Create LLM nodes" section below, which no longer injects a
        // default node when `agent.models` is empty.
        llm: agent.models?.length || 0,
        toolsets: countToolsetApps(agent, agentToolsets.length),
        knowledge: agent.knowledge?.length || 0,
        skills: agent.skills?.length || 0,
        mcp: agent.mcpServers?.length || 0,
      };
      const columnX = flowLayerX({
        knowledge: counts.knowledge,
        llm: counts.llm,
        tools: counts.toolsets + counts.skills + counts.mcp + (agent.webSearch?.provider ? 1 : 0),
      });
      const layout = {
        layers: {
          input: { x: columnX.input, baseY: 400 },
          knowledge: { x: columnX.knowledge, baseY: 400 },
          llm: { x: columnX.llm, baseY: 400 },
          tools: { x: columnX.tools, baseY: 400 },
          skills: { x: columnX.tools, baseY: 750 },
          mcp: { x: columnX.tools, baseY: 1050 },
          agent: { x: columnX.agent, baseY: 400 },
          output: { x: columnX.output, baseY: 400 },
        },

        // Dynamic spacing based on node density
        spacing: {
          // Vertical spacing between nodes in same layer
          getVerticalSpacing: (nodeCount: number) => {
            if (nodeCount === 1) return 0;
            if (nodeCount <= 2) return 280;
            if (nodeCount <= 3) return 240;
            if (nodeCount <= 4) return 210;
            if (nodeCount <= 6) return 180;
            if (nodeCount <= 8) return 160;
            if (nodeCount <= 10) return 145;
            return 130; // For 10+ nodes
          },

          // Minimum gaps between nodes
          minVerticalGap: 130,
          minHorizontalGap: 350,
        },
      };

      // Smart positioning system with visual balance
      const calculateOptimalPosition = (
        layerKey: keyof typeof layout.layers,
        index: number,
        totalInLayer: number
      ) => {
        const layer = layout.layers[layerKey];
        const spacing = layout.spacing.getVerticalSpacing(totalInLayer);

        // Calculate vertical centering with intelligent distribution
        let y: number;
        if (totalInLayer === 1) {
          y = layer.baseY;
        } else {
          // Create vertical distribution centered around baseY
          const totalHeight = (totalInLayer - 1) * spacing;
          const startY = layer.baseY - totalHeight / 2;
          y = startY + index * spacing;
        }

        return {
          x: layer.x,
          y,
        };
      };

      // Enhanced agent positioning with visual balance consideration
      const calculateAgentPosition = () => {
        const connectedPositions: { y: number; weight: number }[] = [];

        // Collect all processing node Y positions with weights
        const addPositions = (
          layerKey: keyof typeof layout.layers,
          count: number,
          weight: number
        ) => {
          for (let i = 0; i < count; i += 1) {
            const pos = calculateOptimalPosition(layerKey, i, count);
            connectedPositions.push({ y: pos.y, weight });
          }
        };

        // Add positions with different weights for visual balance
        if (counts.knowledge > 0) addPositions('knowledge', counts.knowledge, 1.0);
        if (counts.llm > 0) addPositions('llm', counts.llm, 1.5);
        if (counts.toolsets > 0) addPositions('tools', counts.toolsets, 1.0);
        if (counts.skills > 0) addPositions('skills', counts.skills, 1.0);
        if (counts.mcp > 0) addPositions('mcp', counts.mcp, 1.0);

        if (connectedPositions.length === 0) {
          return { x: layout.layers.agent.x, y: layout.layers.agent.baseY };
        }

        // Weighted center calculation for optimal visual balance
        const totalWeight = connectedPositions.reduce((sum, pos) => sum + pos.weight, 0);
        const weightedY =
          connectedPositions.reduce((sum, pos) => sum + pos.y * pos.weight, 0) / totalWeight;

        // Apply constraints for better visual bounds
        const minY = Math.min(...connectedPositions.map(p => p.y));
        const maxY = Math.max(...connectedPositions.map(p => p.y));
        const constrainedY = Math.max(minY - 50, Math.min(weightedY, maxY + 50));

        return {
          x: layout.layers.agent.x,
          y: constrainedY,
        };
      };

      // 1. Create Chat Input node
      const chatInputNode: Node<FlowNodeData> = {
        id: 'chat-input-1',
        type: 'flowNode',
        position: calculateOptimalPosition('input', 0, 1),
        data: {
          id: 'chat-input-1',
          type: 'user-input',
          label: t('agentBuilder.nodeLabelChatInput'),
          description: t('agentBuilder.nodeDescUserInputFlow'),
          icon: 'chat',
          config: { placeholder: t('agentBuilder.chatInputPlaceholder') },
          inputs: [],
          outputs: ['message'],
          isConfigured: true,
        },
      };
      nodes.push(chatInputNode);

      // 2. Create Knowledge nodes (Knowledge Bases + App Knowledge)
      const knowledgeNodes: Node<FlowNodeData>[] = [];

      if (agent.knowledge && agent.knowledge.length > 0) {
        agent.knowledge.forEach((raw: unknown, index: number) => {
          const knowledgeItem = raw as KnowledgeItem;
          const connectorId = knowledgeItem.connectorId || '';
          const filters = knowledgeItem.filtersParsed || knowledgeItem.filters || {};

          let filtersParsed: Record<string, unknown>;
          if (typeof filters === 'string') {
            try {
              filtersParsed = JSON.parse(filters) as Record<string, unknown>;
            } catch {
              filtersParsed = {};
            }
          } else {
            filtersParsed = filters as Record<string, unknown>;
          }

          const recordGroups = (filtersParsed.recordGroups as string[]) || [];
          const records = (filtersParsed.records as string[]) || [];

          const knowledgeType = knowledgeItem.type || '';
          const isKB = knowledgeType === 'KB';

          const kbIdsInRecordGroups = recordGroups.filter((rgId: string) =>
            knowledgeBases.some((kb) => kb.id === rgId)
          );
          const hasKBIds = kbIdsInRecordGroups.length > 0;

          const isKnowledgeBase = isKB || hasKBIds;

          if (isKnowledgeBase) {
            const kbName = knowledgeItem.name || knowledgeItem.displayName || t('agentBuilder.nodeCollectionFallbackName');
            const kbDisplayName = knowledgeItem.displayName || knowledgeItem.name || kbName;
            // connectorId is a KB's own id under the per-KB-app model; recordGroups
            // names it only for agents saved before that model.
            const kbId = connectorId || kbIdsInRecordGroups[0] || recordGroups[0] || knowledgeItem._key || '';

            const matchingKB = knowledgeBases.find((kb) => kb.id === kbId);

            const kbConnectorId = matchingKB?.connectorId || connectorId;
            const finalKbName = matchingKB?.name || kbDisplayName;
            const finalKbId = matchingKB?.id || kbId;

            nodeCounter += 1;
            const nodeId = `kb-${nodeCounter}`;
            const kbNode: Node<FlowNodeData> = {
              id: nodeId,
              type: 'flowNode',
              position: calculateOptimalPosition('knowledge', index, counts.knowledge),
              data: {
                id: nodeId,
                type: `kb-${finalKbId}`,
                label: truncateText(finalKbName, 18),
                description: t('agentBuilder.nodeKbDescRetrieval'),
                icon: 'folder',
                config: {
                  kbId: finalKbId,
                  kbName: finalKbName,
                  connectorInstanceId: kbConnectorId,
                  // As stored, so that a save keeps the limit; the KB's own id is not part of one.
                  filters: {
                    ...filtersParsed,
                    recordGroups: connectorId ? recordGroups.filter((id) => id !== finalKbId) : [],
                    records,
                  },
                  selectedRecords: records,
                  similarity: 0.8,
                },
                inputs: ['query'],
                outputs: ['context'],
                isConfigured: true,
              },
            };
            nodes.push(kbNode);
            knowledgeNodes.push(kbNode);
          } else {
            const appName = knowledgeItem.name || knowledgeItem.displayName || '';
            const appDisplayName = knowledgeItem.displayName || knowledgeItem.name || appName;

            const displayName =
              appDisplayName || (connectorId.split('/').pop() || connectorId) || t('agentBuilder.knowledgeSourceFallback');
            const normalizedAppSlug = displayName.toLowerCase().replace(/\s+/g, '');
            const appKnowledgeType = knowledgeItem.type?.toLowerCase().replace(/\s+/g, '') || normalizedAppSlug;

            nodeCounter += 1;
            const nodeId = `app-${nodeCounter}`;
            const appKnowledgeNode: Node<FlowNodeData> = {
              id: nodeId,
              type: 'flowNode',
              position: calculateOptimalPosition('knowledge', index, counts.knowledge),
              data: {
                id: nodeId,
                type: `app-${normalizedAppSlug}`,
                label: normalizeDisplayName(displayName),
                description: t('agentBuilder.appKnowledgeAccessDescription', { name: displayName }),
                icon: 'cloud',
                config: {
                  connectorInstanceId: connectorId,
                  appName: displayName,
                  appDisplayName: displayName,
                  connectorType: knowledgeItem.type || displayName,
                  filters: filtersParsed,
                  selectedRecordGroups: (filtersParsed.recordGroups as string[]) || [],
                  selectedRecords: (filtersParsed.records as string[]) || [],
                  iconPath: `/icons/connectors/${appKnowledgeType}.svg`,
                  similarity: 0.8,
                },
                inputs: ['query'],
                outputs: ['context'],
                isConfigured: true,
              },
            };
            nodes.push(appKnowledgeNode);
            knowledgeNodes.push(appKnowledgeNode);
          }
        });
      }


      // 3. Create LLM nodes
      const llmNodes: Node<FlowNodeData>[] = [];
      if (agent.models && agent.models.length > 0) {
        agent.models.forEach((modelConfig: AgentConfiguredModel | string, index) => {
          const isModelObject = typeof modelConfig === 'object' && modelConfig !== null;
          const modelConfigObj: ModelConfigObject | null = isModelObject ? (modelConfig as ModelConfigObject) : null;
          const modelConfigString: string | null = typeof modelConfig === 'string' ? modelConfig : null;

          // Match models with priority: modelKey > (modelName + provider) > modelName > provider
          let matchingModel = null;

          // If modelConfig is a string, try to match by modelKey directly
          if (modelConfigString) {
            matchingModel = modelCatalog.find((m) => m.modelKey === modelConfigString);
          } else if (modelConfigObj) {
            // First, try to match by modelKey (most specific and unique identifier)
            if (modelConfigObj.modelKey) {
              matchingModel = modelCatalog.find((m) => m.modelKey === modelConfigObj.modelKey);
            }

            // If no match by modelKey, try matching by modelName AND provider together
            if (!matchingModel && modelConfigObj.modelName && modelConfigObj.provider) {
              matchingModel = modelCatalog.find(
                (m) => m.modelName === modelConfigObj.modelName && m.provider === modelConfigObj.provider
              );
            }

            // If still no match, try just modelName
            if (!matchingModel && modelConfigObj.modelName) {
              matchingModel = modelCatalog.find((m) => m.modelName === modelConfigObj.modelName);
            }

            // Last resort: match by provider only
            if (!matchingModel && modelConfigObj.provider) {
              matchingModel = modelCatalog.find((m) => m.provider === modelConfigObj.provider);
            }
          }

          // The catalog's display name, else the one the agent API resolved; never the raw id first.
          const modelFriendlyName =
            matchingModel?.modelFriendlyName || modelConfigObj?.modelFriendlyName || undefined;
          const displayName =
            modelFriendlyName ||
            modelConfigObj?.modelName ||
            modelConfigString ||
            t('agentBuilder.placeholderAiModel');

          nodeCounter += 1;
          const nodeId = `llm-${nodeCounter}`;
          const llmNode: Node<FlowNodeData> = {
            id: nodeId,
            type: 'flowNode',
            position: calculateOptimalPosition('llm', index, counts.llm),
            data: {
              id: nodeId,
              type: llmNodeTypeSlug(
                matchingModel?.provider ?? modelConfigObj?.provider,
                matchingModel?.modelKey ?? modelConfigObj?.modelKey ?? modelConfigString,
                matchingModel?.modelName ?? modelConfigObj?.modelName ?? modelConfigString
              ),
              label: displayName.trim(),
              description: t('agentBuilder.llmLanguageModelSuffix', {
                provider: formattedProvider(modelConfigObj?.provider || 'AI'),
              }),
              icon: 'psychology',
              config: {
                modelKey: matchingModel?.modelKey || modelConfigObj?.modelKey || modelConfigString || modelConfigObj?.modelName || '',
                modelName: modelConfigObj?.modelName || modelConfigString || '',
                modelFriendlyName,
                provider: modelConfigObj?.provider || '',
                modelType: matchingModel?.modelType || modelConfigObj?.modelType || 'llm',
                isMultimodal: matchingModel?.isMultimodal ?? modelConfigObj?.isMultimodal ?? false,
                isDefault: matchingModel?.isDefault ?? modelConfigObj?.isDefault ?? false,
                isReasoning: matchingModel?.isReasoning ?? modelConfigObj?.isReasoning ?? false,
              },
              inputs: ['prompt', 'context'],
              outputs: ['response'],
              isConfigured: true,
            },
          };
          nodes.push(llmNode);
          llmNodes.push(llmNode);
        });
      }
      // Note: agents saved with no models intentionally render with no LLM
      // node — they fall back to the organization's default LLM at chat
      // time. We no longer inject a default LLM node on reconstruction.

      // 4. Create Toolset nodes
      const toolsetNodes: Node<FlowNodeData>[] = [];

      const hasToolsets = agentToolsets.length > 0;
      const hasLegacyTools = !hasToolsets && agent.tools && agent.tools.length > 0;

      if (hasToolsets) {
        agentToolsets.forEach((toolset: AgentToolset, index: number) => {
          const toolsetName = toolset.name || '';
          const toolsetDisplayName = toolset.displayName || toolset.name || t('agentBuilder.toolsetDefaultName');
          const toolsetInstanceName = toolset.instanceName?.trim();
          const toolsetType = toolset.type || toolsetName;
          const toolsetInstanceId = toolset.instanceId as string | undefined;
          const normalizedToolsetName = toolsetName.toLowerCase().replace(/[^a-zA-Z0-9]/g, '-');
          const iconPath = `/icons/connectors/${normalizedToolsetName}.svg`;

          const toolsetTools: AgentToolDefinition[] = toolset.tools || [];

          const normalizeTool = (tool: AgentToolDefinition) => {
            const toolName = tool.name || tool.fullName?.split('.').pop() || t('agentBuilder.placeholderTool');
            const toolFullName = tool.fullName || `${toolsetName}.${toolName}`;

            const matchingTool = toolCatalog.find(
              (t) =>
                t.full_name === toolFullName ||
                t.tool_name === toolName ||
                t.tool_id === tool._key
            );

            return {
              name: toolName,
              fullName: toolFullName,
              description:
                tool.description ||
                matchingTool?.description ||
                t('agentBuilder.toolInlineSuffix', { name: toolsetDisplayName }),
              toolsetName,
            };
          };

          const normalizedTools = toolsetTools.map(normalizeTool);

          const catalogTools = toolCatalog
            .filter((t) => (t.app_name || '').toLowerCase() === toolsetName.toLowerCase())
            .map((t) => {
              const tn = t.tool_name || '';
              return {
                name: tn,
                fullName: t.full_name || (tn ? `${toolsetName}.${tn}` : ''),
                description: t.description || '',
                toolsetName,
              };
            })
            .filter((t) => t.name);

          const availByKey = new Map<string, (typeof normalizedTools)[0]>();
          const pushAvail = (t: (typeof normalizedTools)[0]) => {
            const k = t.fullName || `${toolsetName}.${t.name}`;
            if (k) availByKey.set(k, t);
          };
          normalizedTools.forEach(pushAvail);
          catalogTools.forEach((t: (typeof normalizedTools)[0]) => pushAvail(t));
          const availableTools = Array.from(availByKey.values());

          const selectedToolNames =
            toolset.selectedTools && toolset.selectedTools.length > 0
              ? (toolset.selectedTools as string[])
              : normalizedTools.map((t) => t.name);

          const selectedSet = new Set(selectedToolNames);
          const toolsOnNode = availableTools.filter(
            (t) => selectedSet.has(t.name) || selectedSet.has(t.fullName)
          );
          const toolsForNode = toolsOnNode.length > 0 ? toolsOnNode : normalizedTools;

          nodeCounter += 1;
          const nodeId = `toolset-${toolsetName}-${nodeCounter}`;
          const nodeHeaderLabel = toolsetInstanceName || toolsetDisplayName;
          const toolsetNode: Node<FlowNodeData> = {
            id: nodeId,
            type: 'flowNode',
            position: calculateOptimalPosition('tools', index, counts.toolsets),
            data: {
              id: nodeId,
              type: `toolset-${toolsetName}`,
              label: normalizePaletteLabel(nodeHeaderLabel),
              description: t('agentBuilder.toolsetWithToolCount', {
                name: toolsetDisplayName,
                count: toolsForNode.length,
              }),
              icon: iconPath,
              category: 'toolset',
              config: {
                instanceId: toolsetInstanceId,
                instanceName: toolsetInstanceName || undefined,
                toolsetName,
                displayName: toolsetDisplayName,
                iconPath,
                category: toolsetType,
                tools: toolsForNode,
                availableTools,
                selectedTools: toolsForNode.map((t) => t.name),
                isConfigured: true,
                isAuthenticated: true,
              },
              inputs: [],
              outputs: ['output'],
              isConfigured: true,
            },
          };
          nodes.push(toolsetNode);
          toolsetNodes.push(toolsetNode);
        });
      } else if (hasLegacyTools && agent.tools) {
        type CatalogEntry = (typeof toolCatalog)[number];
        const toolsByApp = new Map<string, CatalogEntry[]>();

        agent.tools.forEach((toolName: string) => {
          if (typeof toolName !== 'string') return;
          const matchingTool = toolCatalog.find(
            (t) => t.full_name === toolName || t.tool_name === toolName || t.tool_id === toolName
          );

          if (matchingTool) {
            const appName = matchingTool.app_name || toolName.split('.')[0];
            if (!toolsByApp.has(appName)) {
              toolsByApp.set(appName, []);
            }
            toolsByApp.get(appName)!.push(matchingTool);
          }
        });

        let toolsetIndex = 0;
        toolsByApp.forEach((appTools, appName) => {
          const iconPath = `/icons/connectors/${appName.toLowerCase().replace(/[^a-zA-Z0-9]/g, '')}.svg`;

          const normalizedTools = appTools.map((tool: CatalogEntry) => ({
            name: tool.tool_name || tool.full_name?.split('.').pop() || t('agentBuilder.placeholderTool'),
            fullName: tool.full_name || `${appName}.${tool.tool_name}`,
            description: tool.description || t('agentBuilder.toolInlineSuffix', { name: appName }),
            toolsetName: appName,
          }));

          const catalogForApp = toolCatalog
            .filter((t) => (t.app_name || '').toLowerCase() === appName.toLowerCase())
            .map((t: CatalogEntry) => ({
              name: t.tool_name || '',
              fullName: t.full_name || `${appName}.${t.tool_name || ''}`,
              description: t.description || '',
              toolsetName: appName,
            }))
            .filter((t) => t.name);

          const legacyAvail = new Map<string, (typeof normalizedTools)[0]>();
          normalizedTools.forEach((t) => legacyAvail.set(t.fullName || `${appName}.${t.name}`, t));
          catalogForApp.forEach((t) => {
            const k = t.fullName || `${appName}.${t.name}`;
            if (!legacyAvail.has(k)) legacyAvail.set(k, t);
          });
          const availableLegacyTools = Array.from(legacyAvail.values());

          nodeCounter += 1;
          const nodeId = `toolset-${appName}-${nodeCounter}`;
          const toolsetNode: Node<FlowNodeData> = {
            id: nodeId,
            type: 'flowNode',
            position: calculateOptimalPosition('tools', toolsetIndex, toolsByApp.size),
            data: {
              id: nodeId,
              type: `toolset-${appName}`,
              label: normalizeDisplayName(appName),
              description: t('agentBuilder.toolsetWithToolCount', {
                name: appName,
                count: normalizedTools.length,
              }),
              icon: iconPath,
              category: 'toolset',
              config: {
                toolsetName: appName,
                displayName: appName,
                iconPath,
                category: 'app',
                tools: normalizedTools,
                availableTools: availableLegacyTools,
                selectedTools: normalizedTools.map((t) => t.name),
                isConfigured: true,
                isAuthenticated: true,
              },
              inputs: [],
              outputs: ['output'],
              isConfigured: true,
            },
          };
          nodes.push(toolsetNode);
          toolsetNodes.push(toolsetNode);
          toolsetIndex += 1;
        });
      }

      // 4b. Web search node (if the agent has one attached)
      const webSearchNodes: Node<FlowNodeData>[] = [];
      if (agent.webSearch?.provider) {
        const webSearchMeta = WEB_SEARCH_PROVIDER_META.find(
          (meta) => meta.type === agent.webSearch?.provider,
        );
        const webSearchIconPath =
          agent.webSearch.iconPath ||
          (webSearchMeta?.iconType === 'image' ? webSearchMeta.icon : undefined);
        nodeCounter += 1;
        const nodeId = `web-search-${nodeCounter}`;
        const WEB_SEARCH_NODE_VERTICAL_OFFSET = 440;
        const wsNode: Node<FlowNodeData> = {
          id: nodeId,
          type: 'flowNode',
          position:
            counts.toolsets > 0
              ? {
                  x: layout.layers.tools.x,
                  y:
                    calculateOptimalPosition('tools', counts.toolsets - 1, counts.toolsets).y + WEB_SEARCH_NODE_VERTICAL_OFFSET,
                }
              : calculateOptimalPosition('tools', 0, 1),
          data: {
            id: nodeId,
            type: 'web-search',
            label: agent.webSearch.providerLabel || agent.webSearch.provider,
            description: t('agentBuilder.webSearch'),
            icon: 'public',
            category: 'tools',
            config: {
              provider: agent.webSearch.provider,
              providerKey: agent.webSearch.providerKey || '',
              providerLabel: agent.webSearch.providerLabel || '',
              iconPath: webSearchIconPath || '',
            },
            inputs: ['query'],
            outputs: ['results'],
            isConfigured: true,
          },
        };
        nodes.push(wsNode);
        webSearchNodes.push(wsNode);
      }

      // 4c. Skill nodes — each assigned skill is its own catalog-pick node (mirrors toolsets, no per-tool granularity).
      const skillNodes: Node<FlowNodeData>[] = [];
      if (agent.skills && agent.skills.length > 0) {
        agent.skills.forEach((skill: AgentSkillReference, index: number) => {
          const skillName = skill.name || '';
          if (!skillName) return;
          nodeCounter += 1;
          const nodeId = `skill-${nodeCounter}`;
          const warning = skillNodeWarning(skill, t);
          const skillNode: Node<FlowNodeData> = {
            id: nodeId,
            type: 'flowNode',
            position: calculateOptimalPosition('skills', index, counts.skills),
            data: {
              id: nodeId,
              type: `skill-${skillName}`,
              label: skillDisplayName(skillName),
              description: skill.description || t('agentBuilder.skillNodeTemplateDescription'),
              icon: 'psychology',
              category: 'skills',
              warning,
              config: {
                skillName,
                skillDescription: skill.description,
                skillCategory: skill.category,
                replacedBy: skill.replacedBy,
              },
              inputs: [],
              outputs: ['output'],
              isConfigured: true,
            },
          };
          nodes.push(skillNode);
          skillNodes.push(skillNode);
        });
      }

      // 4d. MCP server nodes — one node per attached instance (never merged; unlike toolsets,
      // an agent can attach several distinct instances but never two of the same typeId).
      const mcpServerNodes: Node<FlowNodeData>[] = [];
      if (agent.mcpServers && agent.mcpServers.length > 0) {
        agent.mcpServers.forEach((mcpServer: AgentMcpServer, index: number) => {
          const instanceId = mcpServer.instanceId || mcpServer._key || '';
          if (!instanceId) return;
          const displayName = mcpServer.displayName || mcpServer.name || t('agentBuilder.mcpServerDefaultName');
          const mcpTools = (mcpServer.tools || []).map((tool) => ({
            name: tool.name,
            fullName: tool.fullName || '',
            description: tool.description || '',
          }));

          nodeCounter += 1;
          const nodeId = `mcp-${instanceId}-${nodeCounter}`;
          const mcpNode: Node<FlowNodeData> = {
            id: nodeId,
            type: 'flowNode',
            position: calculateOptimalPosition('mcp', index, counts.mcp),
            data: {
              id: nodeId,
              type: `mcp-${instanceId}`,
              label: normalizeDisplayName(displayName),
              description: t('agentBuilder.mcpServerWithToolCount', {
                count: mcpTools.length,
              }),
              icon: 'hub',
              category: 'mcp-server',
              config: {
                instanceId,
                name: mcpServer.name,
                displayName,
                typeId: mcpServer.typeId || undefined,
                allTools: mcpServer.allTools === true,
                tools: mcpTools,
                availableTools: mcpTools,
                isAuthenticated: true,
              },
              inputs: [],
              outputs: ['output'],
              isConfigured: true,
            },
          };
          nodes.push(mcpNode);
          mcpServerNodes.push(mcpNode);
        });
      }

      // 5. Create Agent Core with optimal centered positioning
      const agentPosition = calculateAgentPosition();
      const agentCoreNode: Node<FlowNodeData> = {
        id: 'agent-core-1',
        type: 'flowNode',
        position: agentPosition,
        data: {
          id: 'agent-core-1',
          type: 'agent-core',
          label: normalizeDisplayName(t('agentBuilder.coreNodeTitle')),
          description: t('agentBuilder.agentCoreFlowDescription'),
          icon: 'auto_awesome',
          config: {
            systemPrompt: agent.systemPrompt || t('agentBuilder.defaultSystemPrompt'),
            instructions: agent.instructions ?? '',
            startMessage: agent.startMessage || t('agentBuilder.defaultStartMessage'),
            defaultReasoningEffort: agent.defaultReasoningEffort ?? null,
            sendUserContext: agent.sendUserContext !== false,
            ...(isEngineProfile(agent.engineProfile) ? { engineProfile: agent.engineProfile } : {}),
            ...(Object.keys(toRoleModels(agent.roleModels)).length > 0
              ? { roleModels: toRoleModels(agent.roleModels) }
              : {}),
            ...(agentGatesOf(agent.gates) ? { gates: agentGatesOf(agent.gates) } : {}),
            ...(agent.maxChildren === 0 ? { maxChildren: 0 } : {}),
            ...(agentEnvironmentOf(agent.environment) ? { environment: agentEnvironmentOf(agent.environment) } : {}),
            routing: 'auto',
            allowMultipleLLMs: true,
          },
          inputs: ['input', 'toolsets', 'knowledge', 'llms', 'skills', 'mcpServers'],
          outputs: ['response'],
          isConfigured: true,
        },
      };
      nodes.push(agentCoreNode);

      // 6. Create Chat Response aligned with agent
      const chatResponseNode: Node<FlowNodeData> = {
        id: 'chat-response-1',
        type: 'flowNode',
        position: { x: layout.layers.output.x, y: agentPosition.y },
        data: {
          id: 'chat-response-1',
          type: 'chat-response',
          label: normalizeDisplayName(t('agentBuilder.nodeLabelChatOutput')),
          description: t('agentBuilder.nodeDescChatResponseFlow'),
          icon: 'reply',
          config: { format: 'text' },
          inputs: ['response'],
          outputs: [],
          isConfigured: true,
        },
      };
      nodes.push(chatResponseNode);

      let edgeCounter = 1;

      const edgeStyle = { stroke: FLOW_EDGE.line, strokeWidth: 1.5 };

      edges.push({
        id: `e-input-agent-${(edgeCounter += 1)}`,
        source: 'chat-input-1',
        target: 'agent-core-1',
        sourceHandle: 'message',
        targetHandle: 'input',
        type: 'smoothstep',
        style: edgeStyle,
        animated: false,
      });

      knowledgeNodes.forEach((knowledgeNode) => {
        edges.push({
          id: `e-knowledge-agent-${(edgeCounter += 1)}`,
          source: knowledgeNode.id,
          target: 'agent-core-1',
          sourceHandle: 'context',
          targetHandle: 'knowledge',
          type: 'smoothstep',
          style: edgeStyle,
          animated: false,
        });
      });

      llmNodes.forEach((llmNode) => {
        edges.push({
          id: `e-llm-agent-${(edgeCounter += 1)}`,
          source: llmNode.id,
          target: 'agent-core-1',
          sourceHandle: 'response',
          targetHandle: 'llms',
          type: 'smoothstep',
          style: edgeStyle,
          animated: false,
        });
      });

      toolsetNodes.forEach((toolsetNode) => {
        edges.push({
          id: `e-toolset-agent-${(edgeCounter += 1)}`,
          source: toolsetNode.id,
          target: 'agent-core-1',
          sourceHandle: 'output',
          targetHandle: 'toolsets',
          type: 'smoothstep',
          style: edgeStyle,
          animated: false,
        });
      });

      webSearchNodes.forEach((wsNode) => {
        edges.push({
          id: `e-web-search-agent-${(edgeCounter += 1)}`,
          source: wsNode.id,
          target: 'agent-core-1',
          sourceHandle: 'results',
          targetHandle: 'toolsets',
          type: 'smoothstep',
          style: edgeStyle,
          animated: false,
        });
      });

      skillNodes.forEach((skillNode) => {
        edges.push({
          id: `e-skill-agent-${(edgeCounter += 1)}`,
          source: skillNode.id,
          target: 'agent-core-1',
          sourceHandle: 'output',
          targetHandle: 'skills',
          type: 'smoothstep',
          style: edgeStyle,
          animated: false,
        });
      });

      mcpServerNodes.forEach((mcpNode) => {
        edges.push({
          id: `e-mcp-agent-${(edgeCounter += 1)}`,
          source: mcpNode.id,
          target: 'agent-core-1',
          sourceHandle: 'output',
          targetHandle: 'mcpServers',
          type: 'smoothstep',
          style: edgeStyle,
          animated: false,
        });
      });

      edges.push({
        id: `e-agent-output-${(edgeCounter += 1)}`,
        source: 'agent-core-1',
        target: 'chat-response-1',
        sourceHandle: 'response',
        targetHandle: 'response',
        type: 'smoothstep',
        style: edgeStyle,
        animated: false,
      });

      return { nodes, edges };
    },
    [t]
  );

  return { reconstructFlowFromAgent };
}
