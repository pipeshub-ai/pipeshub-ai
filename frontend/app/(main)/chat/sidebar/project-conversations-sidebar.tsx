'use client';

import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { usePathname, useRouter, useSearchParams } from 'next/navigation';
import { Flex, Text } from '@radix-ui/themes';
import { useShallow } from 'zustand/react/shallow';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { ChatStarIcon } from '@/app/components/ui/chat-star-icon';
import { SidebarBase, ICON_SIZE_DEFAULT } from '@/app/components/sidebar';
import { useMobileSidebarStore } from '@/lib/store/mobile-sidebar-store';
import { useIsBelowDesktop } from '@/lib/hooks/use-is-mobile';
import { useUserStore } from '@/lib/store/user-store';
import {
  useChatStore,
  type ProjectRail,
  type ProjectRailLists,
  type ProjectRailSection,
} from '@/chat/store';
import { isGoneError } from '@/lib/api/api-error';
import { usePendingForSidebar } from './use-pending-for-sidebar';
import {
  ProjectApi,
  type ProjectConversationSection,
  type ProjectConversationsResult,
  projectDetailKey,
} from '@/chat/project-api';
import { revalidateSwrKey } from '@/lib/api/swr-cache';
import { useOpenProjectDetail, useProjectDetail } from '@/chat/hooks/use-project-detail';
import type { ChatSlot, Conversation } from '@/chat/types';
import { ChatSidebarHeader } from './header';
import { ChatSidebarFooter } from '@/config';
import { Link } from '@/lib/navigation';
import { SidebarItem } from './sidebar-item';
import { ListFailed } from './list-failed';
import { ChatItemSkeleton } from './chat-section-element';
import { ChatSection } from './chat-section';
import { capRows, useRailMoreMark } from './chat-sections';
import { MoreChatsSidebar } from './more-chats-sidebar';
import { groupConversationsWithPinned } from './time-group';
import { projectRowToConversation } from './project-rail-rows';
import { useLocalDay } from '@/lib/hooks/use-local-day';
import {
  ONLY_ME_PARAM,
  RAIL_SHARED_UNPINNED_ROWS,
  RAIL_UNPINNED_ROWS,
  SIDEBAR_LISTS_STALE_MS,
  SIDEBAR_PROJECT_CONVERSATIONS_PAGE_SIZE,
} from '../constants';
import { chatSlots } from '@/config';
import { getCurrentUserId } from '@/chat/utils/current-user-id';
import { startListRead, withHeldTitlesBy } from '@/chat/utils/held-titles';
import {
  CHAT_SECTION_CHANGED_EVENT,
  SECTION_CHANGE_SETTLE_MS,
  listenForSectionChanges,
} from './section-change-events';

const YOUR_CHATS_SKELETON_COUNT = 3;

export { CHAT_SECTION_CHANGED_EVENT, SECTION_CHANGE_SETTLE_MS };

/** What this tab knows of a chat's sharing from its open slot, newer than the list row. */
interface LiveSharing {
  isShared?: boolean;
  projectVisibility?: 'private' | 'project';
}

/**
 * The sharing of the listed chats that have a slot in this tab, as a string the store selector can return, so the
 * rail redraws only when one of them changes: `convId|isShared|projectVisibility` per chat, an empty part when unknown.
 */
function liveSharingKey(slots: Record<string, ChatSlot>, convIds: ReadonlySet<string>): string {
  const parts: string[] = [];
  for (const slot of Object.values(slots)) {
    if (!slot.convId || slot.isTemp || !convIds.has(slot.convId)) continue;
    if (slot.isShared === undefined && !slot.projectVisibility) continue;
    parts.push(`${slot.convId}|${slot.isShared ?? ''}|${slot.projectVisibility ?? ''}`);
  }
  return parts.sort().join('\n');
}

/** Each chat's own parts of a {@link liveSharingKey}: what its slots said, to tell when they say something new. */
function slotPartsOf(key: string): Map<string, string> {
  const out = new Map<string, string>();
  if (key === '') return out;
  for (const part of key.split('\n')) {
    const convId = part.slice(0, part.indexOf('|'));
    const known = out.get(convId);
    out.set(convId, known === undefined ? part : `${known}\n${part}`);
  }
  return out;
}

