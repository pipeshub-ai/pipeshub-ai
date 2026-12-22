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
  type ProjectConversationRow,
  type ProjectConversationSection,
  type ProjectConversationsResult,
} from '@/chat/project-api';
import { useOpenProjectDetail, useProjectDetail } from '@/chat/hooks/use-project-detail';
import type { ChatSlot, Conversation } from '@/chat/types';
import { ChatSidebarHeader } from './header';
import { ChatSidebarFooter } from '@/config';
import { Link } from '@/lib/navigation';
import { SidebarItem } from './sidebar-item';
import { ChatSectionHeader } from './chat-section-header';
import { ChatSectionElement, ChatItemSkeleton, GeneratingTitleItem } from './chat-section-element';
import { groupByTime, getNonEmptyGroups, type TimeGroupKey } from '@/lib/utils/group-by-time';
import { useLocalDay } from '@/lib/hooks/use-local-day';
import { ONLY_ME_PARAM, SIDEBAR_LISTS_STALE_MS, SIDEBAR_PROJECT_CONVERSATIONS_PAGE_SIZE } from '../constants';
import { chatExtension, chatSlots } from '@/config';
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

/** The section the viewer's own chat is in: with people added, readable by the project, or theirs alone. */
function ownChatSection(isShared: boolean | undefined, visibility: string | null | undefined): ProjectConversationSection {
  if (isShared === true) return 'shared';
  return visibility === 'project' ? 'project' : 'own';
}

/**
 * The section a listed chat shows in. The server files each row (`section` on the list request, see
 * `ProjectConversationSection`). What this tab has learnt since, from the chat's open slot, refiles the viewer's own
 * chat by the same rule without a reload. Someone else's stays where the server put it: a slot does not say whether
 * the viewer was added to it by name, and the server tells the rail when that changes.
 */
function sectionOf(
  listedIn: ProjectConversationSection,
  conversation: Conversation,
  live?: LiveSharing,
): ProjectConversationSection {
  if (!live || conversation.isOwner === false) return listedIn;
  return ownChatSection(live.isShared ?? conversation.isShared, live.projectVisibility ?? conversation.projectVisibility);
}

const SECTIONS: readonly ProjectConversationSection[] = ['shared', 'project', 'own'];

const NO_LIST: ProjectRailSection = { rows: [], page: 0, totalPages: 0 };
const NO_LISTS: ProjectRailLists = { shared: NO_LIST, project: NO_LIST, own: NO_LIST };

function sectionListOf(
  result: ProjectConversationsResult,
  page: number,
  read: number,
  userId: string | null,
  projectId: string,
): ProjectRailSection {
  return {
    // A rename made here may be newer than what this read found; the rail is not reloaded after it.
    rows: withHeldTitlesBy(result.conversations, read, (row) => row._id).map((row) => toConversation(row, userId, projectId)),
    page,
    totalPages: result.pagination?.totalPages ?? page,
  };
}

/** The most pages of a section a reload asks for at once: the route's largest page holds 100 chats. */
const MAX_RELOADED_PAGES = Math.floor(100 / SIDEBAR_PROJECT_CONVERSATIONS_PAGE_SIZE);

/** A section's first `pages` pages, read as one: what a reload returns for a section "More" had opened. */
function reloadedListOf(
  result: ProjectConversationsResult,
  pages: number,
  read: number,
  userId: string | null,
  projectId: string,
): ProjectRailSection {
  const totalCount = result.pagination?.totalCount;
  return {
    ...sectionListOf(result, pages, read, userId, projectId),
    ...(typeof totalCount === 'number' && {
      totalPages: Math.ceil(totalCount / SIDEBAR_PROJECT_CONVERSATIONS_PAGE_SIZE),
    }),
  };
}

const TIME_GROUP_I18N: Record<TimeGroupKey, string> = {
  Today: 'timeGroup.today',
  Yesterday: 'timeGroup.yesterday',
  'Previous 7 Days': 'timeGroup.previous7Days',
  Older: 'timeGroup.older',
};

/**
 * `GET /projects/:id/conversations` returns raw Mongo rows with no computed
 * `isOwner` — derive it from the caller's id, same signal `userId`/`initiator`
 * carry elsewhere. `projectId` is stamped back onto the row (the API omits it
 * since every row here is already scoped to this project) so
 * `ChatSectionElement`'s menu offers "Remove from project".
 */
function toConversation(
  row: ProjectConversationRow,
  currentUserId: string | null,
  projectId: string,
): Conversation {
  return {
    id: row._id,
    title: chatExtension.formatConversationTitle(row.title) || '',
    createdAt: row.createdAt,
    updatedAt: row.updatedAt,
    isShared: row.isShared,
    sharedWith: [],
    lastActivityAt: row.lastActivityAt,
    status: row.status,
    isOwner: row.userId === currentUserId || row.initiator === currentUserId,
    projectId: row.sessionType === 'agent' ? undefined : projectId,
    agentKey: row.sessionType === 'agent' ? row.agentKey : undefined,
    projectVisibility: row.projectVisibility,
    ...chatExtension.conversationFields(row, { ownerFromAccess: true }),
  };
}

