'use client';

import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useRouter } from 'next/navigation';
import { useTranslation } from 'react-i18next';
import {
  ReactFlowProvider,
  useNodesState,
  useEdgesState,
  addEdge,
  type Connection,
  type Edge,
  type Node,
} from '@xyflow/react';
import { Box, Flex, Text, Button, Dialog, Callout, VisuallyHidden, IconButton, Tooltip } from '@radix-ui/themes';
import { AgentPublishIncompleteError, AgentsApi } from '../api';
import { changedFields, extractAgentConfigFromFlow } from './extract-agent-config';
import { useAgentBuilderData } from './hooks/use-agent-builder-data';
import { useAgentBuilderState } from './hooks/use-agent-builder-state';
import { useAgentBuilderNodeTemplates } from './hooks/use-node-templates';
import { useAgentBuilderReconstruction } from './hooks/use-flow-reconstruction';
import { AgentBuilderHeader } from './components/agent-builder-header';
import { ExportAgentDialog } from '../components/export-agent-dialog';
import { ImportNeedsChoice } from '../components/import-needs-choice';
import { clearImportResult, readImportResult, type ImportResult } from '../config-transfer';
import { AgentBuilderSidebar } from './components/agent-builder-sidebar';
import { PaletteResizeHandle, usePaletteWidth } from './components/palette-resize-handle';
import { serviceAgentKnowledgeOptions } from './sidebar-utils';
import { AgentBuilderCanvas } from './components/agent-builder-canvas';
import { SubAgentModelsProvider } from './components/sub-agent-models';
import { DeleteAgentDialog } from '@/app/(main)/chat/sidebar/dialogs';
import { ServiceAccountConfirmDialog } from './components/service-account-confirm-dialog';
import { AgentToolsetCredentialsDialog } from './components/agent-toolset-credentials-dialog';
import { AgentVersionsPanel } from './components/agent-versions-panel';
import { useFeatureFlagsStore, selectAgentHarnessOn } from '@/lib/store/feature-flags-store';
import { VersionNoteDialog } from './components/version-note-dialog';
import { ConfirmationDialog } from '@/app/(main)/workspace/components/confirmation-dialog';
import { hasUnpublishedChanges, nextVersionNumber } from './versions';
import { useWorkspaceDrawerNestedModalHost } from '@/workspace/components/workspace-right-panel';
import type { BuilderSidebarToolset } from '@/app/(main)/toolsets/api';
import type { AgentFormPayload, AgentWebSearchAttachment, FlowNodeData } from './types';
import type { AgentDetail } from '../types';
import type { WebSearchProviderType } from '../../workspace/web-search/types';
import { normalizeDisplayName } from './display-utils';
import { FLOW_EDGE } from './flow-theme';
import { connectionError } from './connection-rules';
import { buildChatHref } from '@/chat/build-chat-url';
import { invalidateModelsForContext } from '@/chat/utils/fetch-models-for-context';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { canConvertToServiceAgent, getAgentBuilderPermissions, isOrgShareLocked } from './agent-builder-permissions';
import { selectRefreshedIsAdmin, useUserStore } from '@/lib/store/user-store';
import { useUserPermission, agentBuilderExtension } from '@/config';
import { toast } from '@/lib/store/toast-store';
import { AgentToolConfirmationBanner } from './components/agent-tool-confirmation-banner';
import { fieldErrorsOf, getUserFacingErrorMessage } from '@/lib/api/api-error';
import { AGENT_NAME_MAX_LENGTH } from '@/app/(main)/agents/agent-name-rules';
import {
  collectActiveToolsetTypeKeysFromNodes,
  type ToolsetTypeKeyFlowNode,
} from './sidebar-toolset-utils';
import { findMcpServersWithoutTools, type McpInstanceIdFlowNode } from './sidebar-mcp-utils';
import { McpLiveServersContext } from './mcp-live-servers';
import { apiToolsetSidebarRow, isApiToolsetNode } from './api-toolset-attachments';
import { ErrorBoundary, ErrorFallback } from '@/app/components/ui/error-boundary';
import { PaletteTapAddContext } from './components/sidebar-draggable-row';
import { MobileBottomSheet } from '@/app/components/ui/mobile-bottom-sheet';
import { touchTarget } from '@/app/components/ui/responsive';
import { useIsBelowDesktop, useIsMobile } from '@/lib/hooks/use-is-mobile';

/** Palette width: comfortable for labels; chrome matches `SecondaryPanel` / chat sidebars. */

const SVC_ACCT_TOOLSET_BLOCK_TOAST_MS = 9000;

// ── Dirty-tracking helpers ───────────────────────────────────────────────────
type CleanSnapshot = {
  nodes: Node[];
  edges: Edge[];
  nodesJson: string;
  edgesJson: string;
  agentName: string;
  shareWithOrg: boolean;
  serviceAccountUserId: string | null;
};

function serializeNodes(nodes: Node[]): string {
  return JSON.stringify(
    [...nodes]
      .sort((a, b) => a.id.localeCompare(b.id))
      .map(({ id, type, data }) => ({ id, type, data }))
  );
}

function serializeEdges(edges: Edge[]): string {
  return JSON.stringify(
    [...edges]
      .sort((a, b) => a.id.localeCompare(b.id))
      .map(({ id, source, target, sourceHandle, targetHandle }) => ({
        id, source, target, sourceHandle, targetHandle,
      }))
  );
}

