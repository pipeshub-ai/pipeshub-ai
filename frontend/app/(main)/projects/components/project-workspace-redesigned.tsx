'use client';

import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useRouter, usePathname } from 'next/navigation';
import { Box, Button, Callout, DropdownMenu, Flex, IconButton, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { IconMenuItem } from '@/app/components/ui/icon-menu-item';
import { LoadingButton } from '@/app/components/ui/loading-button';
import { UserAvatar } from '@/app/components/ui/user-avatar';
import { ShareSidebar } from '@/app/components/share';
import { ChatInput } from '@/chat/components/chat-input';
import { ChatApi } from '@/chat/api';
import type { AttachmentRef, AppliedFilters } from '@/chat/types';
import { ProjectApi, projectDetailKey } from '@/chat/project-api';
import { noteDetailWrite } from '@/chat/project-detail-writes';
import { writeSwrKey } from '@/lib/api/swr-cache';
import type { ComposerSendExtra } from '@/chat/chat-extension';
import type { MentionNode } from '@/chat/utils/node-mentions';
import { HIDDEN_NODE_TYPE, isHiddenTool, type ProjectDetail, type ProjectKnowledgeScope } from '@/chat/project-types';
import { createProjectShareAdapter } from '@/chat/share-adapter';
import { useChatStore, ASSISTANT_CTX } from '@/chat/store';
import { fetchModelsForContext } from '@/chat/utils/fetch-models-for-context';
import { buildChatHref } from '@/chat/build-chat-url';
import { chatContentColumnStyle } from '@/chat/constants';
import { useProjectScopeHydration } from '@/chat/hooks/use-project-scope-hydration';
import { useNewChatComposerScope } from '@/chat/hooks/use-new-chat-composer-scope';
import { usePendingChatStore } from '@/lib/store/pending-chat-store';
import { chatSlots } from '@/config';
import { toast } from '@/lib/store/toast-store';
import { toastApiFailure } from '@/lib/api/error-toast';
import { isGoneError, isProcessedError } from '@/lib/api/api-error';
import { DeleteProjectDialog, EditProjectDialog, LeaveProjectDialog } from '@/chat/sidebar/dialogs';
import { useIsMobile, useIsBelowDesktop } from '@/lib/hooks/use-is-mobile';
import { useCanHover } from '@/lib/hooks/use-can-hover';
import { touchTarget } from '@/app/components/ui/responsive';
import { useUserStore } from '@/lib/store/user-store';
import { Link } from '@/lib/navigation';
import { SidebarExpandButton } from '@/app/components/sidebar/sidebar-expand-button';
import { ProjectSettingsPanel, type SetupSectionKey } from './settings-panel';
import { ChatDefaultsCard } from './chat-defaults-card';
import { AboutCard } from './about-card';
import { ProjectSharingSettings } from './project-sharing-settings';
import { createSerialSaver } from '../utils/serial-saver';
import { hasDirectMembership } from '../utils/membership';
import { SettingsPageSkeleton } from '@/app/components/data-display/page-skeletons';

interface ProjectWorkspaceRedesignedProps {
  projectId: string;
}

type SuggestionKey = 'summarise' | 'plan' | 'instructions';

function SuggestionPill({ icon, label, onClick }: { icon: string; label: string; onClick: () => void }) {
  return (
    <Button
      variant="surface"
      color="gray"
      size="2"
      onClick={onClick}
    >
      <Flex align="center" gap="2">
        <MaterialIcon name={icon} size={14} color="var(--slate-11)" />
        <Text size="1" weight="medium" style={{ color: 'var(--slate-11)' }}>
          {label}
        </Text>
      </Flex>
    </Button>
  );
}

/**
 * `/projects?projectId=…` — Claude-style two-column workspace. Left column
 * has a composer hero (`chatContentColumnStyle`, matching `/chat`'s new-chat
 * hero) that hands off to `/chat` via the pending-chat buffer. The full
 * conversation list lives in the left app sidebar
 * (`ProjectConversationsSidebar`). Right column has the "Project setup"
 * accordion (Instructions/Files/Connectors/Tools & MCP, plus Members which
 * opens the share drawer), a "Chat defaults" preview when the project has
 * no conversations yet, and an "About" card.
 */
export function ProjectWorkspaceRedesigned({ projectId }: ProjectWorkspaceRedesignedProps) {
  const router = useRouter();
  const pathname = usePathname();
  const { t } = useTranslation();
  const isMobile = useIsMobile();
  const stacked = useIsBelowDesktop();
  const canHover = useCanHover();
  const profile = useUserStore((s) => s.profile);

  const bumpProjectsVersion = useChatStore((s) => s.bumpProjectsVersion);
  const removeProjectFromList = useChatStore((s) => s.removeProjectFromList);
  const upsertProjectInList = useChatStore((s) => s.upsertProjectInList);

  const [project, setProjectRaw] = useState<ProjectDetail | null>(null);

  /** Setter that preserves the computed `role` when the API response omits it. */
  const setProject = useCallback(
    (next: ProjectDetail | null | ((prev: ProjectDetail | null) => ProjectDetail | null)) => {
      setProjectRaw((prev) => {
        const val = typeof next === 'function' ? next(prev) : next;
        if (val && !val.role && prev?.role) {
          return { ...val, role: prev.role };
        }
        return val;
      });
    },
    [],
  );
  const [isLoading, setIsLoading] = useState(true);
  /** `gone`: 403/404, deleted or not this person's to open, shown calmly; `failed`: anything else. */
  const [loadError, setLoadError] = useState<false | 'gone' | 'failed'>(false);
  const [conversationTotal, setConversationTotal] = useState(0);

  const [instructionsDraft, setInstructionsDraft] = useState('');
  const [isEditingInstructions, setIsEditingInstructions] = useState(false);
  const [isSavingInstructions, setIsSavingInstructions] = useState(false);
  const [expandedSetupSection, setExpandedSetupSection] = useState<SetupSectionKey | null>(null);

  const [composerPrefill, setComposerPrefill] = useState<{ text: string; key: number } | null>(null);
  const prefillCounterRef = useRef(0);

  const [isMutating, setIsMutating] = useState(false);
  const [deleteDialogOpen, setDeleteDialogOpen] = useState(false);
  const [isDeleting, setIsDeleting] = useState(false);
  const [shareOpen, setShareOpen] = useState(false);
  const [editOpen, setEditOpen] = useState(false);
  const [leaveOpen, setLeaveOpen] = useState(false);
  const [isLeaving, setIsLeaving] = useState(false);

  // The tool list the user last asked for. Tool toggles can outrun the
  // server, so every PATCH response is merged under this instead of
  // replacing it (see `toolsSaver`).
  const toolsRef = useRef<string[]>([]);
  const confirmedToolsRef = useRef<string[]>([]);

  interface ScopePatch {
    knowledgeScope: ProjectKnowledgeScope;
    appliedFilters: AppliedFilters;
  }
  const scopeRef = useRef<ScopePatch | null>(null);
  const confirmedScopeRef = useRef<ScopePatch | null>(null);
  // Sources the person can't open that they unticked, until a save has removed them. Kept as they untick, not worked
  // out when sending: the list may since have gained one somebody else added, which they never saw.
  const removedSourcesRef = useRef(new Set<string>());
  /** The same for tools that are not the person's own. */
  const removedToolsRef = useRef(new Set<string>());
  /** Edits and finished saves so far, so a reload can tell what has changed here since it was asked for. */
  const changesRef = useRef({ tools: 0, scope: 0, rest: 0 });
  /** Whether a save of the list is under way: what a reload answers may be from before it. */
  const savingRef = useRef({ tools: false, scope: false });
  /** Reloads asked for so far, and the newest one shown. */
  const reloadsRef = useRef({ asked: 0, shown: 0 });
  /** A reload left a list out because it was being edited here: if that edit fails, the list is asked for again. */
  const listLeftOutRef = useRef(false);

  /** Shows `detail` as saved. What is in `changed` stays as it is here (`rest`: all but the lists): it is newer than `detail`. */
  const showDetail = useCallback(
    (detail: ProjectDetail, changed: { tools?: boolean; scope?: boolean; rest?: boolean } = {}) => {
      if (!changed.tools) {
        toolsRef.current = detail.tools ?? [];
        confirmedToolsRef.current = detail.tools ?? [];
      }
      if (!changed.scope) {
        const scope: ScopePatch = {
          knowledgeScope: detail.knowledgeScope ?? { apps: [], kb: [] },
          appliedFilters: detail.appliedFilters ?? { apps: [], kb: [] },
        };
        scopeRef.current = scope;
        confirmedScopeRef.current = scope;
      }
      setProject((prev) => ({
        ...(changed.rest && prev
          ? { ...prev, tools: detail.tools, knowledgeScope: detail.knowledgeScope, appliedFilters: detail.appliedFilters }
          : detail),
        ...(changed.tools && { tools: toolsRef.current }),
        ...(changed.scope && scopeRef.current),
      }));
    },
    [setProject],
  );

  /** After a save the server refused because what this page shows is out of date: show what is saved now. */
  const reloadIfChanged = useCallback(
    async (error: unknown) => {
      // 503: the access check, or a server that stopped answering, may have changed what a source or tool here is sent as.
      const outOfDate = isProcessedError(error) && [409, 503].includes(error.statusCode ?? 0);
      if (!outOfDate && !listLeftOutRef.current) return;
      const before = { ...changesRef.current };
      const reload = ++reloadsRef.current.asked;
      const detail = await ProjectApi.get(projectId, { suppressErrorToast: true }).catch(() => null);
      if (!detail || reload < reloadsRef.current.shown) return;
      reloadsRef.current.shown = reload;
      const tools = savingRef.current.tools || changesRef.current.tools !== before.tools;
      const scope = savingRef.current.scope || changesRef.current.scope !== before.scope;
      listLeftOutRef.current = tools || scope;
      showDetail(detail, { tools, scope, rest: changesRef.current.rest !== before.rest });
    },
    [projectId, showDetail],
  );

  const load = useCallback(async () => {
    setIsLoading(true);
    setLoadError(false);
    removedSourcesRef.current.clear();
    removedToolsRef.current.clear();
    try {
      // Conversation rows render in the left sidebar
      // (`ProjectConversationsSidebar`); only the total is needed here, to keep
      // the projects-list "N chats" badge correct after pin/unpin.
      const [detail, conv] = await Promise.all([
        // A project the person can't open is this page's own calm state, not the client's error toast.
        ProjectApi.get(projectId, { suppressErrorToast: isGoneError }),
        ProjectApi.listConversations(projectId, { page: 1, limit: 1 }, { suppressErrorToast: isGoneError }),
      ]);
      showDetail(detail);
      setInstructionsDraft(detail.instructions ?? '');
      setConversationTotal(conv.pagination.totalCount);
    } catch (error) {
      setLoadError(isGoneError(error) ? 'gone' : 'failed');
      setProject(null);
    } finally {
      setIsLoading(false);
    }
  }, [projectId, showDetail, setProject]);

  useEffect(() => {
    load();
  }, [load]);

  // Every settings edit below calls `setProject(...)`, so the composer's
  // allow-list follows the right-hand cards live.
  useProjectScopeHydration(project);
  useNewChatComposerScope(projectId);

  // The project chat and the project sidebar read this project from the shared
  // cache: keep it equal to what is on screen here, without asking again.
  useEffect(() => {
    if (!project) return;
    noteDetailWrite(projectId);
    writeSwrKey(projectDetailKey(projectId), project);
  }, [project, projectId]);

  // Preload org models so the composer's model pill (and the "Chat defaults"
  // card) aren't empty on a fresh session that never visited /chat first.
  useEffect(() => {
    fetchModelsForContext(ASSISTANT_CTX).catch(() => {});
  }, []);

  const canEdit = project?.role === 'owner' || project?.role === 'editor';
  const isOwner = project?.role === 'owner';
  const isMember =
    (project?.role === 'editor' || project?.role === 'viewer') &&
    hasDirectMembership(project?.members, profile?.userId);
  const isArchived = Boolean(project?.isArchived);

  /** A PATCH response, minus tool or knowledge scope lists that newer local changes have already moved past. */
  const applyServerProject = useCallback(
    (updated: ProjectDetail) => {
      changesRef.current.rest += 1;
      const pendingScope = scopeRef.current;
      setProject({
        ...updated,
        tools: toolsRef.current,
        ...(pendingScope
          ? {
              knowledgeScope: pendingScope.knowledgeScope,
              appliedFilters: pendingScope.appliedFilters,
            }
          : {}),
      });
    },
    [setProject],
  );
  const shareAdapter = useMemo(
    () => (project && isOwner ? createProjectShareAdapter(project) : null),
    [project, isOwner],
  );

  const handleSaveInstructions = useCallback(async () => {
    if (!project) return;
    setIsSavingInstructions(true);
    try {
      const updated = await ProjectApi.update(projectId, {
        instructions: instructionsDraft.trim(),
      });
      applyServerProject(updated);
      setInstructionsDraft(updated.instructions ?? '');
      setIsEditingInstructions(false);
    } catch (error) {
      toastApiFailure(error, t('chat.projects.workspace.saveInstructionsFailed'));
    } finally {
      setIsSavingInstructions(false);
    }
  }, [project, projectId, instructionsDraft, applyServerProject, t]);

  const handleKbCreated = useCallback((kbId: string) => {
    changesRef.current.rest += 1;
    setProject((prev) => (prev ? { ...prev, linkedKnowledgeBaseId: kbId } : prev));
  }, []);

  const scopeSaver = useMemo(
    () =>
      createSerialSaver<ScopePatch, ProjectDetail>({
        save: async (patch) => {
          const removeSources = [...removedSourcesRef.current];
          savingRef.current.scope = true;
          const updated = await ProjectApi.update(projectId, {
            ...patch,
            ...(removeSources.length > 0 && { removeSources }),
          }).finally(() => {
            savingRef.current.scope = false;
          });
          changesRef.current.scope += 1;
          for (const id of removeSources) removedSourcesRef.current.delete(id);
          confirmedScopeRef.current = {
            knowledgeScope: updated.knowledgeScope ?? { apps: [], kb: [] },
            appliedFilters: updated.appliedFilters ?? { apps: [], kb: [] },
          };
          return updated;
        },
        onSaved: (updated) => {
          const savedScope: ScopePatch = {
            knowledgeScope: updated.knowledgeScope ?? { apps: [], kb: [] },
            appliedFilters: updated.appliedFilters ?? { apps: [], kb: [] },
          };
          confirmedScopeRef.current = savedScope;
          scopeRef.current = savedScope;
          setProject((prev) =>
            prev
              ? {
                  ...prev,
                  knowledgeScope: savedScope.knowledgeScope,
                  appliedFilters: savedScope.appliedFilters,
                }
              : prev,
          );
        },
        onError: (error, value) => {
          const fallback = confirmedScopeRef.current;
          scopeRef.current = fallback;
          removedSourcesRef.current.clear();
          setProject((prev) =>
            prev && fallback
              ? {
                  ...prev,
                  knowledgeScope: fallback.knowledgeScope,
                  appliedFilters: fallback.appliedFilters,
                }
              : prev,
          );
          const hadConnectorChange =
            JSON.stringify(value.knowledgeScope.apps) !==
            JSON.stringify(fallback?.knowledgeScope.apps);
          toastApiFailure(
            error,
            hadConnectorChange
              ? t('chat.projects.workspace.updateConnectorsFailed')
              : t('chat.projects.workspace.updateCollectionsFailed', {
                  defaultValue: 'Failed to update collections',
                }),
          );
          void reloadIfChanged(error);
        },
      }),
    [projectId, setProject, reloadIfChanged, t],
  );

  const handleScopeChange = useCallback(
    (patch: ScopePatch) => {
      changesRef.current.scope += 1;
      const kept = new Set(patch.knowledgeScope.records);
      for (const id of kept) removedSourcesRef.current.delete(id);
      for (const node of scopeRef.current?.appliedFilters.records ?? []) {
        if (node.nodeType === HIDDEN_NODE_TYPE && !kept.has(node.id)) removedSourcesRef.current.add(node.id);
      }
      scopeRef.current = patch;
      setProject((prev) =>
        prev
          ? {
              ...prev,
              knowledgeScope: patch.knowledgeScope,
              appliedFilters: patch.appliedFilters,
            }
          : prev,
      );
      void scopeSaver.push(patch);
    },
    [setProject, scopeSaver],
  );

  const handleConnectorsChange = handleScopeChange;
  const handleCollectionsChange = handleScopeChange;

  const toolsSaver = useMemo(
    () =>
      createSerialSaver<string[], ProjectDetail>({
        save: async (tools) => {
          const removeTools = [...removedToolsRef.current];
          savingRef.current.tools = true;
          const updated = await ProjectApi.update(projectId, {
            tools,
            ...(removeTools.length > 0 && { removeTools }),
          }).finally(() => {
            savingRef.current.tools = false;
          });
          changesRef.current.tools += 1;
          for (const tool of removeTools) removedToolsRef.current.delete(tool);
          confirmedToolsRef.current = updated.tools ?? [];
          return updated;
        },
        onSaved: (updated) => {
          confirmedToolsRef.current = updated.tools ?? [];
          toolsRef.current = updated.tools ?? [];
          applyServerProject(updated);
        },
        onError: (error) => {
          toolsRef.current = confirmedToolsRef.current;
          removedToolsRef.current.clear();
          setProject((prev) => (prev ? { ...prev, tools: confirmedToolsRef.current } : prev));
          toastApiFailure(error, t('chat.projects.workspace.updateToolsFailed'));
          void reloadIfChanged(error);
        },
      }),
    [projectId, setProject, applyServerProject, reloadIfChanged, t],
  );

  const handleToolsChange = useCallback(
    (update: (previous: string[]) => string[]) => {
      changesRef.current.tools += 1;
      const next = update(toolsRef.current);
      for (const tool of toolsRef.current) {
        if (isHiddenTool(tool) && !next.includes(tool)) removedToolsRef.current.add(tool);
      }
      toolsRef.current = next;
      setProject((prev) => (prev ? { ...prev, tools: next } : prev));
      void toolsSaver.push(next);
    },
    [setProject, toolsSaver],
  );

  const handleTogglePin = useCallback(async () => {
    if (!project || isMutating) return;
    setIsMutating(true);
    try {
      const updated = project.isPinned
        ? await ProjectApi.unpin(projectId)
        : await ProjectApi.pin(projectId);
      applyServerProject(updated);
      upsertProjectInList({ ...updated, conversationCount: conversationTotal });
    } catch (error) {
      toastApiFailure(error, t('chat.projects.workspace.updatePinFailed'));
    } finally {
      setIsMutating(false);
    }
  }, [project, projectId, isMutating, conversationTotal, upsertProjectInList, applyServerProject, t]);

  const handleToggleArchive = useCallback(async () => {
    if (!project || isMutating) return;
    setIsMutating(true);
    try {
      const wasArchived = project.isArchived;
      const updated = wasArchived
        ? await ProjectApi.unarchive(projectId)
        : await ProjectApi.archive(projectId);
      applyServerProject(updated);
      bumpProjectsVersion();
      toast.success(wasArchived ? t('chat.projects.restoreSuccess') : t('chat.projects.archiveSuccess'));
    } catch (error) {
      toastApiFailure(error, t('chat.projects.workspace.updateArchiveFailed'));
    } finally {
      setIsMutating(false);
    }
  }, [project, projectId, isMutating, bumpProjectsVersion, applyServerProject, t]);

  const handleConfirmLeave = useCallback(async () => {
    const myUserId = profile?.userId;
    if (!myUserId) {
      toast.error(t('chat.projects.leaveDialog.failed'));
      return;
    }
    setIsLeaving(true);
    try {
      const { removed } = await ProjectApi.leave(projectId, myUserId);
      if (!removed) {
        setLeaveOpen(false);
        toast.error(t('chat.projects.leaveDialog.inherited'));
        return;
      }
      removeProjectFromList(projectId);
      setLeaveOpen(false);
      toast.success(t('chat.projects.leaveDialog.left'));
      router.push('/projects/');
    } catch (error) {
      toastApiFailure(error, t('chat.projects.leaveDialog.failed'));
    } finally {
      setIsLeaving(false);
    }
  }, [profile?.userId, projectId, removeProjectFromList, router, t]);

  const handleDetailsSaved = useCallback(
    (updated: ProjectDetail) => {
      applyServerProject(updated);
      upsertProjectInList({ ...updated, tools: toolsRef.current, conversationCount: conversationTotal });
    },
    [applyServerProject, upsertProjectInList, conversationTotal],
  );

  const handleConfirmDelete = useCallback(async () => {
    setIsDeleting(true);
    try {
      await ProjectApi.remove(projectId);
      removeProjectFromList(projectId);
      setDeleteDialogOpen(false);
      router.push('/projects/');
    } catch (error) {
      toastApiFailure(error, t('chat.projects.deleteDialog.failed'));
    } finally {
      setIsDeleting(false);
    }
  }, [projectId, removeProjectFromList, router, t]);

  const handleShareSuccess = useCallback(async () => {
    try {
      const refreshed = await ProjectApi.get(projectId);
      applyServerProject(refreshed);
    } catch (error) {
      toastApiFailure(error, t('chat.projects.workspace.shareRefreshFailed'));
    }
  }, [projectId, applyServerProject, t]);

  // ── Composer: hands the message off to /chat via the pending-chat buffer ──
  const projectComposer = chatSlots.useProjectComposer(projectId);
  const handleSend = useCallback(
    (message: string, attachments?: AttachmentRef[], nodes?: MentionNode[], extra?: ComposerSendExtra) => {
      if (!message.trim() && (!attachments || attachments.length === 0)) return;
      // The server refuses new chats in an archived project; keep the draft.
      if (isArchived) {
        toast.error(t('chat.projects.archivedNoNewChats'));
        return false;
      }
      const composerExtra = projectComposer.sendExtra();
      const picked = useChatStore.getState();
      const narrowed =
        picked.projectScope?.projectId === projectId &&
        (picked.projectKnowledgeScope !== null || picked.projectStreamTools !== null);
      usePendingChatStore.getState().setPending({
        message,
        attachments,
        extra: composerExtra ? { ...extra, ...composerExtra } : extra,
        ...(nodes && nodes.length > 0 ? { mentions: nodes } : {}),
        ...(narrowed ? { projectPick: { knowledge: picked.projectKnowledgeScope, tools: picked.projectStreamTools } } : {}),
        pageContext: {},
        referrerPage: pathname,
      });
      router.push(buildChatHref({ projectId }));
    },
    [projectId, pathname, router, isArchived, t, projectComposer],
  );

  const handleUploadFile = useCallback(async (file: File, signal: AbortSignal): Promise<AttachmentRef> => {
    const refs = await ChatApi.uploadAttachments([file], { conversationId: null, signal });
    const ref = refs[0];
    if (!ref) throw new Error('Upload returned no attachment ref');
    return ref;
  }, []);

  const handleDeleteFile = useCallback((recordId: string) => {
    ChatApi.deleteAttachment(recordId, {}).catch(() => {});
  }, []);

  // ── Quick-start suggestion pills ────────────────────────────────────────
  const handleSuggestionClick = useCallback(
    (key: SuggestionKey) => {
      if (key === 'instructions') {
        // The instructions are literally the "Project setup" row below —
        // jump straight into editing it instead of prefilling the composer.
        setExpandedSetupSection('instructions');
        if (canEdit) {
          setInstructionsDraft(project?.instructions ?? '');
          setIsEditingInstructions(true);
        }
        return;
      }
      const text =
        key === 'summarise'
          ? t('chat.projects.workspace.suggestSummariseDocumentPrompt', {
              defaultValue: "Summarize the most important document in this project's files.",
            })
          : t('chat.projects.workspace.suggestPlanWorkPrompt', {
              defaultValue: 'Help me plan a piece of work for this project. Break it down into concrete next steps.',
            });
      prefillCounterRef.current += 1;
      setComposerPrefill({ text, key: prefillCounterRef.current });
    },
    [canEdit, project],
  );

  if (isLoading) {
    return (
      <SettingsPageSkeleton />
    );
  }

  if (loadError === 'gone') {
    return (
      <Flex direction="column" align="center" gap="3" style={{ width: '100%', padding: 'var(--space-8) var(--space-4)', textAlign: 'center' }}>
        <MaterialIcon name="folder_off" size={32} color="var(--slate-11)" />
        <Text size="3" weight="medium" style={{ color: 'var(--slate-12)' }}>
          {t('chat.projects.unavailable')}
        </Text>
        <Text size="2" style={{ color: 'var(--slate-11)' }}>
          {t('chat.projects.unavailableBody')}
        </Text>
        <Button asChild variant="soft" color="gray">
          <Link href="/projects/">{t('chat.projects.backToProjects')}</Link>
        </Button>
      </Flex>
    );
  }

  if (loadError || !project) {
    return (
      <Flex direction="column" align="center" style={{ width: '100%', padding: 'var(--space-6) 0' }}>
        <Text size="2" style={{ color: 'var(--red-11)' }}>
          {t('chat.projects.workspace.failedToLoad')}
        </Text>
      </Flex>
    );
  }

  return (
    <Flex direction="column" style={{ width: '100%', height: '100%', minHeight: 0, overflow: 'hidden' }}>
      {/* Breadcrumb bar */}
      <Flex
        align="center"
        justify="between"
        gap="3"
        style={{
          padding: stacked ? 'var(--space-3) var(--space-4)' : 'var(--space-3) var(--space-6)',
          borderBottom: '1px solid var(--olive-3)',
          flexShrink: 0,
        }}
      >
        <Flex align="center" gap="2" style={{ minWidth: 0 }}>
          <SidebarExpandButton placement="inline" />
          <Link
            href="/projects/"
            style={{ display: 'flex', alignItems: 'center', gap: 4, textDecoration: 'none', flexShrink: 0 }}
          >
            <MaterialIcon name="chevron_left" size={18} color="var(--slate-11)" />
            <Text size="2" style={{ color: 'var(--slate-11)' }}>
              {t('projects.pageTitle')}
            </Text>
          </Link>
          <Text size="2" style={{ color: 'var(--slate-11)' }}>
            /
          </Text>
          <Text
            size="2"
            weight="medium"
            style={{ color: 'var(--slate-12)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}
          >
            {project.name}
          </Text>
        </Flex>

        <Flex align="center" gap="2" style={{ flexShrink: 0 }}>
          {/* Phones move Share into the menu so the project name keeps room. */}
          {isOwner && !isMobile && (
            <LoadingButton size="1" variant="soft" color="gray" className="touch-hit" onClick={() => setShareOpen(true)}>
              <Flex align="center" gap="1">
                <MaterialIcon name="ios_share" size={14} />
                {t('chat.projects.workspace.share')}
              </Flex>
            </LoadingButton>
          )}
          <DropdownMenu.Root>
            <DropdownMenu.Trigger>
              <IconButton
                type="button"
                className="touch-hit"
                variant="ghost"
                color="gray"
                size="2"
                aria-label={t('projects.actionsLabel')}
                style={{ margin: 0, ...touchTarget(!canHover) }}
              >
                <MaterialIcon name="more_horiz" size={20} color="var(--slate-11)" />
              </IconButton>
            </DropdownMenu.Trigger>
            <DropdownMenu.Content align="end">
              {isOwner && isMobile && (
                <IconMenuItem icon="ios_share" onClick={() => setShareOpen(true)}>
                  {t('chat.projects.workspace.share')}
                </IconMenuItem>
              )}
              <IconMenuItem icon={project.isPinned ? 'keep_off' : 'keep'} onClick={() => void handleTogglePin()} disabled={isMutating}>
                {project.isPinned ? t('chat.projects.unpinProject') : t('chat.projects.pinProject')}
              </IconMenuItem>
              {canEdit && !isArchived && (
                <IconMenuItem icon="edit" onClick={() => setEditOpen(true)}>
                  {t('chat.projects.editDetails')}
                </IconMenuItem>
              )}
              {isOwner && (
                <IconMenuItem
                  icon={project.isArchived ? 'unarchive' : 'archive'}
                  onClick={() => void handleToggleArchive()}
                  disabled={isMutating}
                >
                  {project.isArchived ? t('chat.projects.unarchiveProject') : t('chat.projects.archiveProject')}
                </IconMenuItem>
              )}
              {isMember && (
                <IconMenuItem icon="logout" color="red" onClick={() => setLeaveOpen(true)}>
                  {t('chat.projects.leaveProject')}
                </IconMenuItem>
              )}
              {isOwner && (
                <IconMenuItem icon="delete" color="red" onClick={() => setDeleteDialogOpen(true)}>
                  {t('chat.projects.deleteProject')}
                </IconMenuItem>
              )}
            </DropdownMenu.Content>
          </DropdownMenu.Root>
          <Link href="/workspace/profile/" aria-label={t('workspace.sidebar.nav.profile')} style={{ lineHeight: 0, textDecoration: 'none' }}>
            <UserAvatar
              fullName={profile?.fullName}
              firstName={profile?.firstName}
              lastName={profile?.lastName}
              email={profile?.email}
              src={profile?.avatarUrl}
              size={28}
              radius="small"
            />
          </Link>
        </Flex>
      </Flex>

      {/* Two-column body */}
      <Flex
        direction={stacked ? 'column' : 'row'}
        gap="6"
        className="no-scrollbar"
        style={{
          flex: 1,
          minHeight: 0,
          overflow: stacked ? 'auto' : 'hidden',
          padding: isMobile ? 'var(--space-4)' : 'var(--space-6)',
        }}
      >
        {/* Left column — leftover space is 40% above / 60% below the composer. */}
        <Flex
          direction="column"
          align="center"
          className="no-scrollbar"
          style={{
            // Stacked, it takes its content height, so Project setup follows the composer without a gap.
            flex: stacked ? '0 0 auto' : '1 1 60%',
            minWidth: 0,
            minHeight: 0,
            height: stacked ? undefined : '100%',
            overflowY: stacked ? undefined : 'auto',
          }}
        >
          {!stacked && <Box style={{ flex: 4, minHeight: 0 }} />}
          <Box
            style={{
              ...chatContentColumnStyle(),
              // Stacked, the page already pads; the chat gutter would push the hero in past the cards below.
              ...(stacked ? { paddingLeft: 0, paddingRight: 0 } : {}),
              width: '100%',
              flexShrink: 0,
            }}
          >
            {isArchived && (
              <Callout.Root color="amber" variant="soft" size="1" role="status" style={{ marginBottom: 'var(--space-4)' }}>
                <Callout.Icon>
                  <MaterialIcon name="archive" size={16} />
                </Callout.Icon>
                <Flex align="center" justify="between" gap="3" wrap="wrap" style={{ width: '100%' }}>
                  <Callout.Text size="2">
                    {isOwner ? t('chat.projects.archivedBanner') : t('chat.projects.archivedBannerMember')}
                  </Callout.Text>
                  {isOwner && (
                    <Button size="1" variant="soft" color="amber" disabled={isMutating} onClick={() => void handleToggleArchive()}>
                      {t('chat.projects.unarchiveProject')}
                    </Button>
                  )}
                </Flex>
              </Callout.Root>
            )}
            <Flex direction="column" gap="1" style={{ marginBottom: 'var(--space-5)' }}>
              <Text as="p" size="6" weight="medium" style={{ color: 'var(--slate-12)' }}>
                {t('chat.projects.workspace.heroTitle', { defaultValue: 'What should we work on?' })}
              </Text>
              <Text size="2" style={{ color: 'var(--slate-11)' }}>
                {t('chat.projects.workspace.heroSubtitle', {
                  defaultValue: "Every chat you start here inherits this project's instructions, files and tools.",
                })}
              </Text>
              {project.description?.trim() ? (
                <Text
                  as="p"
                  size="2"
                  style={{
                    color: 'var(--slate-12)',
                    whiteSpace: 'pre-wrap',
                    overflowWrap: 'anywhere',
                    marginTop: 'var(--space-2)',
                  }}
                >
                  {project.description.trim()}
                </Text>
              ) : (
                canEdit && !isArchived && (
                  <Button
                    size="1"
                    variant="ghost"
                    color="gray"
                    onClick={() => setEditOpen(true)}
                    // Pulled out by its padding, so the icon starts under the heading's first letter
                    style={{ alignSelf: 'flex-start', margin: 'var(--space-2) 0 0 calc(var(--space-2) * -1)' }}
                  >
                    <MaterialIcon name="add" size={14} />
                    {t('chat.projects.workspace.addDescription')}
                  </Button>
                )
              )}
            </Flex>
            <Box
              inert={isArchived || undefined}
              aria-disabled={isArchived || undefined}
              style={isArchived ? { opacity: 0.5, pointerEvents: 'none' } : undefined}
            >
              {projectComposer.accessories}
              <ChatInput
                variant="full"
                startsNewChat
                onSend={handleSend}
                onUploadFile={handleUploadFile}
                onDeleteFile={handleDeleteFile}
                prefill={composerPrefill}
              />
            </Box>
            <Flex
              gap="2"
              wrap="wrap"
              inert={isArchived || undefined}
              style={{ marginTop: 'var(--space-3)', ...(isArchived ? { opacity: 0.5 } : {}) }}
            >
              <SuggestionPill
                icon="description"
                label={t('chat.projects.workspace.suggestSummariseDocument', {
                  defaultValue: 'Summarise a document',
                })}
                onClick={() => handleSuggestionClick('summarise')}
              />
              <SuggestionPill
                icon="checklist"
                label={t('chat.projects.workspace.suggestPlanWork', { defaultValue: 'Plan a piece of work' })}
                onClick={() => handleSuggestionClick('plan')}
              />
              {canEdit && (
                <SuggestionPill
                  icon="sync_alt"
                  label={t('chat.projects.workspace.suggestWriteInstructions', {
                    defaultValue: 'Write the project instructions',
                  })}
                  onClick={() => handleSuggestionClick('instructions')}
                />
              )}
            </Flex>
          </Box>
          {!stacked && <Box style={{ flex: 6, minHeight: 0 }} />}
        </Flex>

        {/* Right column */}
        <Box
          className="no-scrollbar"
          style={{
            flex: stacked ? '0 0 auto' : '0 0 300px',
            width: stacked ? '100%' : 300,
            minHeight: 0,
            height: stacked ? undefined : '100%',
            overflowY: stacked ? undefined : 'auto',
          }}
        >
          <Flex direction="column" gap="4">
            <Box data-tour="project-side">
              <ProjectSettingsPanel
                project={project}
                canEdit={canEdit}
                isOwner={isOwner}
                expandedSection={expandedSetupSection}
                onExpandedSectionChange={setExpandedSetupSection}
                instructionsDraft={instructionsDraft}
                isEditingInstructions={isEditingInstructions}
                isSavingInstructions={isSavingInstructions}
                onInstructionsDraftChange={setInstructionsDraft}
                onStartEditInstructions={() => {
                  // Not the text of when the page was opened: a reload may have brought another person's.
                  setInstructionsDraft(project.instructions ?? '');
                  setIsEditingInstructions(true);
                }}
                onCancelEditInstructions={() => {
                  setInstructionsDraft(project.instructions ?? '');
                  setIsEditingInstructions(false);
                }}
                onSaveInstructions={() => void handleSaveInstructions()}
                onKbCreated={handleKbCreated}
                onConnectorsChange={(patch) => void handleConnectorsChange(patch)}
                onCollectionsChange={(patch) => void handleCollectionsChange(patch)}
                onToolsChange={handleToolsChange}
                onOpenShare={() => setShareOpen(true)}
              />
            </Box>
            <ChatDefaultsCard />
            <AboutCard project={project} isOwner={isOwner} onOpenShare={() => setShareOpen(true)} />
          </Flex>
        </Box>
      </Flex>

      {shareAdapter && (
        <ShareSidebar
          open={shareOpen}
          onOpenChange={setShareOpen}
          adapter={shareAdapter}
          onShareSuccess={() => void handleShareSuccess()}
          headerContent={<ProjectSharingSettings project={project} onUpdated={handleDetailsSaved} />}
        />
      )}

      <EditProjectDialog open={editOpen} onOpenChange={setEditOpen} project={project} onSaved={handleDetailsSaved} />

      <LeaveProjectDialog
        open={leaveOpen}
        onOpenChange={setLeaveOpen}
        projectName={project.name}
        onConfirm={handleConfirmLeave}
        isLeaving={isLeaving}
      />

      <DeleteProjectDialog
        open={deleteDialogOpen}
        onOpenChange={setDeleteDialogOpen}
        onConfirm={handleConfirmDelete}
        isDeleting={isDeleting}
        projectName={project.name}
      />
    </Flex>
  );
}