function liveSharingOf(key: string): Map<string, LiveSharing> {
  const out = new Map<string, LiveSharing>();
  if (key === '') return out;
  for (const part of key.split('\n')) {
    const [convId, shared, visibility] = part.split('|');
    const known = out.get(convId) ?? {};
    if (shared !== '') known.isShared = shared === 'true';
    if (visibility === 'private' || visibility === 'project') known.projectVisibility = visibility;
    out.set(convId, known);
  }
  return out;
}

/** The section the viewer's own chat is in: theirs alone, or one others read, by name or through the project. */
function ownChatSection(isShared: boolean | undefined, visibility: string | null | undefined): ProjectConversationSection {
  return isShared === true || visibility === 'project' ? 'shared' : 'own';
}

/**
 * The section a listed chat shows in. The server files each row (`section` on the list request, see
 * `ProjectConversationSection`). What this tab has learnt since, from the chat's open slot, refiles the viewer's own
 * chat by the same rule without a reload. Someone else's stays where the server put it, with the chats others read.
 */
function sectionOf(
  listedIn: ProjectConversationSection,
  conversation: Conversation,
  live?: LiveSharing,
): ProjectConversationSection {
  if (!live || conversation.isOwner === false) return listedIn;
  return ownChatSection(live.isShared ?? conversation.isShared, live.projectVisibility ?? conversation.projectVisibility);
}

const SECTIONS: readonly ProjectConversationSection[] = ['shared', 'own'];

const NO_LIST: ProjectRailSection = { rows: [], page: 0, totalPages: 0 };
const NO_LISTS: ProjectRailLists = { shared: NO_LIST, own: NO_LIST };

function sectionListOf(
  result: ProjectConversationsResult,
  page: number,
  read: number,
  userId: string | null,
  projectId: string,
): ProjectRailSection {
  return {
    // A rename made here may be newer than what this read found; the rail is not reloaded after it.
    rows: withHeldTitlesBy(result.conversations, read, (row) => row._id).map((row) =>
      projectRowToConversation(row, userId, projectId),
    ),
    page,
    totalPages: result.pagination?.totalPages ?? page,
  };
}

/**
 * A section's chats as the rail shows them, as the main rail does: its first `cap` and the open one (`capRows`), then
 * "More" when it has more, loaded past the cap or on the server, which opens all of them in the More chats panel.
 * `hidden`: the loaded chats More stands for, whose strongest mark it carries. A next page counts even when every chat
 * the section listed has moved out of it since: More still reaches the rest.
 */
function railSectionOf(conversations: Conversation[], list: ProjectRailSection, cap: number, openId: string | null) {
  const { rows, hidden } = capRows(conversations, cap, openId);
  return { rows, hidden, hasMore: hidden.length > 0 || list.page < list.totalPages };
}

interface ProjectConversationsSidebarProps {
  projectId: string;
}

/** Loads numbered as they start, and the one whose rows the rail has: a load older than that is dropped when it lands. */
let projectRailLoads = 0;
let projectRailShownLoad = 0;
/** The newest load asked for when a rail left before it had read a change it had heard of: its rows may lack it. */
let projectRailBehindLoad = 0;
/** The read-over slots (see `readOverSlots`) of the last project rail shown, kept with its cached rows. */
let projectRailReadOver: { projectId: string; userId: string | null; slots: ReadonlyMap<string, string> } | null = null;

function cachedReadOver(projectId: string): ReadonlyMap<string, string> {
  const kept = projectRailReadOver;
  return kept && kept.projectId === projectId && kept.userId === getCurrentUserId() ? kept.slots : new Map();
}

/** The rail the store keeps, when it is this project's and this person's. */
function keptRail(rail: ProjectRail | null, projectId: string): ProjectRail | null {
  return rail && rail.projectId === projectId && rail.userId === getCurrentUserId() ? rail : null;
}

const cachedProjectRail = (projectId: string): ProjectRail | null => keptRail(useChatStore.getState().projectRail, projectId);

/** The project's rail goes: deleted, or no longer this person's to open. */
function dropProjectRail(projectId: string): void {
  const { projectRail, setProjectRail } = useChatStore.getState();
  if (projectRail?.projectId === projectId) setProjectRail(null);
}