export function AgentBuilder({ agentKey }: { agentKey: string | null }) {
  const router = useRouter();
  const { t } = useTranslation();
  // ADR-OPS-08: versions, export and import came with the agent harness; off for the org, the builder saves as before.
  const harnessOn = useFeatureFlagsStore(selectAgentHarnessOn);
  const editingKey = agentKey;
  const isMobile = useIsMobile();
  const isBelowDesktop = useIsBelowDesktop();

  const {
    availableTools,
    availableModels,
    availableKnowledgeBases,
    availableSkills,
    activeAgentConnectors,
    configuredConnectors,
    catalogs,
    searchCatalogs,
    loadAllKnowledge,
    toolsets,
    apiToolsets,
    mcpServers,
    mcpServersLoaded,
    loading,
    loadedAgent,
    agentGone,
    retryLoad,
    error,
    setError,
    refreshToolsets,
    refreshMcpServers,
    refreshAgent,
  } = useAgentBuilderData(editingKey);

  const {
    deleteDialogOpen,
    setDeleteDialogOpen,
    nodesToDelete,
    setNodesToDelete,
    edgeDeleteDialogOpen,
    setEdgeDeleteDialogOpen,
    edgeToDelete,
    setEdgeToDelete,
    sidebarOpen,
    setSidebarOpen,
    agentName,
    setAgentName,
    saving,
    setSaving,
    deleting,
    setDeleting,
    success,
    setSuccess,
  } = useAgentBuilderState(loadedAgent?.name || '', !isMobile);

  const [shareWithOrg, setShareWithOrg] = useState(false);

  /**

   * The service account this agent searches knowledge as, by `userId`;

   * null means it searches as its creator, which is the older behaviour

   * and still the default.

   */

  const [serviceAccountUserId, setServiceAccountUserId] = useState<string | null>(null);
  /**
   * What to send for the binding: the new value when it moved, and nothing at
   * all when it did not.
   *
   * Re-sending an unchanged id is not harmless. The server re-resolves any id
   * it is given and refuses an account that has been switched off or removed,
   * so a rename of an agent bound to a disabled account would be rejected —
   * and told it could not find the account, which is not what the edit was
   * about. Saying nothing leaves the binding in place to resume if the
   * account comes back, while chat still refuses it meanwhile.
   */
  const bindingToSend = useCallback(
    (current: AgentDetail | null | undefined): string | null | undefined => {
      const stored = current?.serviceAccountUserId ?? null;
      if (serviceAccountUserId === stored) return undefined;
      return serviceAccountUserId;
    },
    [serviceAccountUserId],
  );
  const [banner, setBanner] = useState<string | null>(null);
  const [showPostUpdateDialog, setShowPostUpdateDialog] = useState(false);
  // OWD-14: the version a publish made, for the dialog that follows it; null when the number is unknown.
  const [publishedVersion, setPublishedVersion] = useState<number | null>(null);
  const [versionsOpen, setVersionsOpen] = useState(false);
  const [exportOpen, setExportOpen] = useState(false);
  // C4.08: what an import left for the importer to choose, pinned until closed.
  const [importResult, setImportResult] = useState<ImportResult | null>(null);
  const [versionsReloadKey, setVersionsReloadKey] = useState(0);
  const [publishDialogOpen, setPublishDialogOpen] = useState(false);
  const [publishError, setPublishError] = useState<string | null>(null);
  const publishModalHost = useWorkspaceDrawerNestedModalHost(versionsOpen);

  // ── Dirty tracking ──────────────────────────────────────────────────────────
  // A snapshot of the last-saved (or initially loaded) state. isDirty is derived
  // by comparing current state against it, so add-then-revert → clean again.
  const [cleanSnapshot, setCleanSnapshot] = useState<CleanSnapshot | null>(null);

  const [serviceAccountConfirmOpen, setServiceAccountConfirmOpen] = useState(false);
  const [serviceAccountCreating, setServiceAccountCreating] = useState(false);
  const [serviceAccountError, setServiceAccountError] = useState<string | null>(null);
  const [agentToolsetDialog, setAgentToolsetDialog] = useState<{
    toolset: BuilderSidebarToolset;
    instanceId: string;
  } | null>(null);
  const [agentDeleteDialogOpen, setAgentDeleteDialogOpen] = useState(false);
  const [isDeletingAgent, setIsDeletingAgent] = useState(false);
  const [agentNameError, setAgentNameError] = useState<string | null>(null);
  const agentNameInputRef = useRef<HTMLInputElement>(null);

  const effectiveAgentKey = loadedAgent?._key ?? editingKey ?? null;
  /** An existing agent is still on its way: the header must not read as a new agent meanwhile. */
  const agentLoading = Boolean(editingKey) && !loadedAgent && loading;
  /** The agent could not be fetched: nothing may be saved, or an empty graph would overwrite it. */
  const agentLoadFailed = Boolean(editingKey) && !loadedAgent && !loading;

  useEffect(() => {
    setImportResult(editingKey ? readImportResult(editingKey) : null);
  }, [editingKey]);

  const closeImportResult = useCallback(() => {
    if (editingKey) clearImportResult(editingKey);
    setImportResult(null);
  }, [editingKey]);

  const { reconstructFlowFromAgent } = useAgentBuilderReconstruction();

  const [nodes, setNodes, onNodesChange] = useNodesState<Node<FlowNodeData>>([]);
  const [edges, setEdges, onEdgesChange] = useEdgesState<Edge>([]);

  const { canPersist, isAgentStructureLocked, isServiceAccountToolsetOrgLocked, isServiceAccount } =
    useMemo(() => getAgentBuilderPermissions(loadedAgent), [loadedAgent]);
  const collectionsNeedBinding = isServiceAccount && !serviceAccountUserId;
  const paletteKnowledge = useMemo(
    () =>
      serviceAgentKnowledgeOptions(configuredConnectors, availableKnowledgeBases, {
        isServiceAccount,
        bound: Boolean(serviceAccountUserId),
      }),
    [configuredConnectors, availableKnowledgeBases, isServiceAccount, serviceAccountUserId]
  );
  // The canvas still renders what the agent already has; only what can be added is narrowed.
  const { nodeTemplates } = useAgentBuilderNodeTemplates(
    availableTools,
    availableModels,
    paletteKnowledge.knowledgeBases,
    paletteKnowledge.connectors,
    availableSkills
  );
  const canAccessServiceAgent = useUserPermission('accessServiceAgent');
  const isAdmin = useUserStore(selectRefreshedIsAdmin);
  const canDeleteAgentPermission = useUserPermission('deleteAgent');
  const canShareAgent = useUserPermission('shareAgent');
  const nameField = agentBuilderExtension.useNameField({
    loadedAgent,
    agentName,
    canEdit: canPersist && !isAgentStructureLocked,
  });

  const paletteDragBlockedMessage = useMemo(() => {
    if (!isAgentStructureLocked) return '';
    return isServiceAccountToolsetOrgLocked
      ? t('agentBuilder.paletteActionBlockedViewOnly')
      : t('agentBuilder.viewerPaletteDragBlocked');
  }, [isAgentStructureLocked, isServiceAccountToolsetOrgLocked, t]);

  useEffect(() => {
    if (!loadedAgent?.mcpServersUnavailable) return;
    toast.warning(t('agentBuilder.mcpServersUnavailable'), {
      description: t('agentBuilder.mcpServersUnavailableHint'),
    });
  }, [loadedAgent?._key, loadedAgent?.mcpServersUnavailable, t]);

  type DeprecatedToolEntry = { fullName: string; toolName: string; toolsetLabel: string };

  const deprecatedToolsFromAgent = useMemo<DeprecatedToolEntry[]>(() => {
    const out: DeprecatedToolEntry[] = [];
    for (const ts of loadedAgent?.toolsets ?? []) {
      const toolsetLabel = ts.instanceName?.trim() || ts.displayName || ts.name;
      for (const tool of ts.tools ?? []) {
        if (tool.deprecated) {
          out.push({ fullName: tool.fullName, toolName: tool.name, toolsetLabel });
        }
      }
    }
    return out;
  }, [loadedAgent]);

  const deprecatedToolsInGraph = useMemo<DeprecatedToolEntry[]>(() => {
    if (deprecatedToolsFromAgent.length === 0) return [];
    const deprecatedFullNames = new Set(deprecatedToolsFromAgent.map((d) => d.fullName));
    const stillPresent = new Set<string>();
    for (const node of nodes) {
      const nt = (node.data?.type as string) ?? '';
      if (!nt.startsWith('toolset-')) continue;
      const c = (node.data?.config ?? {}) as Record<string, unknown>;
      const tools = (c.tools as { fullName?: string }[]) ?? [];
      for (const tool of tools) {
        if (tool.fullName && deprecatedFullNames.has(tool.fullName)) {
          stillPresent.add(tool.fullName);
        }
      }
    }
    return deprecatedToolsFromAgent.filter((d) => stillPresent.has(d.fullName));
  }, [deprecatedToolsFromAgent, nodes]);

  const [deprecatedListExpanded, setDeprecatedListExpanded] = useState(false);
  useEffect(() => {
    setDeprecatedListExpanded(false);
  }, [editingKey]);

  const showDeprecatedBanner = deprecatedToolsInGraph.length > 0;
  const saveBlockedByDeprecatedTools = showDeprecatedBanner;

  const mcpServersWithoutTools = useMemo(() => findMcpServersWithoutTools(nodes, edges), [nodes, edges]);
  const saveBlockedByEmptyMcpServers = mcpServersWithoutTools.length > 0;

  const handleRemoveDeprecatedTools = useCallback(() => {
    const deprecatedFullNames = new Set(deprecatedToolsFromAgent.map((d) => d.fullName));

    // Determine which toolset nodes will become empty and should be deleted.
    const removedNodeIds = new Set<string>();
    for (const node of nodes) {
      const nt = (node.data?.type as string) ?? '';
      if (!nt.startsWith('toolset-')) continue;
      const c = (node.data?.config ?? {}) as Record<string, unknown>;
      const tools = (c.tools as { fullName?: string }[]) ?? [];
      const remaining = tools.filter((tool) => !deprecatedFullNames.has(tool.fullName ?? ''));
      if (remaining.length === 0) removedNodeIds.add(node.id);
    }

    setNodes((nds) =>
      nds
        .filter((node) => !removedNodeIds.has(node.id))
        .map((node) => {
          const nt = (node.data?.type as string) ?? '';
          if (!nt.startsWith('toolset-')) return node;
          const c = (node.data?.config ?? {}) as Record<string, unknown>;
          const cur = (c.tools as { name: string; fullName?: string }[]) ?? [];
          const sel = (c.selectedTools as string[]) ?? [];
          return {
            ...node,
            data: {
              ...node.data,
              config: {
                ...c,
                tools: cur.filter((tool) => !deprecatedFullNames.has(tool.fullName ?? '')),
                selectedTools: sel.filter((s) => {
                  const match = cur.find((tool) => tool.name === s);
                  return !deprecatedFullNames.has(match?.fullName ?? s);
                }),
              },
            },
          };
        })
    );

    if (removedNodeIds.size > 0) {
      setEdges((eds) =>
        eds.filter((e) => !removedNodeIds.has(e.source) && !removedNodeIds.has(e.target))
      );
    }

  }, [deprecatedToolsFromAgent, nodes, setNodes, setEdges]);

  useEffect(() => {
    if (loadedAgent) {
      setShareWithOrg(isServiceAccount ? true : Boolean(loadedAgent.shareWithOrg));
      setServiceAccountUserId(loadedAgent.serviceAccountUserId ?? null);
    }
  }, [loadedAgent, isServiceAccount]);

  useEffect(() => {
    if (loadedAgent?.name) setAgentName(loadedAgent.name);
  }, [loadedAgent?.name, setAgentName]);

  useEffect(() => {
    if (agentName.trim()) setAgentNameError(null);
  }, [agentName]);

  // Auto-dismiss connection error banner after 3.5 s
  useEffect(() => {
    if (!banner) return;
    const t = setTimeout(() => setBanner(null), 3500);
    return () => clearTimeout(t);
  }, [banner]);

  // Auto-dismiss success toast after 4 s
  useEffect(() => {
    if (!success) return;
    const t = setTimeout(() => setSuccess(null), 4000);
    return () => clearTimeout(t);
  }, [success, setSuccess]);

  const prevAgentKeyRef = useRef<string | null>(null);
  useEffect(() => {
    const prev = prevAgentKeyRef.current;
    if (editingKey && prev && prev !== editingKey && !loading) {
      setNodes([]);
      setEdges([]);
    }
    prevAgentKeyRef.current = editingKey;
  }, [editingKey, loading, setNodes, setEdges]);

  const initOnce = useRef(false);
  // Declared before first use (the reset effect below) so the ref is never read ahead of its declaration.
  const historyGuardActive = useRef(false);
  /** Where the person was heading when asked about unsaved changes; null while nothing is asked. */
  const [leavingTo, setLeavingTo] = useState<'back' | 'agents' | null>(null);
  useEffect(() => {
    initOnce.current = false;
    historyGuardActive.current = false;
    setCleanSnapshot(null);
  }, [editingKey]);

  useEffect(() => {
    // Note: we no longer gate initialization on `availableModels.length === 0`.
    // A new agent may start with no LLM node connected — it will use the
    // organization's default model at chat time until one is explicitly added.
    if (loading || nodes.length > 0 || initOnce.current) return;
    // A failed edit load must not start the new-agent graph; a retry fills the canvas instead.
    if (editingKey && !loadedAgent) return;

    const agentSrc = loadedAgent || undefined;
    if (agentSrc) {
      const { nodes: n, edges: e } = reconstructFlowFromAgent(
        { ...agentSrc, knowledge: (agentSrc.knowledge as unknown[]) || [] },
        availableModels,
        availableTools,
        availableKnowledgeBases,
        apiToolsets
      );
      setNodes(n);
      setEdges(e);
      setCleanSnapshot({
        nodes: n,
        edges: e,
        nodesJson: serializeNodes(n),
        edgesJson: serializeEdges(e),
        agentName: agentSrc.name || '',
        shareWithOrg: Boolean(agentSrc.shareWithOrg),
        serviceAccountUserId: agentSrc.serviceAccountUserId ?? null,
      });
      initOnce.current = true;
      return;
    }

    // Brand-new agents never get an LLM auto-attached — the agent core node
    // renders fine without an `llms` edge and falls back to the
    // organization's default LLM at chat time until the user explicitly
    // connects a model.
    const systemPrompt = t('agentBuilder.defaultSystemPrompt');
    const startMessage = t('agentBuilder.defaultStartMessage');

    const initialNodes: Node<FlowNodeData>[] = [
      {
        id: 'chat-input-1',
        type: 'flowNode',
        position: { x: 50, y: 520 },
        data: {
          id: 'chat-input-1',
          type: 'user-input',
          label: t('agentBuilder.nodeLabelChatInput'),
          description: t('agentBuilder.nodeDescUserMessages'),
          icon: 'chat',
          config: { placeholder: t('agentBuilder.chatInputPlaceholder') },
          inputs: [],
          outputs: ['message'],
          isConfigured: true,
        },
      },
      {
        id: 'agent-core-1',
        type: 'flowNode',
        position: { x: 420, y: 120 },
        data: {
          id: 'agent-core-1',
          type: 'agent-core',
          label: normalizeDisplayName(t('agentBuilder.coreNodeTitle')),
          description: t('agentBuilder.coreNodeSubtitle'),
          icon: 'auto_awesome',
          config: {
            systemPrompt,
            instructions: '',
            startMessage,
            routing: 'auto',
            allowMultipleLLMs: true,
          },
          inputs: ['input', 'toolsets', 'knowledge', 'llms', 'skills', 'mcpServers'],
          outputs: ['response'],
          isConfigured: true,
        },
      },
      {
        id: 'chat-response-1',
        type: 'flowNode',
        position: { x: 820, y: 320 },
        data: {
          id: 'chat-response-1',
          type: 'chat-response',
          label: t('agentBuilder.nodeLabelChatOutput'),
          description: t('agentBuilder.nodeDescChatReply'),
          icon: 'reply',
          config: { format: 'text' },
          inputs: ['response'],
          outputs: [],
          isConfigured: true,
        },
      },
    ];

    const initialEdges: Edge[] = [
      {
        id: 'e-input-agent',
        source: 'chat-input-1',
        target: 'agent-core-1',
        sourceHandle: 'message',
        targetHandle: 'input',
        type: 'smoothstep',
        style: { stroke: FLOW_EDGE.line, strokeWidth: 1.5 },
      },
      {
        id: 'e-agent-output',
        source: 'agent-core-1',
        target: 'chat-response-1',
        sourceHandle: 'response',
        targetHandle: 'response',
        type: 'smoothstep',
        style: { stroke: FLOW_EDGE.line, strokeWidth: 1.5 },
      },
    ];

    setNodes(initialNodes);
    setEdges(initialEdges);
    initOnce.current = true;
  }, [
    loading,
    editingKey,
    availableModels,
    availableKnowledgeBases,
    availableTools,
    apiToolsets,
    loadedAgent,
    nodes.length,
    reconstructFlowFromAgent,
    setEdges,
    setNodes,
    t,
  ]);

  // A Collections or Apps group dropped whole stands for every collection or app, not the pages the palette read:
  // read the rest once one is on the canvas, then give the group node the whole list.
  const knowledgeGroupOnCanvas = nodes.some((n) => n.data?.type === 'kb-group' || n.data?.type === 'app-group');
  const knowledgeIncomplete = catalogs.knowledgeBases.hasMore || catalogs.connectors.hasMore;
  useEffect(() => {
    if (knowledgeGroupOnCanvas && knowledgeIncomplete) void loadAllKnowledge();
  }, [knowledgeGroupOnCanvas, knowledgeIncomplete, loadAllKnowledge]);
  useEffect(() => {
    if (!knowledgeGroupOnCanvas) return;
    const groups = new Map(
      nodeTemplates.filter((tmpl) => tmpl.type === 'kb-group' || tmpl.type === 'app-group').map((tmpl) => [tmpl.type, tmpl])
    );
    const listOf = (type: string, config: Record<string, unknown> | undefined) =>
      ((type === 'kb-group' ? config?.knowledgeBases : config?.apps) as unknown[] | undefined)?.length ?? 0;
    setNodes((nds) => {
      let changed = false;
      const next = nds.map((n) => {
        const type = (n.data?.type as string) ?? '';
        const tmpl = groups.get(type);
        if (!tmpl || listOf(type, n.data.config) === listOf(type, tmpl.defaultConfig)) return n;
        changed = true;
        return { ...n, data: { ...n.data, config: { ...n.data.config, ...tmpl.defaultConfig } } };
      });
      return changed ? next : nds;
    });
  }, [knowledgeGroupOnCanvas, nodeTemplates, setNodes]);

  const onConnect = useCallback(
    (connection: Connection) => {
      if (isAgentStructureLocked) return;
      const sourceNode = nodes.find((n) => n.id === connection.source);
      const targetNode = nodes.find((n) => n.id === connection.target);
      const msgKey = connectionError(sourceNode, targetNode, connection);
      if (msgKey) {
        setBanner(t(msgKey));
        return;
      }
      setEdges((eds) =>
        addEdge(
          {
            ...connection,
            id: `e-${connection.source}-${connection.target}-${Date.now()}`,
            type: 'smoothstep',
            style: { stroke: FLOW_EDGE.line, strokeWidth: 1.5 },
          },
          eds
        )
      );
    },
    [isAgentStructureLocked, nodes, setEdges, t]
  );

  const onEdgeDelete = useCallback(
    (id: string) => {
      if (isAgentStructureLocked) return;
      setEdgeToDelete(id);
      setEdgeDeleteDialogOpen(true);
    },
    [isAgentStructureLocked, setEdgeDeleteDialogOpen, setEdgeToDelete]
  );

  // API toolsets don't block a service account: the backend checks they use a shared credential.
  const hasToolsets = useMemo(
    () =>
      nodes.some(
        (n) => String(n.data?.type ?? '').startsWith('toolset-') && !isApiToolsetNode(n.data?.config)
      ),
    [nodes]
  );

  const saWelcomeShownRef = useRef(false);
  useEffect(() => {
    if (saWelcomeShownRef.current || typeof window === 'undefined' || !editingKey) return;
    const q = new URLSearchParams(window.location.search);
    if (q.get('sa') !== '1') return;
    saWelcomeShownRef.current = true;
    setSuccess(t('agentBuilder.serviceAgentCreated'));
    q.delete('sa');
    const path = window.location.pathname;
    const rest = q.toString();
    void router.replace(rest ? `${path}?${rest}` : path);
  }, [editingKey, router, setSuccess]);

  // ── Dirty detection (snapshot comparison) ───────────────────────────────────
  // Compares current state against the clean snapshot on every relevant change.
  // Reverts to false automatically when the user undoes all edits.
  const isDirty = useMemo(() => {
    if (!cleanSnapshot) return false;
    return (
      serializeNodes(nodes) !== cleanSnapshot.nodesJson ||
      serializeEdges(edges) !== cleanSnapshot.edgesJson ||
      agentName.trim() !== cleanSnapshot.agentName ||
      shareWithOrg !== cleanSnapshot.shareWithOrg ||
      serviceAccountUserId !== cleanSnapshot.serviceAccountUserId ||
      nameField.dirty
    );
  }, [nodes, edges, agentName, shareWithOrg, serviceAccountUserId, cleanSnapshot, nameField.dirty]);

  // beforeunload guard: browser tab close / refresh / address-bar navigation.
  useEffect(() => {
    if (!isDirty) return;
    const handler = (e: BeforeUnloadEvent) => {
      e.preventDefault();
    };
    window.addEventListener('beforeunload', handler);
    return () => window.removeEventListener('beforeunload', handler);
  }, [isDirty]);

  // popstate guard: browser back/forward button.
  // When dirty, push a guard entry so the first back press hits it (same URL)
  // and fires popstate without actually leaving the page.
  useEffect(() => {
    if (!isDirty) return;

    if (!historyGuardActive.current) {
      window.history.pushState(null, '');
      historyGuardActive.current = true;
    }

    const handler = () => {
      // Guard against re-entry: the history.back() below queues another
      // popstate that would fire before Next.js unmounts the page.
      if (!historyGuardActive.current) return;
      // Put the guard back, so the next back press is caught too, and ask.
      window.history.pushState(null, '');
      setLeavingTo('back');
    };

    window.addEventListener('popstate', handler);
    return () => window.removeEventListener('popstate', handler);
  }, [isDirty]);

  const leaveUnsaved = () => {
    const to = leavingTo;
    setLeavingTo(null);
    // Only this page and the guard entry are in the tab: there is no page to step back to.
    if (to === 'agents' || window.history.length <= 2) {
      router.push('/agents/');
      return;
    }
    // Past the guard entry and this page's own. The flag comes off first: this fires popstate as well.
    historyGuardActive.current = false;
    window.history.go(-2);
  };

  // Clear the back-stack sentinel when the page becomes clean
  // (e.g., after a successful save or full undo). Without this,
  // the pushed history entry leaks and the user has to press Back twice.
  const prevDirtyRef = useRef(false);
  useEffect(() => {
    if (prevDirtyRef.current && !isDirty && historyGuardActive.current) {
      historyGuardActive.current = false;
      window.history.back();
    }
    prevDirtyRef.current = isDirty;
  }, [isDirty]);

  /** Logical toolset types already on the canvas (legacy: at most one per type). */
  const activeToolsetTypeKeys = useMemo(() => collectActiveToolsetTypeKeysFromNodes(nodes), [nodes]);

  const webSearchNode = useMemo(
    () => nodes.find((n) => n.data?.type === 'web-search') ?? null,
    [nodes],
  );

  const webSearchAttached = useMemo<AgentWebSearchAttachment | null>(() => {
    if (!webSearchNode) return null;
    const cfg = webSearchNode.data.config || {};
    const provider = cfg.provider as string | undefined;
    if (!provider) return null;
    return {
      provider: provider as WebSearchProviderType,
      providerKey: (cfg.providerKey as string) || '',
      providerLabel: (cfg.providerLabel as string) || undefined,
      iconPath: (cfg.iconPath as string) || undefined,
    };
  }, [webSearchNode]);

  const sidebarToolsets = useMemo(
    () => [...toolsets, ...apiToolsets.map(apiToolsetSidebarRow)],
    [toolsets, apiToolsets]
  );

  const saveRef = useRef(false);

  const focusAgentNameInput = useCallback(() => {
    queueMicrotask(() => {
      agentNameInputRef.current?.focus();
    });
  }, []);

  /** Inline error + focus — shared by save, service-account entry, and confirm edge cases. */
  const showInlineAgentNameRequired = useCallback(() => {
    setAgentNameError(t('agentBuilder.nameRequired'));
    focusAgentNameInput();
  }, [focusAgentNameInput, t]);

  const notifyServiceAccountToolsetBlocked = useCallback(() => {
    const converting = Boolean(loadedAgent);
    toast.error(t('agentBuilder.svcAcctRemoveToolsetsTitle'), {
      description: t('agentBuilder.svcAcctRemoveToolsetsDesc', {
        action: converting ? t('agentBuilder.svcAcctConvertAction') : t('agentBuilder.svcAcctCreateAction'),
      }),
      duration: SVC_ACCT_TOOLSET_BLOCK_TOAST_MS,
    });
  }, [loadedAgent, t]);

  const handleRequestServiceAccount = useCallback(() => {
    if (!agentName.trim()) {
      toast.error(t('agentBuilder.nameRequired'), {
        description: t('agentBuilder.svcAcctNameRequired'),
      });
      showInlineAgentNameRequired();
      return;
    }
    if (hasToolsets) {
      notifyServiceAccountToolsetBlocked();
      return;
    }
    setServiceAccountConfirmOpen(true);
  }, [agentName, hasToolsets, notifyServiceAccountToolsetBlocked, showInlineAgentNameRequired, t]);

  /** True when a save may not go ahead; it has then already said why. */
  const blockedSave = useCallback((): boolean => {
    if (!canPersist || agentLoadFailed) return true;
    if (saveBlockedByDeprecatedTools || saveBlockedByEmptyMcpServers) return true;
    if (saveRef.current) return true;
    if (!agentName.trim()) {
      showInlineAgentNameRequired();
      setBanner(null);
      return true;
    }
    if (agentName.trim().length > AGENT_NAME_MAX_LENGTH) {
      setAgentNameError(t('agentBuilder.nameTooLong', { max: AGENT_NAME_MAX_LENGTH }));
      focusAgentNameInput();
      setBanner(null);
      return true;
    }
    return false;
  }, [
    agentLoadFailed,
    agentName,
    canPersist,
    focusAgentNameInput,
    saveBlockedByDeprecatedTools,
    saveBlockedByEmptyMcpServers,
    showInlineAgentNameRequired,
    t,
  ]);

  const flowPayload = useCallback(
    () => ({
      ...extractAgentConfigFromFlow(
        agentName.trim(),
        nodes as Parameters<typeof extractAgentConfigFromFlow>[1],
        edges as Parameters<typeof extractAgentConfigFromFlow>[2],
        loadedAgent,
        shareWithOrg,
        isServiceAccount,
        bindingToSend(loadedAgent)
      ),
      ...nameField.payloadFields(),
    }),
    [agentName, bindingToSend, edges, isServiceAccount, loadedAgent, nameField, nodes, shareWithOrg]
  );

  /** Of what a save would send for an existing agent, only what changed since it was loaded or last saved. */
  const changedOnly = useCallback(
    (config: AgentFormPayload): Partial<AgentFormPayload> => {
      if (!loadedAgent || !cleanSnapshot) return config;
      const before = extractAgentConfigFromFlow(
        cleanSnapshot.agentName,
        cleanSnapshot.nodes as Parameters<typeof extractAgentConfigFromFlow>[1],
        cleanSnapshot.edges as Parameters<typeof extractAgentConfigFromFlow>[2],
        loadedAgent,
        cleanSnapshot.shareWithOrg,
        Boolean(loadedAgent.isServiceAccount)
      );
      return { ...changedFields(before, config), ...nameField.payloadFields() };
    },
    [cleanSnapshot, loadedAgent, nameField]
  );

  const markClean = useCallback(() => {
    setCleanSnapshot({
      nodes,
      edges,
      nodesJson: serializeNodes(nodes),
      edgesJson: serializeEdges(edges),
      agentName: agentName.trim(),
      shareWithOrg,
      serviceAccountUserId,
    });
  }, [agentName, edges, nodes, serviceAccountUserId, shareWithOrg]);

  /** Creates a new agent; creating publishes its version 1. */
  const handleSave = useCallback(async () => {
    if (loadedAgent || blockedSave()) return;
    saveRef.current = true;
    setSaving(true);
    setError(null);
    setBanner(null);
    try {
      const created = await AgentsApi.createAgent(flowPayload(), { ...nameField.requestOptions(), suppressErrorToast: true });
      invalidateModelsForContext(created._key);
      markClean();
      setSuccess(t('agentBuilder.agentCreated'));
      router.replace(`/agents/edit?agentKey=${encodeURIComponent(created._key)}`);
    } catch (e: unknown) {
      // The sentence for the name goes on the name; any other failure is the
      // banner. Neither is also a toast: the requests above suppress it.
      const nameReason = fieldErrorsOf(e).name;
      if (nameReason) {
        setAgentNameError(nameReason);
        focusAgentNameInput();
      } else if (!nameField.handleSaveError(e)) {
        setError(getUserFacingErrorMessage(e, t('agentBuilder.saveFailed')));
      }
    } finally {
      setSaving(false);
      saveRef.current = false;
    }
  }, [blockedSave, flowPayload, focusAgentNameInput, loadedAgent, markClean, nameField, router, setError, setSaving, setSuccess, t]);

  /** OWD-14: saves the edits as the draft; chats keep running the live version. */
  const handleSaveDraft = useCallback(async () => {
    if (!loadedAgent || blockedSave()) return;
    saveRef.current = true;
    setSaving(true);
    setError(null);
    setBanner(null);
    try {
      const updated = await AgentsApi.updateAgent(loadedAgent._key, changedOnly(flowPayload()), {
        ...nameField.requestOptions(),
        suppressErrorToast: true,
        publish: false,
      });
      await refreshAgent(loadedAgent._key, { knownAgent: updated });
      markClean();
      const live = updated?.versioning?.latestVersion ?? loadedAgent.versioning?.latestVersion;
      toast.success(
        !harnessOn
          ? t('agentBuilder.agentUpdated')
          : live
            ? t('agentVersions.draftSaved', { version: live })
            : t('agentVersions.draftSavedNoVersion'),
      );
      setVersionsReloadKey((k) => k + 1);
    } catch (e: unknown) {
      // As on create: the name's sentence goes on the name, anything else is the banner (no toast).
      const nameReason = fieldErrorsOf(e).name;
      if (nameReason) {
        setAgentNameError(nameReason);
        focusAgentNameInput();
      } else if (!nameField.handleSaveError(e)) {
        setError(getUserFacingErrorMessage(e, t('agentVersions.saveDraftFailed')));
      }
    } finally {
      setSaving(false);
      saveRef.current = false;
    }
  }, [blockedSave, changedOnly, flowPayload, focusAgentNameInput, harnessOn, loadedAgent, markClean, nameField, refreshAgent, setError, setSaving, t]);

  const requestPublish = useCallback(() => {
    if (!loadedAgent || blockedSave()) return;
    setPublishError(null);
    setPublishDialogOpen(true);
  }, [blockedSave, loadedAgent]);

  /**
   * OWD-14: publishes the edits as the next version. Edits still in the editor are saved and published in one
   * request; a saved draft is published as it is.
   */
  const handlePublish = useCallback(
    async (note: string) => {
      if (!loadedAgent || saveRef.current) return;
      saveRef.current = true;
      setSaving(true);
      setError(null);
      setPublishError(null);
      setBanner(null);
      try {
        let version: number | null = null;
        let created = true;
        if (isDirty) {
          const updated = await AgentsApi.updateAgent(loadedAgent._key, changedOnly(flowPayload()), {
            ...nameField.requestOptions(),
            suppressErrorToast: true,
            versionNote: note,
          });
          // Agent's model list may have changed — drop the chat-side cache so
          // the next chat view for this agent refetches fresh models.
          invalidateModelsForContext(loadedAgent._key);
          await refreshAgent(loadedAgent._key, { knownAgent: updated });
          markClean();
          version = updated?.versioning?.latestVersion ?? null;
        } else {
          const result = await AgentsApi.publishAgentVersion(loadedAgent._key, note);
          invalidateModelsForContext(loadedAgent._key);
          await refreshAgent(loadedAgent._key);
          version = result?.version?.version ?? null;
          created = result?.created !== false;
        }
        setPublishDialogOpen(false);
        setVersionsReloadKey((k) => k + 1);
        if (!created) {
          toast.info(t('agentVersions.publishUnchanged', { version }));
          return;
        }
        setPublishedVersion(version);
        if (versionsOpen) {
          toast.success(
            version ? t('agentVersions.publishedTitle', { version }) : t('agentVersions.publishedTitleGeneric'),
          );
        } else {
          setShowPostUpdateDialog(true);
        }
      } catch (e: unknown) {
        if (e instanceof AgentPublishIncompleteError) {
          // The edits are saved; only the publish failed, so they stay a draft that Publish can retry.
          await refreshAgent(loadedAgent._key, e.agent ? { knownAgent: e.agent } : undefined);
          markClean();
          setPublishDialogOpen(false);
          setVersionsReloadKey((k) => k + 1);
          setError(t('agentVersions.publishIncomplete'));
        } else if (fieldErrorsOf(e).name) {
          // The name's sentence goes on the name, as on create.
          setPublishDialogOpen(false);
          setAgentNameError(fieldErrorsOf(e).name);
          focusAgentNameInput();
        } else if (!nameField.handleSaveError(e)) {
          setPublishError(getUserFacingErrorMessage(e, t('agentVersions.publishFailed')));
        }
      } finally {
        setSaving(false);
        saveRef.current = false;
      }
    },
    [changedOnly, flowPayload, focusAgentNameInput, isDirty, loadedAgent, markClean, nameField, refreshAgent, setError, setSaving, t, versionsOpen]
  );

  /** OWD-14: a rollback rewrote the draft; load it into the editor in place of the edits it discarded. */
  const handleRolledBack = useCallback(async () => {
    if (!loadedAgent) return;
    invalidateModelsForContext(loadedAgent._key);
    await refreshAgent(loadedAgent._key);
    initOnce.current = false;
    setCleanSnapshot(null);
    setNodes([]);
    setEdges([]);
  }, [loadedAgent, refreshAgent, setEdges, setNodes]);

  const handleConfirmServiceAccount = useCallback(async () => {
    if (loadedAgent && !canPersist) return;
    if (!agentName.trim()) {
      setServiceAccountConfirmOpen(false);
      setServiceAccountError(null);
      toast.error(t('agentBuilder.nameRequired'), {
        description: t('agentBuilder.svcAcctNameRequired'),
      });
      showInlineAgentNameRequired();
      return;
    }
    if (hasToolsets) {
      setServiceAccountConfirmOpen(false);
      setServiceAccountError(null);
      notifyServiceAccountToolsetBlocked();
      return;
    }
    setServiceAccountCreating(true);
    setServiceAccountError(null);
    try {
      const currentAgent = loadedAgent;
      const agentConfig = {
        ...extractAgentConfigFromFlow(
          agentName.trim(),
          nodes as Parameters<typeof extractAgentConfigFromFlow>[1],
          edges as Parameters<typeof extractAgentConfigFromFlow>[2],
          currentAgent ?? null,
          true,
          true,
          bindingToSend(currentAgent)
        ),
        ...nameField.payloadFields(),
      };

      if (currentAgent) {
        const updated = await AgentsApi.updateAgent(currentAgent._key, changedOnly(agentConfig), { ...nameField.requestOptions(), suppressErrorToast: true });
        invalidateModelsForContext(currentAgent._key);
        setServiceAccountConfirmOpen(false);
        await refreshAgent(currentAgent._key, { knownAgent: updated });
        setCleanSnapshot({
          nodes,
          edges,
          nodesJson: serializeNodes(nodes),
          edgesJson: serializeEdges(edges),
          agentName: agentName.trim(),
          shareWithOrg: true,
          serviceAccountUserId,
        });
        setSuccess(t('agentBuilder.serviceAgentConverted'));
      } else {
        const created = await AgentsApi.createAgent(agentConfig, { ...nameField.requestOptions(), suppressErrorToast: true });
        invalidateModelsForContext(created._key);
        setServiceAccountConfirmOpen(false);
        setCleanSnapshot({
          nodes,
          edges,
          nodesJson: serializeNodes(nodes),
          edgesJson: serializeEdges(edges),
          agentName: agentName.trim(),
          shareWithOrg: true,
          serviceAccountUserId,
        });
        router.replace(`/agents/edit?agentKey=${encodeURIComponent(created._key)}&sa=1`);
      }
    } catch (e: unknown) {
      const nameReason = fieldErrorsOf(e).name;
      if (nameReason) {
        setServiceAccountConfirmOpen(false);
        setAgentNameError(nameReason);
        focusAgentNameInput();
        return;
      }
      if (nameField.handleSaveError(e)) {
        setServiceAccountConfirmOpen(false);
        return;
      }
      setServiceAccountError(getUserFacingErrorMessage(e, t('agentBuilder.svcAcctEnableFailed')));
    } finally {
      setServiceAccountCreating(false);
    }
  }, [
    agentName,
    bindingToSend,
    canPersist,
    changedOnly,
    edges,
    serviceAccountUserId,
    hasToolsets,
    loadedAgent,
    nodes,
    notifyServiceAccountToolsetBlocked,
    refreshAgent,
    router,
    setCleanSnapshot,
    setSuccess,
    showInlineAgentNameRequired,
    nameField,
    t,
  ]);

  const confirmDelete = useCallback(async () => {
    if (!nodesToDelete.length || isAgentStructureLocked) return;
    setDeleting(true);
    setNodes((nds) => nds.filter((n) => !nodesToDelete.includes(n.id)));
    setEdges((eds) => eds.filter((e) => !nodesToDelete.includes(e.source) && !nodesToDelete.includes(e.target)));
    setDeleteDialogOpen(false);
    setNodesToDelete([]);
    setDeleting(false);
  }, [
    isAgentStructureLocked,
    nodesToDelete,
    setDeleteDialogOpen,
    setEdges,
    setNodes,
    setDeleting,
  ]);

  const confirmDeleteAgent = useCallback(async () => {
    if (!loadedAgent?._key) return;
    setIsDeletingAgent(true);
    setError(null);
    try {
      await AgentsApi.deleteAgent(loadedAgent._key);
      setAgentDeleteDialogOpen(false);
      router.replace('/agents/');
    } catch (e: unknown) {
      setError(getUserFacingErrorMessage(e, t('agentBuilder.deleteAgentFailed')));
    } finally {
      setIsDeletingAgent(false);
    }
  }, [loadedAgent, router, setError, t]);

  // Look up the labels of the nodes pending deletion for the confirmation dialog.
  const nodeToDeleteLabel = useMemo(() => {
    const labels = nodes.filter((n) => nodesToDelete.includes(n.id)).map((n) => n.data.label);
    return labels.join(', ') || null;
  }, [nodesToDelete, nodes]);

  const tapAddRef = useRef<((data: Record<string, string>) => void) | null>(null);
  const handleTapAdd = useCallback(
    (data: Record<string, string>) => {
      tapAddRef.current?.(data);
      // The sheet covers the canvas on phones; close it so the new node is in view.
      if (isMobile) setSidebarOpen(false);
    },
    [isMobile, setSidebarOpen]
  );

  const handleGoBack = useCallback(() => {
    if (isDirty) {
      setLeavingTo('agents');
      return;
    }
    router.push('/agents/');
  }, [isDirty, router]);

  const nextPublish = nextVersionNumber(loadedAgent?.versioning);
  // Desktop palette width, dragged or keyed at its edge and kept between visits.
  const [paletteWidth, setPaletteWidth] = usePaletteWidth();
  const [paletteResizing, setPaletteResizing] = useState(false);
  const palette = (
    <AgentBuilderSidebar
      open={isMobile || !isBelowDesktop || sidebarOpen}
      inSheet={isMobile}
      onHide={isMobile ? undefined : () => togglePalette(false)}
      width={isBelowDesktop ? '100%' : paletteWidth}
      loading={loading}
      nodeTemplates={nodeTemplates}
      availableSkills={availableSkills}
      configuredConnectors={paletteKnowledge.connectors}
      collectionsNeedBinding={collectionsNeedBinding}
      catalogs={catalogs}
      onSearchCatalogs={searchCatalogs}
      toolsets={sidebarToolsets}
      activeToolsetTypeKeys={activeToolsetTypeKeys}
      toolsetMergeCheckNodes={nodes as ToolsetTypeKeyFlowNode[]}
      refreshToolsets={refreshToolsets}
      mcpServers={mcpServers}
      mcpMergeCheckNodes={nodes as McpInstanceIdFlowNode[]}
      refreshMcpServers={() => refreshMcpServers(effectiveAgentKey, isServiceAccount)}
      onNotify={setBanner}
      agentKey={effectiveAgentKey}
      isServiceAccount={isServiceAccount}
      shareWithOrg={shareWithOrg}
      paletteStructureLocked={isAgentStructureLocked}
      paletteDragBlockedMessage={paletteDragBlockedMessage}
      toolsetsOrgCredentialLocked={isServiceAccountToolsetOrgLocked}
      webSearchAttached={webSearchAttached}
      onManageAgentToolsetCredentials={
        isServiceAccountToolsetOrgLocked
          ? undefined
          : (ts) => {
              if (!effectiveAgentKey) {
                setBanner(t('agentBuilder.saveAsServiceAgentFirst'));
                return;
              }
              if (!ts.instanceId) return;
              setAgentToolsetDialog({ toolset: ts, instanceId: ts.instanceId });
            }
      }
    />
  );
  // Hides or shows the palette and moves focus to the control that undoes it, as the chat sidebar does.
  const togglePalette = (open: boolean) => {
    setSidebarOpen(open);
    requestAnimationFrame(() =>
      document.querySelector<HTMLElement>(`[data-palette-toggle="${open ? 'hide' : 'show'}"]`)?.focus()
    );
  };
  // Phones: a bottom sheet. Tablets: floats over the canvas instead of squeezing it.
  const paletteSlot = isMobile ? (
    <MobileBottomSheet open={sidebarOpen} onOpenChange={setSidebarOpen} title={t('agentBuilder.palette')}>
      {palette}
    </MobileBottomSheet>
  ) : !isBelowDesktop ? (
    // Desktop: stays mounted and slides its width shut, so hiding and showing it is one motion, not a jump.
    <Box
      className="agent-builder-palette-slide"
      data-resizing={paletteResizing || undefined}
      inert={!sidebarOpen}
      style={{ width: sidebarOpen ? paletteWidth : 0 }}
    >
      {palette}
      <PaletteResizeHandle width={paletteWidth} onResize={setPaletteWidth} onDraggingChange={setPaletteResizing} />
    </Box>
  ) : sidebarOpen ? (
    <Box
      style={{
        position: 'absolute',
        top: 0,
        bottom: 0,
        left: 0,
        zIndex: 10,
        width: `min(${paletteWidth}px, 85vw)`,
        display: 'flex',
        boxShadow: 'var(--shadow-4)',
      }}
    >
      {palette}
    </Box>
  ) : null;

  return (
    <ReactFlowProvider>
      <Flex direction="column" style={{ height: '100%', minHeight: 0, overflow: 'hidden' }}>
        <AgentBuilderHeader
          agentName={agentName}
          onOpenInChat={loadedAgent ? () => router.push(buildChatHref({ agentId: loadedAgent._key })) : undefined}
          onAgentNameChange={setAgentName}
          agentNameError={agentNameError}
          agentNameInputRef={agentNameInputRef}
          saving={saving}
          onSave={handleSave}
          onSaveDraft={handleSaveDraft}
          onPublish={requestPublish}
          onOpenVersions={() => setVersionsOpen(true)}
          versioning={loadedAgent?.versioning ?? null}
          versioned={harnessOn}
          unpublished={hasUnpublishedChanges(loadedAgent?.versioning, isDirty)}
          onGoBack={handleGoBack}
          isDirty={isDirty}
          shareWithOrg={shareWithOrg}
          onShareWithOrgChange={setShareWithOrg}
          isFlowStructureLocked={isAgentStructureLocked}
          canPersist={canPersist}
          saveBlockedByDeprecatedTools={saveBlockedByDeprecatedTools}
          saveBlockedReason={saveBlockedByEmptyMcpServers ? t('agentBuilder.mcpServerNeedsToolsTooltip') : undefined}
          isServiceAccount={isServiceAccount}
          serviceAccountUserId={serviceAccountUserId}
          onServiceAccountUserIdChange={canPersist ? setServiceAccountUserId : undefined}
          editing={Boolean(loadedAgent || editingKey)}
          loading={agentLoading || agentLoadFailed}
          onEnableServiceAccount={canPersist && canConvertToServiceAgent(loadedAgent, isAdmin, Boolean(editingKey)) ? handleRequestServiceAccount : undefined}
          canDeleteAgent={Boolean(loadedAgent?.can_delete)}
          onRequestDeleteAgent={() => setAgentDeleteDialogOpen(true)}
          onExport={loadedAgent && harnessOn ? () => setExportOpen(true) : undefined}
          serviceAccountPermissionDenied={!canAccessServiceAgent}
          // Only an administrator picks the account a service agent searches as,
          // and the server refuses anyone else. An unknown admin state reads as
          // no, the same way converting to a service agent does.
          serviceAccountIdentityPermissionDenied={isAdmin !== true}
          deletePermissionDenied={!canDeleteAgentPermission}
          sharePermissionDenied={isOrgShareLocked(loadedAgent, canShareAgent)}
          createdBy={loadedAgent?.createdBy ?? null}
          nameFieldExtra={nameField.nameFieldExtra}
        />

        {importResult ? (
          <Box px="4" py="3" style={{ flexShrink: 0, borderBottom: '1px solid var(--olive-3)', background: 'var(--olive-1)' }}>
            <ImportNeedsChoice result={importResult} configuredModels={availableModels} onChoose={() => setSidebarOpen(true)} onClose={closeImportResult} />
          </Box>
        ) : null}

        {editingKey && loadedAgent && isServiceAccount ? (
          <AgentToolConfirmationBanner agentKey={editingKey} isAdmin={isAdmin} />
        ) : null}

        {((loadedAgent && !canPersist) || error || banner || success || showDeprecatedBanner || saveBlockedByEmptyMcpServers) && (
          <Flex
            direction="column"
            gap="2"
            px="4"
            py="3"
            style={{
              flexShrink: 0,
              borderBottom: '1px solid var(--olive-3)',
              background: 'var(--olive-1)',
            }}
          >
            {loadedAgent && !canPersist ? (
              <Callout.Root color="blue" variant="surface" size="1">
                <Callout.Text style={{ flex: 1, minWidth: 0 }}>
                  {isServiceAccount
                    ? t('chat.viewAgentTooltipServiceAccount')
                    : t('chat.viewAgentTooltipIndividual')}
                </Callout.Text>
              </Callout.Root>
            ) : null}
            {error ? (
              <Callout.Root color="red" variant="surface" size="1">
                <Flex align="start" justify="between" gap="3" wrap="wrap">
                  <Callout.Text style={{ flex: 1, minWidth: 0 }}>{error}</Callout.Text>
                  <Button variant="soft" color="gray" size="1" onClick={() => setError(null)}>
                    {t('agentBuilder.dismiss')}
                  </Button>
                </Flex>
              </Callout.Root>
            ) : null}
            {banner ? (
              <Callout.Root color="amber" variant="surface" size="1">
                <Flex align="start" justify="between" gap="3" wrap="wrap">
                  <Callout.Text style={{ flex: 1, minWidth: 0 }}>{banner}</Callout.Text>
                  <Button variant="soft" color="gray" size="1" onClick={() => setBanner(null)}>
                    {t('common.ok')}
                  </Button>
                </Flex>
              </Callout.Root>
            ) : null}
            {showDeprecatedBanner ? (
              (() => {
                const previewCount = 2;
                const totalCount = deprecatedToolsInGraph.length;
                const hasMoreThanPreview = totalCount > previewCount;
                const displayedTools = deprecatedListExpanded
                  ? deprecatedToolsInGraph
                  : deprecatedToolsInGraph.slice(0, previewCount);
                const remainingCount = totalCount - previewCount;
                const toolsText = displayedTools
                  .map((d) => `${d.toolName} (${d.toolsetLabel})`)
                  .join(', ');
                const toolsWithSuffix =
                  hasMoreThanPreview && !deprecatedListExpanded
                    ? `${toolsText} +${remainingCount}`
                    : toolsText;
                return (
                  <Callout.Root color="amber" variant="surface" size="1">
                    <Flex align="start" justify="between" gap="3" wrap="wrap">
                      <Callout.Text style={{ flex: 1, minWidth: 0 }}>
                        {t('agentBuilder.deprecatedToolsBanner', {
                          count: totalCount,
                          tools: toolsWithSuffix,
                        })}
                        {hasMoreThanPreview ? (
                          <Button
                            type="button"
                            variant="ghost"
                            color="amber"
                            size="1"
                            onClick={() => setDeprecatedListExpanded((v) => !v)}
                            style={{
                              display: 'inline-flex',
                              verticalAlign: 'baseline',
                              height: 'auto',
                              padding: '0 4px',
                              marginLeft: 8,
                            }}
                          >
                            {deprecatedListExpanded
                              ? t('agentBuilder.showLess')
                              : t('agentBuilder.showMore')}
                          </Button>
                        ) : null}
                      </Callout.Text>
                      <Button
                        variant="solid"
                        color="amber"
                        size="1"
                        onClick={handleRemoveDeprecatedTools}
                      >
                        {t('agentBuilder.removeDeprecatedTools')}
                      </Button>
                    </Flex>
                  </Callout.Root>
                );
              })()
            ) : null}
            {saveBlockedByEmptyMcpServers ? (
              <Callout.Root color="amber" variant="surface" size="1">
                <Callout.Text>
                  {t('agentBuilder.mcpServerNeedsToolsBanner', { names: mcpServersWithoutTools.join(', ') })}
                </Callout.Text>
              </Callout.Root>
            ) : null}
            {success ? (
              <Callout.Root color="green" variant="surface" size="1">
                <Flex align="start" justify="between" gap="3" wrap="wrap">
                  <Callout.Text style={{ flex: 1, minWidth: 0 }}>{success}</Callout.Text>
                  <Button variant="soft" color="gray" size="1" onClick={() => setSuccess(null)}>
                    {t('agentBuilder.dismiss')}
                  </Button>
                </Flex>
              </Callout.Root>
            ) : null}
          </Flex>
        )}

        <Flex style={{ flex: 1, minHeight: 0, minWidth: 0, position: 'relative' }}>
          <PaletteTapAddContext.Provider value={isAgentStructureLocked ? null : handleTapAdd}>
            {paletteSlot}
          </PaletteTapAddContext.Provider>
          <SubAgentModelsProvider configuredModels={availableModels}>
          <McpLiveServersContext.Provider value={mcpServersLoaded && !loading ? mcpServers : null}>
            <ErrorBoundary
              resetKeys={[agentKey]}
              fallback={(error, reset) => <ErrorFallback error={error} reset={reset} nested />}
            >
              <AgentBuilderCanvas
                sidebarOpen={sidebarOpen}
                sidebarWidth={paletteWidth}
                nodes={nodes}
                edges={edges}
                onNodesChange={onNodesChange}
                onEdgesChange={onEdgesChange}
                onConnect={onConnect}
                onEdgeDelete={onEdgeDelete}
                setNodes={setNodes}
                setEdges={setEdges}
                nodeTemplates={nodeTemplates}
                configuredConnectors={configuredConnectors}
                activeAgentConnectors={activeAgentConnectors}
                onNodesDelete={(ids) => {
                  setNodesToDelete(ids);
                  setDeleteDialogOpen(true);
                }}
                onError={(m) => setBanner(m)}
                readOnly={isAgentStructureLocked}
                tapAddRef={tapAddRef}
                loadingLabel={agentLoading ? t('agentBuilder.loadingAgent') : undefined}
                mcpDropBlockedMessage={
                  loadedAgent?.mcpServersUnavailable ? t('agentBuilder.mcpServersUnavailableNoDrop') : undefined
                }
              />
            </ErrorBoundary>
          </McpLiveServersContext.Provider>
          </SubAgentModelsProvider>
          {agentLoadFailed ? (
            <Flex
              role="alert"
              direction="column"
              align="center"
              justify="center"
              gap="3"
              p="4"
              style={{
                position: 'absolute',
                inset: 0,
                zIndex: 11,
                textAlign: 'center',
                background: 'var(--agent-flow-canvas-bg)',
              }}
            >
              <MaterialIcon name="error_outline" size={32} color="var(--red-11)" />
              <Text size="3" weight="medium" style={{ color: 'var(--olive-12)' }}>
                {agentGone ? t('chat.agentNotFound.title') : t('agentBuilder.agentLoadFailedTitle')}
              </Text>
              <Text size="2" style={{ color: 'var(--olive-11)', maxWidth: 360 }}>
                {agentGone ? t('chat.agentNotFound.description') : t('agentBuilder.agentLoadFailedDescription')}
              </Text>
              <Flex gap="2" wrap="wrap" justify="center">
                <Button variant="soft" color="gray" onClick={() => router.push('/chat')} style={touchTarget(isMobile)}>
                  {t('chat.backToChat')}
                </Button>
                {agentGone ? null : (
                  <Button onClick={retryLoad} style={touchTarget(isMobile)}>
                  {t('agentBuilder.agentLoadRetry')}
                </Button>
                )}
              </Flex>
            </Flex>
          ) : null}
          {/* The palette hides from its own header; this brings it back, where it was. */}
          {!isMobile && !sidebarOpen ? (
            <Tooltip content={t('agentBuilder.showPalette')} side="right">
              <IconButton
                type="button"
                variant="surface"
                color="gray"
                size="2"
                aria-label={t('agentBuilder.showPalette')}
                data-palette-toggle="show"
                onClick={() => togglePalette(true)}
                style={{ position: 'absolute', top: 12, left: 12, zIndex: 10, boxShadow: 'var(--shadow-2)' }}
              >
                <MaterialIcon name="left_panel_open" size={18} />
              </IconButton>
            </Tooltip>
          ) : null}
          {isMobile && !sidebarOpen ? (
            <IconButton
              type="button"
              size="3"
              radius="full"
              // A viewer who cannot edit still opens the palette to authenticate toolsets.
              aria-label={isAgentStructureLocked ? t('agentBuilder.palette') : t('agentBuilder.addToCanvas')}
              onClick={() => setSidebarOpen(true)}
              style={{
                ...touchTarget(true),
                position: 'absolute',
                right: 'calc(var(--space-4) + env(safe-area-inset-right))',
                bottom: 'calc(var(--space-4) + env(safe-area-inset-bottom))',
                zIndex: 10,
                boxShadow: 'var(--shadow-4)',
              }}
            >
              <MaterialIcon name={isAgentStructureLocked ? 'account_tree' : 'add'} size={24} />
            </IconButton>
          ) : null}
        </Flex>

      </Flex>

      {/* ── Delete node dialog ── */}
      <Dialog.Root open={deleteDialogOpen} onOpenChange={setDeleteDialogOpen}>
        <Dialog.Content style={{ maxWidth: 400 }}>
          <Dialog.Title>{t('agentBuilder.removeNodeTitle')}</Dialog.Title>
          <Text size="2" mb="3">
            {nodeToDeleteLabel
              ? <>{t('agentBuilder.removeNodeWithName', { name: nodeToDeleteLabel })}</>
              : t('agentBuilder.removeNodeFallback')}
          </Text>
          <Flex gap="2" justify="end">
            <Dialog.Close>
              <Button variant="outline" color="gray">
                {t('action.cancel')}
              </Button>
            </Dialog.Close>
            <Button color="red" onClick={confirmDelete} disabled={deleting}>
              {t('agentBuilder.remove')}
            </Button>
          </Flex>
        </Dialog.Content>
      </Dialog.Root>

      {/* ── Delete edge dialog ── */}
      <Dialog.Root
        open={edgeDeleteDialogOpen}
        onOpenChange={(o) => {
          setEdgeDeleteDialogOpen(o);
          if (!o) setEdgeToDelete(null);
        }}
      >
        <Dialog.Content style={{ maxWidth: 400 }}>
          <Dialog.Title>{t('agentBuilder.removeConnectionTitle')}</Dialog.Title>
          <Text size="2" mb="3">
            {t('agentBuilder.removeConnectionDesc')}
          </Text>
          <Flex gap="2" justify="end">
            <Dialog.Close>
              <Button variant="outline" color="gray">
                {t('action.cancel')}
              </Button>
            </Dialog.Close>
            <Button
              color="red"
              onClick={() => {
                if (edgeToDelete) {
                  setEdges((eds) => eds.filter((e) => e.id !== edgeToDelete));
                }
                setEdgeDeleteDialogOpen(false);
                setEdgeToDelete(null);
              }}
            >
              {t('agentBuilder.remove')}
            </Button>
          </Flex>
        </Dialog.Content>
      </Dialog.Root>

      <ServiceAccountConfirmDialog
        open={serviceAccountConfirmOpen}
        agentName={agentName}
        creating={serviceAccountCreating}
        error={serviceAccountError}
        isConverting={Boolean(loadedAgent)}
        onClose={() => {
          setServiceAccountConfirmOpen(false);
          setServiceAccountError(null);
        }}
        onConfirm={handleConfirmServiceAccount}
      />

      {agentToolsetDialog && effectiveAgentKey ? (
        <AgentToolsetCredentialsDialog
          toolset={agentToolsetDialog.toolset}
          instanceId={agentToolsetDialog.instanceId}
          agentKey={effectiveAgentKey}
          onClose={() => {
            setAgentToolsetDialog(null);
            void refreshToolsets(effectiveAgentKey, true);
          }}
          onSuccess={() => {
            void refreshToolsets(effectiveAgentKey, true);
          }}
          onNotify={setBanner}
        />
      ) : null}

      <DeleteAgentDialog
        open={agentDeleteDialogOpen}
        onOpenChange={setAgentDeleteDialogOpen}
        onConfirm={confirmDeleteAgent}
        agentName={agentName.trim() || loadedAgent?.name || ''}
        isDeleting={isDeletingAgent}
      />

      {loadedAgent ? (
        <ExportAgentDialog
          open={exportOpen}
          onOpenChange={setExportOpen}
          agentKey={loadedAgent._key}
          agentName={agentName.trim() || loadedAgent.name || ''}
        />
      ) : null}

      {loadedAgent ? (
        <AgentVersionsPanel
          open={versionsOpen}
          onOpenChange={setVersionsOpen}
          agentKey={loadedAgent._key}
          canEdit={canPersist}
          localEdits={isDirty}
          reloadKey={versionsReloadKey}
          onRequestPublish={requestPublish}
          onRolledBack={handleRolledBack}
        />
      ) : null}

      <VersionNoteDialog
        open={publishDialogOpen}
        onOpenChange={(o) => {
          if (!o && !saving) setPublishDialogOpen(false);
        }}
        title={
          nextPublish
            ? t('agentVersions.publishTitle', { version: nextPublish })
            : t('agentVersions.publishTitleGeneric')
        }
        body={
          nextPublish
            ? t('agentVersions.publishBody', { version: nextPublish })
            : t('agentVersions.publishBodyGeneric')
        }
        noteLabel={t('agentVersions.noteLabel')}
        confirmLabel={t('agentVersions.publish')}
        busyLabel={t('agentVersions.publishing')}
        busy={saving}
        error={publishError}
        onConfirm={(note) => void handlePublish(note)}
        container={versionsOpen ? publishModalHost : null}
      />

      {/* ── Post-update dialog ── */}
      <Dialog.Root open={showPostUpdateDialog} onOpenChange={setShowPostUpdateDialog}>
        <Dialog.Content style={{ maxWidth: 360 }}>
          <VisuallyHidden>
            <Dialog.Title>
              {publishedVersion
                ? t('agentVersions.publishedTitle', { version: publishedVersion })
                : t('agentVersions.publishedTitleGeneric')}
            </Dialog.Title>
          </VisuallyHidden>
          <Flex direction="column" gap="4">
            <Flex align="center" gap="3">
              <Box
                style={{
                  width: 36,
                  height: 36,
                  borderRadius: 'var(--radius-2)',
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'center',
                  background: 'var(--green-3)',
                  border: '1px solid var(--green-6)',
                  flexShrink: 0,
                }}
              >
                <MaterialIcon name="check_circle" size={20} style={{ color: 'var(--green-11)' }} />
              </Box>
              <Box>
                <Text size="3" weight="bold" style={{ color: 'var(--olive-12)', display: 'block', lineHeight: 1.3 }}>
                  {publishedVersion
                    ? t('agentVersions.publishedTitle', { version: publishedVersion })
                    : t('agentVersions.publishedTitleGeneric')}
                </Text>
                <Text size="2" style={{ color: 'var(--olive-11)', display: 'block', lineHeight: 1.4 }}>
                  {t('agentVersions.publishedDesc')}
                </Text>
              </Box>
            </Flex>
            <Flex gap="2" justify="end">
              <Button
                variant="soft"
                color="gray"
                size="2"
                onClick={() => setShowPostUpdateDialog(false)}
              >
                {t('agentBuilder.continueEditing')}
              </Button>
              <Button
                size="2"
                color="jade"
                onClick={() => {
                  setShowPostUpdateDialog(false);
                  if (loadedAgent) router.push(buildChatHref({ agentId: loadedAgent._key }));
                }}
              >
                <Flex align="center" gap="2">
                  <MaterialIcon name="chat" size={16} />
                  {t('agentBuilder.openInChat')}
                </Flex>
              </Button>
            </Flex>
          </Flex>
        </Dialog.Content>
      </Dialog.Root>
      <ConfirmationDialog
        open={leavingTo !== null}
        onOpenChange={(open) => !open && setLeavingTo(null)}
        size="compact"
        returnFocus
        title={t('workspace.general.discardDialog.title')}
        message={t('agentBuilder.unsavedChangesConfirm')}
        confirmLabel={t('workspace.general.discardDialog.confirm')}
        cancelLabel={t('workspace.general.discardDialog.cancel')}
        onConfirm={leaveUnsaved}
      />
    </ReactFlowProvider>
  );
}