interface ProjectConversationsSidebarProps {
  projectId: string;
}

/** Loads numbered as they start, and the one whose rows the rail has: a load older than that is dropped when it lands. */
let projectRailLoads = 0;
let projectRailShownLoad = 0;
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
 * Rows render through `ChatSectionElement` (not a plain `SidebarItem`) so
 * rename/delete/archive/move-to-project match the main chat sidebar exactly.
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
    // A reload keeps the pages "More" opened, so a chat sent elsewhere does not fold a section back.
    const pagesOpen = SECTIONS.map((section) =>
      Math.min(MAX_RELOADED_PAGES, Math.max(1, cachedProjectRail(projectId)?.lists[section].page ?? 1)),
    );
    try {
      // Each section asks for its own first page, so one never pushes the other out of view.
      // The row shows its own "Failed to load"; the chat page owns the one toast.
      const answers = await Promise.all(
        SECTIONS.map((section, i) =>
          ProjectApi.listConversations(
            projectId,
            { page: 1, limit: pagesOpen[i] * SIDEBAR_PROJECT_CONVERSATIONS_PAGE_SIZE, section },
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
      const [shared, project, own] = answers.map((answer, i) => reloadedListOf(answer, pagesOpen[i], read, userId, projectId));
      state.setProjectRail({
        projectId,
        userId,
        lists: { shared, project, own },
        loadedAt: Date.now(),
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

  // Sections with a next page on its way: a second click on "More" does not ask for it again.
  const moreOut = useRef(new Set<string>());
  const loadMore = useCallback(
    async (section: ProjectConversationSection) => {
      const cached = cachedProjectRail(projectId);
      const current = cached?.lists[section];
      const key = `${projectId}|${section}`;
      if (!current || current.page >= current.totalPages || moreOut.current.has(key)) return;
      const userId = getCurrentUserId();
      const read = startListRead();
      const shownLoad = projectRailShownLoad;
      moreOut.current.add(key);
      const nextPage = current.page + 1;
      // From the top while one request can hold it: a chat that left the section since would shift a later page past one.
      const fromTop = nextPage <= MAX_RELOADED_PAGES;
      try {
        const next = await ProjectApi.listConversations(projectId, {
          page: fromTop ? 1 : nextPage,
          limit: (fromTop ? nextPage : 1) * SIDEBAR_PROJECT_CONVERSATIONS_PAGE_SIZE,
          section,
        });
        const now = cachedProjectRail(projectId);
        // A reload landed while this was out and started the pages over: this page belongs to the list it replaced.
        if (!now || getCurrentUserId() !== userId || projectRailShownLoad !== shownLoad) return;
        if (now.lists[section].page !== current.page) return;
        const page = (fromTop ? reloadedListOf : sectionListOf)(next, nextPage, read, userId, projectId);
        const before = fromTop ? [] : now.lists[section].rows;
        const have = new Set(before.map((row) => row.id));
        useChatStore.getState().setProjectRail({
          ...now,
          lists: {
            ...now.lists,
            [section]: { ...page, rows: [...before, ...page.rows.filter((row) => !have.has(row.id))] },
          },
        });
      } catch (error) {
        // Deleted, or no longer theirs to open: gone, as a reload says it.
        if (isGoneError(error) && getCurrentUserId() === userId && projectRailShownLoad === shownLoad && shownProject.current === projectId) {
          dropProjectRail(projectId);
          // As in `load`: a reload asked before this answer does not show the project again.
          projectRailShownLoad = ++projectRailLoads;
          setListGone(true);
        }
        // Otherwise the request already told the user why; "More" stays, so a click asks again.
      } finally {
        moreOut.current.delete(key);
      }
    },
    [projectId],
  );

  // A chat of this project changed section somewhere else, or the socket was down: the sections are read again, once
  // for a burst.
  useEffect(
    () =>
      listenForSectionChanges({
        accepts: (change) => change.projectId === projectId,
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
      if (!cached || document.visibilityState !== 'visible') return;
      if (now - cached.loadedAt < SIDEBAR_LISTS_STALE_MS || now < nextAskAt) return;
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
  // A section's own rows are already distinct (`loadMore` adds only new ones).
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
  const rowsIn = (section: ProjectConversationSection) =>
    rows.filter(
      // An agent chat's slot says whether it can be continued privately, not whether it is shared: its row decides.
      ({ id, conversation, listedIn }) =>
        sectionOf(listedIn, conversation, conversation.agentKey ? undefined : live.get(id)) === section,
    );
  const renderGroups = (section: ProjectConversationSection) =>
    getNonEmptyGroups(
      groupByTime(rowsIn(section), ({ conversation }) => conversation.lastActivityAt, { now: today }),
    ).map(([label, groupRows]) => (
      <Flex direction="column" key={label}>
        <Flex align="center" style={{ height: 28, padding: '0 var(--space-3)' }}>
          <Text size="1" style={{ color: 'var(--slate-11)' }}>
            {t(TIME_GROUP_I18N[label])}
          </Text>
        </Flex>
        <Flex direction="column" gap="1">
          {groupRows.map(({ id, conversation }) => (
            <ChatSectionElement
              key={id}
              conversation={conversation}
              isActive={currentConversationId === id}
              onClick={handleSelectConversation}
              agentId={conversation.agentKey}
              projectId={conversation.projectId}
            />
          ))}
        </Flex>
      </Flex>
    ));

  /** A section with its heading: one with nothing in it shows only when it has words for that. */
  const renderSection = (
    section: ProjectConversationSection,
    title: string,
    { onAdd, addAriaLabel, emptyText }: { onAdd?: () => void; addAriaLabel?: string; emptyText?: string } = {},
  ) => {
    const groups = renderGroups(section);
    const pending = pendingProjectChats.filter((_, i) => pendingSections[i] === section);
    const hasMore = lists[section].page < lists[section].totalPages;
    const isEmpty = groups.length === 0 && pending.length === 0 && !hasMore;
    if (isEmpty && !emptyText) return null;
    return (
      <Flex direction="column" gap="2" role="group" aria-label={title}>
        <ChatSectionHeader title={title} size="rail" onAdd={onAdd} addAriaLabel={addAriaLabel} />
        <Flex direction="column">
          {isEmpty && (
            <Text size="1" weight="medium" style={{ padding: '0 var(--space-3)', color: 'var(--text-secondary)' }}>
              {emptyText}
            </Text>
          )}
          {pending.map((p) => (
            <GeneratingTitleItem key={p.slotId} slotId={p.slotId} />
          ))}
          {groups}
          {hasMore && <MoreButton onClick={() => loadMore(section)} />}
        </Flex>
      </Flex>
    );
  };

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
        <Text size="1" style={{ padding: 'var(--space-2) var(--space-3)', color: 'var(--slate-11)' }}>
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
            color: 'var(--slate-12)',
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
          <Text size="1" style={{ padding: 'var(--space-2) var(--space-3)', color: '#ef4444' }}>
            {t('chat.failedToLoad')}
          </Text>
        ) : isLoading || !viewerKnown || !project ? (
          <Flex direction="column" gap="1">
            {Array.from({ length: YOUR_CHATS_SKELETON_COUNT }, (_, i) => (
              <ChatItemSkeleton key={i} />
            ))}
          </Flex>
        ) : (
          // Group chats, as in the main rail, only when it has a chat or can start one; then the chats read through the
          // project, when there are any; Your chats always, with a + for a chat only the viewer can see.
          <Flex direction="column" gap="4">
            {renderSection('shared', t('chat.sharedChats'), {
              onAdd: sharedStart?.onAdd,
              addAriaLabel: sharedStart?.addLabel,
              emptyText: sharedStart?.emptyText,
            })}
            {renderSection('project', t('chat.projects.sharedWithProject'))}
            {renderSection('own', t('chat.yourChats'), {
              onAdd: handleNewOwnChat,
              addAriaLabel: t('chat.projects.newOnlyYouChat'),
              emptyText: t('chat.yourChatsEmpty'),
            })}
          </Flex>
        )}
      </Flex>
    </Flex>
  );
});

/** "⋯ More" under a section that has a next page: it loads that page into the section. */
function MoreButton({ onClick }: { onClick: () => void }) {
  const { t } = useTranslation();
  return (
    <SidebarItem
      icon={<MaterialIcon name="more_horiz" size={ICON_SIZE_DEFAULT} color="var(--slate-11)" />}
      label={t('common.more')}
      onClick={onClick}
    />
  );
}

/** A project's chats in a rail of their own: the Projects page's (`@sidebar/projects`). */
export function ProjectConversationsSidebar({ projectId }: ProjectConversationsSidebarProps) {
  const closeMobile = useMobileSidebarStore((s) => s.close);
  const isMobileOpen = useMobileSidebarStore((s) => s.isOpen);
  const isMobile = useIsBelowDesktop();
  // As in the chat page's rail: what others do in the listed chats reaches their rows. Never changes while the app runs.
  chatSlots.useRailEffects?.();
  return (
    <SidebarBase
      header={<ChatSidebarHeader />}
      footer={<ChatSidebarFooter />}
      isMobile={isMobile}
      mobileOpen={isMobileOpen}
      onMobileClose={closeMobile}
    >
      <ProjectConversationsRail projectId={projectId} />
    </SidebarBase>
  );
}