/**
 * A project's chats, when the URL carries `projectId` — project name, "new chat"
 * (back to the workspace composer), and recent conversations in this
 * project, backed by `GET /api/v1/projects/:projectId/conversations`.
 *
 * The middle of the chat rail inside a project-scoped conversation (`chat/sidebar/index.tsx`), and of the Projects
 * page's own rail (`ProjectConversationsSidebar`, in `@sidebar/projects`).
 *
 * Its sections are the main rail's (`ChatSection`): Group chats shows its first RAIL_SHARED_UNPINNED_ROWS chats and
 * Your chats its first RAIL_UNPINNED_ROWS by day, each with More, which opens the rest of that section of this
 * project in the More chats panel. Rows render through `ChatSectionElement`, so rename/delete/archive/move-to-project
 * match the main chat sidebar exactly.
 */
export const ProjectConversationsRail = React.memo(function ProjectConversationsRail({
  projectId,
  held = false,
}: ProjectConversationsSidebarProps & {
  /**
   * The chat page keeps this rail on screen while a new open of a chat in the project waits for its answers
   * (`chat/sidebar/index.tsx`): it goes on drawing the project it drew, not placeholders, until this open's own answer.
   */
  held?: boolean;
}) {
  const router = useRouter();
  const pathname = usePathname();
  const searchParams = useSearchParams();
  const currentConversationId = searchParams?.get('conversationId') ?? null;
  const { t } = useTranslation();

  const closeMobile = useMobileSidebarStore((s) => s.close);
  const isMobile = useIsBelowDesktop();
  const today = useLocalDay();
  // Until the viewer is known nothing is drawn as theirs.
  const viewerKnown = useUserStore((s) => (s.profile?.userId ?? '') !== '');

  const conversationsVersion = useChatStore((s) => s.conversationsVersion);
  const projectsVersion = useChatStore((s) => s.projectsVersion);

  const versions = `${conversationsVersion}:${projectsVersion}`;
  const [shownProjectId, setShownProjectId] = useState(projectId);
  // On the chat page the project is the read the page makes for this open (one request); the Projects page reads the
  // shared, cached one. With a chat open the rail shows only once the chat page lets it (`useShownProject`). Until this
  // open is told yes nothing of the project is drawn, on its home too: not its name, nor its chats (the rail caches
  // them).
  const onChatPage = pathname === '/chat' || pathname === '/chat/';
  const openDetail = useOpenProjectDetail(onChatPage ? projectId : null);
  const pageDetail = useProjectDetail(onChatPage ? null : projectId);
  const projectDetail = onChatPage ? openDetail : pageDetail;
  const { project: answered, unavailable: projectUnavailable, gone: projectGone } = projectDetail;
  // The project this rail last drew, for a hold: only while nothing says otherwise (no refusal, no failure).
  const [lastDrawn, setLastDrawn] = useState(answered);
  if (answered && answered !== lastDrawn) setLastDrawn(answered);
  const lastFits = lastDrawn !== null && lastDrawn._id === projectId;
  const project = answered ?? (held && lastFits && !projectUnavailable && !projectGone ? lastDrawn : null);
  // In the store, so what this tab learns of a chat (a rename, a new message, a delete) reaches its row here too.
  const lists = useChatStore((s) => keptRail(s.projectRail, projectId)?.lists) ?? NO_LISTS;
  const [isLoading, setIsLoading] = useState(() => !cachedProjectRail(projectId));
  // What the open slots of chats said when a read after an event about them landed: the read is newer than that, so
  // the slot's sharing no longer refiles the chat until the slot says something else. Kept with the cached rows.
  const [readOverSlots, setReadOverSlots] = useState<ReadonlyMap<string, string>>(() => cachedReadOver(projectId));
  const [conversationsFailed, setConversationsFailed] = useState(false);
  // Its chats answered 403/404: deleted, or no longer this person's to open (how someone watching learns of a delete).
  const [listGone, setListGone] = useState(false);
  // Gone is not a load failure: the rail says calmly that the project isn't available, and names nothing of it.
  const gone = projectGone || listGone;
  const hasError = !gone && (conversationsFailed || projectUnavailable);
  // Another project in the same rail: its own cached rows, or a skeleton, never the last project's.
  if (shownProjectId !== projectId) {
    setShownProjectId(projectId);
    setIsLoading(!cachedProjectRail(projectId));
    setReadOverSlots(cachedReadOver(projectId));
    setConversationsFailed(false);
    setListGone(false);
  }

  // The project the rail shows now: a load for another one, still out when the rail moved on, is dropped.
  const shownProject = useRef(projectId);
  useEffect(() => {
    shownProject.current = projectId;
  }, [projectId]);

  /** Resolves true once this project's rows from the read are on screen. */
  const load = useCallback(async (): Promise<boolean> => {
    // Only a rail with nothing to show for this project waits on a skeleton; a refresh swaps the rows in place.
    const shown = cachedProjectRail(projectId) !== null;
    // Signed out, or someone else signed in, while this was out: the answer is not theirs to see or keep.
    const userId = getCurrentUserId();
    const read = startListRead();
    const loadNo = ++projectRailLoads;
    if (!shown) setIsLoading(true);
    setConversationsFailed(false);
    try {
      // Each section asks for its own first page, so one never pushes the other out of view; the rail shows the first
      // few of each, and More opens the rest in the More chats panel. The rail shows its own "Failed to load"; the
      // chat page owns the one toast.
      const answers = await Promise.all(
        SECTIONS.map((section) =>
          ProjectApi.listConversations(
            projectId,
            { page: 1, limit: SIDEBAR_PROJECT_CONVERSATIONS_PAGE_SIZE, section },
            { suppressErrorToast: true },
          ),
        ),
      );
      // Two loads out at once can land in either order: the older one landing last would put back older rows.
      if (getCurrentUserId() !== userId || loadNo < projectRailShownLoad) return false;
      projectRailShownLoad = loadNo;
      // The rail has moved on to another project, whose rows the store has now.
      if (shownProject.current !== projectId) return false;
      const state = useChatStore.getState();
      const [shared, own] = answers.map((answer) => sectionListOf(answer, 1, read, userId, projectId));
      state.setProjectRail({
        projectId,
        userId,
        lists: { shared, own },
        loadedAt: loadNo > projectRailBehindLoad ? Date.now() : 0,
        versions: `${state.conversationsVersion}:${state.projectsVersion}`,
      });
      setListGone(false);
      return true;
    } catch (error) {
      if (getCurrentUserId() !== userId || shownProject.current !== projectId || loadNo < projectRailShownLoad) return false;
      if (isGoneError(error)) {
        dropProjectRail(projectId);
        // Reads asked before this answer say nothing newer: only one asked after it can show the project again.
        projectRailShownLoad = ++projectRailLoads;
        setIsLoading(false);
        setListGone(true);
      } else if (!shown) {
        setConversationsFailed(true);
      }
      return false;
    } finally {
      // A dropped load leaves any skeleton to the newer one.
      if (shownProject.current === projectId && loadNo >= projectRailShownLoad) setIsLoading(false);
    }
  }, [projectId]);

  // A chat of this project changed section somewhere else, or the socket was down: the sections are read again, once
  // for a burst.
  useEffect(
    () =>
      listenForSectionChanges({
        accepts: (change) => change.projectId === projectId,
        leftBehind: () => {
          projectRailBehindLoad = projectRailLoads;
          const kept = cachedProjectRail(projectId);
          if (kept) useChatStore.getState().setProjectRail({ ...kept, loadedAt: 0 });
        },
        reread: async (changed) => {
          if (!(await load())) return;
          const { slots } = useChatStore.getState();
          // A read after the socket was down names no chat: any open one may have changed meanwhile.
          const readOver =
            changed.size > 0 ? changed : new Set(Object.values(slots).flatMap((slot) => (slot.convId ? [slot.convId] : [])));
          const parts = slotPartsOf(liveSharingKey(slots, readOver));
          if (parts.size === 0) return;
          setReadOverSlots((before) => {
            const next = new Map(before);
            for (const [convId, part] of parts) next.set(convId, part);
            projectRailReadOver = { projectId, userId: getCurrentUserId(), slots: next };
            return next;
          });
        },
      }),
    [projectId, load],
  );

  useEffect(() => {
    const cached = cachedProjectRail(projectId);
    // Fresh and not behind any bump: shown as it is.
    if (cached && cached.versions === versions && Date.now() - cached.loadedAt < SIDEBAR_LISTS_STALE_MS) return;
    load();
  }, [projectId, versions, load]);

  // Back at the window, stale sections are read again: a chat a teammate made visible to the project announces itself
  // to its owner only. At most every 5 s while the server keeps failing, as the main rail does.
  useEffect(() => {
    let nextAskAt = 0;
    const onFocus = () => {
      const now = Date.now();
      const cached = cachedProjectRail(projectId);
      if (document.visibilityState !== 'visible') return;
      if ((cached && now - cached.loadedAt < SIDEBAR_LISTS_STALE_MS) || now < nextAskAt) return;
      nextAskAt = now + 5_000;
      void load();
    };
    window.addEventListener('focus', onFocus);
    document.addEventListener('visibilitychange', onFocus);
    return () => {
      window.removeEventListener('focus', onFocus);
      document.removeEventListener('visibilitychange', onFocus);
    };
  }, [projectId, load]);

  const handleBackToProject = () => {
    if (isMobile) closeMobile();
  };

  // On the workspace itself "Back to project" would link to the current page
  // (a no-op click); step out to the all-projects list instead.
  const isOnWorkspace = pathname === '/projects' || pathname === '/projects/';
  const backHref = isOnWorkspace || gone
    ? '/projects/'
    : `/projects/?projectId=${encodeURIComponent(projectId)}`;
  const backLabel = isOnWorkspace || gone
    ? t('chat.projects.backToProjects')
    : t('chat.projects.backToProject');

  /**
   * Starting a new project chat stays on `/chat/?projectId=…` — same page,
   * no navigation flash. Clearing the active slot resets the composer to
   * the new-chat state. If already on the matching URL, `replaceState`
   * avoids a no-op push that would add a duplicate history entry.
   */
  const openNewChat = (onlyMe: boolean) => {
    if (isMobile) closeMobile();
    useChatStore.getState().clearActiveSlot();
    const href = `/chat/?projectId=${encodeURIComponent(projectId)}${onlyMe ? `&${ONLY_ME_PARAM}=1` : ''}`;
    if (pathname === '/chat' || pathname === '/chat/') {
      window.history.replaceState(null, '', href);
    } else {
      router.push(href);
    }
  };

  const handleNewProjectChat = () => openNewChat(false);

  /** The + on Your chats: a new chat that goes under that heading, so nobody else can read it, whatever the setting. */
  const handleNewOwnChat = () => {
    openNewChat(true);
    useChatStore.setState({ onlyMeChatIn: projectId });
  };

  const handleSelectConversation = () => {
    if (isMobile) closeMobile();
  };
  // As in the main sidebar, the shared section may offer to start a chat with others, here in this project.
  const sharedStart = chatSlots.useSharedChatsStart?.({ projectId, openNewChat: handleNewProjectChat }) ?? null;

  // Every section's rows, each chat once: one in two lists (it moved between their loads) keeps the first place.
  // A section's own rows are already distinct (one page of the route).
  const listed = useMemo(() => {
    const seen = new Set<string>();
    return SECTIONS.flatMap((listedIn) =>
      lists[listedIn].rows.flatMap((conversation) => {
        if (seen.has(conversation.id)) return [];
        seen.add(conversation.id);
        return [{ id: conversation.id, conversation, listedIn }];
      }),
    );
  }, [lists]);
  const convIds = useMemo(() => new Set(listed.map(({ id }) => id)), [listed]);
  // A chat still being written has no row yet: it goes where its row will, by what its author chose or, with no
  // choice, by the project's setting, which the server applies.
  const pendingProjectChats = usePendingForSidebar(convIds, { projectId });
  const setting = project?.chatSharing === 'members' ? 'project' : 'private';
  const pendingSections = useChatStore(
    useShallow((s) =>
      pendingProjectChats.map((p) => ownChatSection(s.slots[p.slotId]?.isShared, s.slots[p.slotId]?.projectVisibility ?? setting)),
    ),
  );

  const rows = chatSlots.useVisibleConversations(listed);
  // A chat open here moves as soon as its slot learns it was shared, unshared or opened to the project.
  const liveKey = useChatStore((s) => liveSharingKey(s.slots, convIds));
  const live = useMemo(() => {
    const sharing = liveSharingOf(liveKey);
    // A slot that says only what it said when a later read of the chat landed is older than the row.
    for (const [convId, part] of slotPartsOf(liveKey)) {
      if (readOverSlots.get(convId) === part) sharing.delete(convId);
    }
    return sharing;
  }, [liveKey, readOverSlots]);
  // Each section's chats, refiled by what this tab has learnt since the read: the first few show, More has the rest.
  const sections = useMemo(() => {
    const rowsIn = (section: ProjectConversationSection) =>
      rows.flatMap(({ id, conversation, listedIn }) =>
        // An agent chat's slot says whether it can be continued privately, not whether it is shared: its row decides.
        sectionOf(listedIn, conversation, conversation.agentKey ? undefined : live.get(id)) === section ? [conversation] : [],
      );
    return {
      shared: railSectionOf(rowsIn('shared'), lists.shared, RAIL_SHARED_UNPINNED_ROWS, currentConversationId),
      own: railSectionOf(rowsIn('own'), lists.own, RAIL_UNPINNED_ROWS, currentConversationId),
    };
  }, [rows, live, lists, currentConversationId]);
  // Your chats by the day of their last activity, as in the main rail; Group chats as one list.
  const ownDays = useMemo(() => groupConversationsWithPinned(sections.own.rows, today), [sections.own.rows, today]);
  const sharedMoreMark = useRailMoreMark(sections.shared.hidden, currentConversationId);
  const ownMoreMark = useRailMoreMark(sections.own.hidden, currentConversationId);
  const toggleMoreChatsPanel = useChatStore((s) => s.toggleMoreChatsPanel);
  const sharedPending = pendingProjectChats.filter((_, i) => pendingSections[i] === 'shared');
  const ownPending = pendingProjectChats.filter((_, i) => pendingSections[i] === 'own');
  // Group chats, as in the main rail, only with a chat in it, or a way to start one.
  const showShared =
    sections.shared.rows.length > 0 || sections.shared.hasMore || sharedPending.length > 0 || sharedStart !== null;

  const backItem = (
    <SidebarItem
      icon={<MaterialIcon name="chevron_left" size={ICON_SIZE_DEFAULT} />}
      label={backLabel}
      href={backHref}
      onClick={handleBackToProject}
    />
  );

  if (gone) {
    return (
      <Flex direction="column" gap="3" style={{ flex: 1, minHeight: 0, overflow: 'hidden' }}>
        {backItem}
        <Text size="1" style={{ padding: 'var(--space-2) var(--space-3)', color: 'var(--text-secondary)' }}>
          {t('chat.projects.unavailable')}
        </Text>
      </Flex>
    );
  }

  return (
    <Flex direction="column" gap="3" style={{ flex: 1, minHeight: 0, overflow: 'hidden' }}>
      {backItem}

      <Link
        href={`/projects/?projectId=${encodeURIComponent(projectId)}`}
        onClick={handleBackToProject}
        className="touch-hit"
        style={{
          display: 'flex',
          alignItems: 'center',
          gap: 'var(--space-2)',
          padding: '0 var(--space-3)',
          textDecoration: 'none',
          minWidth: 0,
        }}
      >
        <MaterialIcon
          name="folder"
          size={ICON_SIZE_DEFAULT}
          color={project?.color || 'var(--slate-11)'}
        />
        <Text
          size="2"
          weight="bold"
          style={{
            color: 'var(--text-primary)',
            overflow: 'hidden',
            textOverflow: 'ellipsis',
            whiteSpace: 'nowrap',
          }}
        >
          {project?.name ?? '…'}
        </Text>
      </Link>

      <SidebarItem
        icon={<ChatStarIcon size={ICON_SIZE_DEFAULT} color="var(--accent-11)" />}
        label={t('chat.projects.newChatInProject')}
        onClick={handleNewProjectChat}
        textColor="var(--accent-11)"
        fontWeight={500}
      />

      <Flex direction="column" className="no-scrollbar" style={{ flex: 1, minHeight: 0, overflowY: 'auto' }}>
        {hasError ? (
          <ListFailed
            onRetry={() => {
              if (projectUnavailable) revalidateSwrKey(projectDetailKey(projectId));
              useChatStore.getState().bumpConversationsVersion();
            }}
          />
        ) : isLoading || !viewerKnown || !project ? (
          <ChatItemSkeleton count={YOUR_CHATS_SKELETON_COUNT} />
        ) : (
          // The chats others read too, as in the main rail, only when there is one or one can be started; then Your chats,
          // always, with a + for a chat only the viewer can see. Each shows its first few, then More for the rest.
          <Flex direction="column" gap="4">
            {showShared && (
              <Flex direction="column" role="group" aria-label={t('chat.sharedChats')}>
                <ChatSection
                  variant="rail"
                  title={t('chat.sharedChats')}
                  conversations={sections.shared.rows}
                  isLoading={false}
                  hasError={false}
                  currentConversationId={currentConversationId}
                  onSelectConversation={handleSelectConversation}
                  onAdd={sharedStart?.onAdd}
                  addLabel={sharedStart?.addLabel}
                  onNewChat={handleNewProjectChat}
                  skeletonCount={YOUR_CHATS_SKELETON_COUNT}
                  hasMore={sections.shared.hasMore}
                  onMore={() => toggleMoreChatsPanel('shared', projectId)}
                  moreMark={sharedMoreMark}
                  pendingConversations={sharedPending}
                  emptyStateText={sharedStart?.emptyText ?? null}
                  scopedRows
                />
              </Flex>
            )}
            <Flex direction="column" role="group" aria-label={t('chat.yourChats')}>
              <ChatSection
                variant="rail"
                title={t('chat.yourChats')}
                timeGroups={ownDays}
                isLoading={false}
                hasError={false}
                currentConversationId={currentConversationId}
                onSelectConversation={handleSelectConversation}
                onAdd={handleNewOwnChat}
                addLabel={t('chat.projects.newOnlyYouChat')}
                onNewChat={handleNewProjectChat}
                skeletonCount={YOUR_CHATS_SKELETON_COUNT}
                hasMore={sections.own.hasMore}
                onMore={() => toggleMoreChatsPanel('your', projectId)}
                moreMark={ownMoreMark}
                pendingConversations={ownPending}
                emptyStateText={t('chat.yourChatsEmpty')}
                scopedRows
              />
            </Flex>
          </Flex>
        )}
      </Flex>
    </Flex>
  );
});

/** A project's chats in a rail of their own: the Projects page's (`@sidebar/projects`). */
export function ProjectConversationsSidebar({ projectId }: ProjectConversationsSidebarProps) {
  const closeMobile = useMobileSidebarStore((s) => s.close);
  const isMobileOpen = useMobileSidebarStore((s) => s.isOpen);
  const isMobile = useIsBelowDesktop();
  // As in the chat page's rail: what others do in the listed chats reaches their rows. Never changes while the app runs.
  chatSlots.useRailEffects?.();
  // A section's More opens the rest of it beside the rail, as on the chat page, and closes with this rail.
  const moreSection = useChatStore((s) =>
    s.isMoreChatsPanelOpen && s.moreChatsProjectId === projectId ? s.moreChatsSectionType : null,
  );
  const closeMoreChatsPanel = useChatStore((s) => s.closeMoreChatsPanel);
  // Closed as the page moves to another project too, so it is not back on return.
  useEffect(() => () => useChatStore.getState().closeMoreChatsPanel(), [projectId]);
  return (
    <SidebarBase
      header={<ChatSidebarHeader />}
      footer={<ChatSidebarFooter />}
      footerHeight="auto"
      secondaryPanel={
        moreSection ? (
          <MoreChatsSidebar sectionType={moreSection} projectId={projectId} onBack={closeMoreChatsPanel} />
        ) : undefined
      }
      onDismissSecondaryPanel={moreSection ? closeMoreChatsPanel : undefined}
      isMobile={isMobile}
      mobileOpen={isMobileOpen}
      onMobileClose={closeMobile}
    >
      <ProjectConversationsRail projectId={projectId} />
    </SidebarBase>
  );
}
