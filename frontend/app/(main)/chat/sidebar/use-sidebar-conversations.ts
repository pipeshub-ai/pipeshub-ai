'use client';

import { useEffect } from 'react';
import { ChatApi, type FetchConversationsOptions } from '@/chat/api';
import { useChatStore, withLiveConversations } from '@/chat/store';
import { getCurrentUserId } from '@/chat/utils/current-user-id';
import { startListRead, withHeldTitles } from '@/chat/utils/held-titles';
import { chatSlots, useAuthStore } from '@/config';
import { captureSession, onSessionEnd } from '@/lib/api/session-cache';
import { forFirstScreen } from '@/lib/utils/page-opening';
import { useServicesHealthStore } from '@/lib/store/services-health-store';
import { useFeatureFlagsStore, selectProjectsEnabled } from '@/lib/store/feature-flags-store';
import { RAIL_UNPINNED_ROWS, SIDEBAR_CONVERSATIONS_PAGE_SIZE, SIDEBAR_LISTS_STALE_MS } from '../constants';
import { anyWorking, onJobListsRefresh, useJobListsRefresh } from '@/lib/harness-jobs/swr-keys';
import { getUserFacingErrorMessage } from '@/lib/api/api-error';
import { listenForSectionChanges } from './section-change-events';
import type { Conversation } from '@/chat/types';

let inFlight: Promise<void> | null = null;
/** Something changed after the load in flight started, so it runs once more when that one ends. */
let loadAgain = false;
/** The `conversationsVersion` the lists on screen were loaded at; a bump since means they are behind. */
let loadedVersion = -1;
/** Whether Your chats was last read with project chats left out (Projects on); null before it was read. */
let ownedReadWithProjects: boolean | null = null;
/** When (`performance.now()`) the rows on screen were asked for, per list: a change heard of before that is in them. */
const askedAt: Record<SidebarList, number> = { owned: -Infinity, shared: -Infinity };
/** When the last rail left before it had read a change it had heard of: rows asked for by then may lack it. */
let behindAt = -Infinity;

/** Longest the first read of Your chats waits for the feature flags before going with Projects off. */
const FLAGS_WAIT_MS = 3000;

/**
 * While the lists stay stale (a server that keeps failing), the window coming back into focus asks again at most this
 * often: SWR's focus throttle, which these lists had when SWR kept them.
 */
const FOCUS_THROTTLE_MS = 5_000;
/** When focus may next ask again. */
let nextFocusLoadAt = 0;
/** Rails on screen that keep these lists; an org switch reads them again only while one is shown. */
let railsShown = 0;
/** The one socket listener the rails on screen share, so a burst reads the lists once however many rails show them. */
let stopSectionChanges: (() => void) | null = null;

/**
 * A chat was shared with the user or taken from them, or moved into or out of a project, here or elsewhere (or the
 * socket was down): the lists are read again once for a burst. A load already out (the first one too) may have read
 * the lists before the change, so it runs once more.
 */
function listenForListChanges(): void {
  stopSectionChanges ??= listenForSectionChanges({
    accepts: () => true,
    reread: (_changed, at) => rereadListsFrom(at),
    leftBehind: () => {
      behindAt = performance.now();
    },
  });
}

/** Reads again the lists whose rows were asked for before `at`; the other one has what changed then. */
function rereadListsFrom(at: number): Promise<void> {
  const behind = SIDEBAR_LISTS.filter((list) => askedAt[list] <= at);
  if (behind.length === 0) return Promise.resolve();
  return behind.length === 1 && !inFlight ? refreshSidebarList(behind[0]) : loadSidebarConversations({ again: true });
}

function stopListeningForListChanges(): void {
  stopSectionChanges?.();
  stopSectionChanges = null;
}

/**
 * Whether Projects is on, once the flags are known: Your chats leaves project chats out while it is, so reading it
 * before they are known meant reading it twice on every reload. Goes with what it has after FLAGS_WAIT_MS.
 */
function projectsEnabledOnceKnown(): Promise<boolean> {
  return new Promise((resolve) => {
    const done = () => {
      stop();
      clearTimeout(timer);
      resolve(selectProjectsEnabled(useFeatureFlagsStore.getState()));
    };
    const stop = useFeatureFlagsStore.subscribe((state) => {
      if (state.flags !== null) done();
    });
    const timer = setTimeout(done, FLAGS_WAIT_MS);
  });
}

/** Whether the rail's lists are recent enough to show without asking the server again. */
export function sidebarListsAreFresh(now = Date.now()): boolean {
  const { conversationsLoadedAt, conversationsVersion } = useChatStore.getState();
  return (
    conversationsLoadedAt !== null &&
    now - conversationsLoadedAt < SIDEBAR_LISTS_STALE_MS &&
    loadedVersion === conversationsVersion &&
    SIDEBAR_LISTS.every((list) => askedAt[list] > behindAt)
  );
}

type SidebarList = 'owned' | 'shared';
const SIDEBAR_LISTS: readonly SidebarList[] = ['owned', 'shared'];

const holdsEnoughUnpinned = (rows: readonly Conversation[]): boolean =>
  rows.filter((c) => c.isPinned !== true).length >= RAIL_UNPINNED_ROWS;

/** Of a first page that brought more rows than the rail asks for, those it would have read by itself: More has the rest. */
function railPart<P extends { hasNextPage: boolean }>(conversations: Conversation[], pagination: P) {
  let kept = SIDEBAR_CONVERSATIONS_PAGE_SIZE;
  while (kept < conversations.length && !holdsEnoughUnpinned(conversations.slice(0, kept))) kept += SIDEBAR_CONVERSATIONS_PAGE_SIZE;
  if (kept >= conversations.length) return { conversations, pagination };
  return { conversations: conversations.slice(0, kept), pagination: { ...pagination, hasNextPage: true } };
}

/**
 * Page 1 of one of the rail's lists, and the pages after it while they hold fewer than RAIL_UNPINNED_ROWS unpinned
 * chats: the server lists pins first, so the rail gets every pin and the newest chats under them, however many are
 * pinned. `first`: nothing of the list is on screen yet, so the slots may ask for more rows with it (`readRailFirst`).
 */
async function readRailList(source: SidebarList, options: Omit<FetchConversationsOptions, 'source'>, first = false) {
  const asked = performance.now();
  // In whole pages, as the pages after it are counted.
  const readPage = (limit = 1) =>
    ChatApi.fetchConversations(1, Math.ceil(limit / SIDEBAR_CONVERSATIONS_PAGE_SIZE) * SIDEBAR_CONVERSATIONS_PAGE_SIZE, { source, ...options });
  const answer = await (first && chatSlots.readRailFirst ? chatSlots.readRailFirst(source, readPage) : readPage());
  let { conversations, pagination } = railPart(answer.conversations, answer.pagination);
  const listed = new Set(conversations.map((c) => c.id));
  const pagesRead = Math.max(1, Math.ceil(conversations.length / SIDEBAR_CONVERSATIONS_PAGE_SIZE));
  for (let page = pagesRead + 1; pagination.hasNextPage && !holdsEnoughUnpinned(conversations); page += 1) {
    const next = await ChatApi.fetchConversations(page, SIDEBAR_CONVERSATIONS_PAGE_SIZE, { source, ...options });
    if (next.conversations.length === 0) break;
    // A chat that moved up between two reads comes again: it stays where it was first listed.
    conversations = [...conversations, ...next.conversations.filter((c) => !listed.has(c.id))];
    next.conversations.forEach((c) => listed.add(c.id));
    pagination = next.pagination;
  }
  return { conversations, pagination, asked };
}

/**
 * A page of Your chats plus the rows of chats still being answered here that it does not hold: a list read before the
 * chat was saved, or landing late, must not take its row away. A chat listed in Shared chats stays there only.
 */
function withRunningChats(
  page: Conversation[],
  shared: readonly Conversation[],
  { conversations, slots }: ReturnType<typeof useChatStore.getState>,
): Conversation[] {
  const sharedIds = new Set(shared.map((c) => c.id));
  return withLiveConversations(page, conversations.filter((c) => !sharedIds.has(c.id)), slots);
}

async function loadListsOnce(): Promise<void> {
  watchSidebarSession();
  const store = useChatStore.getState();
  // Only a rail with nothing loaded waits on a skeleton; any later load swaps the rows in place, quietly.
  const first = store.conversationsLoadedAt === null;
  const version = store.conversationsVersion;
  const userId = getCurrentUserId();
  const sameSession = captureSession();
  // Signed out, someone else signed in, or the session ended (an org switch) while this was in flight: not their chats.
  const current = () => sameSession() && getCurrentUserId() === userId;
  const quiet = first ? {} : { suppressErrorToast: true };
  const read = startListRead();
  if (first) store.setIsConversationsLoading(true);
  try {
    // With Projects off a project chat has nowhere else to show, so list it here.
    let projectsEnabled = false;
    const readOwned = (enabled: boolean) => {
      projectsEnabled = enabled;
      return readRailList('owned', { excludeProjectChats: enabled, ...quiet }, first);
    };
    const flags = useFeatureFlagsStore.getState();
    const [owned, shared] = await forFirstScreen(
      Promise.all([
        flags.flags !== null ? readOwned(selectProjectsEnabled(flags)) : projectsEnabledOnceKnown().then(readOwned),
        readRailList('shared', quiet, first),
      ]),
    );
    if (!current()) return;
    loadedVersion = version;
    askedAt.owned = owned.asked;
    askedAt.shared = shared.asked;
    ownedReadWithProjects = projectsEnabled;
    useChatStore.setState((state) => ({
      conversations: withRunningChats(withHeldTitles(owned.conversations, read), shared.conversations, state),
      sharedConversations: withHeldTitles(shared.conversations, read),
      pagination: owned.pagination,
      sharedPagination: shared.pagination,
      conversationsError: null,
      conversationsLoadedAt: Date.now(),
    }));
  } catch (error) {
    // A refresh that fails keeps the rows on screen; only a rail with nothing to show says it failed.
    if (first && current() && useServicesHealthStore.getState().apiServerReachable) {
      console.error('Failed to fetch conversations:', error);
      useChatStore
        .getState()
        .setConversationsError(getUserFacingErrorMessage(error, 'Failed to fetch conversations'));
    }
  } finally {
    // Only this person's load ends their skeleton: the last person's, landing late, leaves the next person's on. A
    // sign-out already turned it off.
    if (first && current()) useChatStore.getState().setIsConversationsLoading(false);
  }
}

/**
 * Loads the rail's owned and shared lists, one pair of requests at a time. `again`: something changed since a load in
 * flight started (a notice, a bump), so it runs once more after that one instead of being dropped.
 */
export function loadSidebarConversations({ again = false }: { again?: boolean } = {}): Promise<void> {
  if (inFlight) {
    if (again) loadAgain = true;
    return inFlight;
  }
  const flight = (async () => {
    try {
      do {
        loadAgain = false;
        await loadListsOnce();
        // A change of person drops this flight; a load started since is not this one's to run again or to clear.
      } while (loadAgain && inFlight === flight);
    } finally {
      if (inFlight === flight) inFlight = null;
    }
  })();
  inFlight = flight;
  return flight;
}

const listFlights: Record<SidebarList, { promise: Promise<void> | null; again: boolean }> = {
  owned: { promise: null, again: false },
  shared: { promise: null, again: false },
};

async function loadOneList(list: SidebarList): Promise<void> {
  watchSidebarSession();
  const userId = getCurrentUserId();
  const sameSession = captureSession();
  const projectsEnabled = selectProjectsEnabled(useFeatureFlagsStore.getState());
  const read = startListRead();
  try {
    const result = await readRailList(list, {
      ...(list === 'owned' ? { excludeProjectChats: projectsEnabled } : {}),
      suppressErrorToast: true,
    });
    if (!sameSession() || getCurrentUserId() !== userId) return;
    askedAt[list] = result.asked;
    if (list === 'owned') ownedReadWithProjects = projectsEnabled;
    // The server lists a chat in one of the two only: one that moved here leaves the other list.
    const ids = new Set(result.conversations.map((c) => c.id));
    const rows = withHeldTitles(result.conversations, read);
    useChatStore.setState((state) =>
      list === 'owned'
        ? {
            conversations: withRunningChats(rows, state.sharedConversations, state),
            pagination: result.pagination,
            sharedConversations: state.sharedConversations.filter((c) => !ids.has(c.id)),
          }
        : {
            sharedConversations: rows,
            sharedPagination: result.pagination,
            conversations: state.conversations.filter((c) => !ids.has(c.id)),
          },
    );
  } catch {
    // A refresh that fails keeps the rows on screen.
  }
}

/**
 * Reloads one of the rail's lists, when only it can have changed (a chat shared with the user, a chat that became
 * shared or private): one request, one at a time per list. Nothing loaded yet: the rail's first load covers it.
 */
export function refreshSidebarList(list: SidebarList): Promise<void> {
  if (useChatStore.getState().conversationsLoadedAt === null) return Promise.resolve();
  // A full load in flight may have read the list before the change: it runs once more and covers it.
  if (inFlight) {
    loadAgain = true;
    return inFlight;
  }
  const flight = listFlights[list];
  if (flight.promise) {
    flight.again = true;
    return flight.promise;
  }
  const promise = (async () => {
    try {
      do {
        flight.again = false;
        await loadOneList(list);
        // A change of person drops this flight; a refresh started since is not this one's to run again or to clear.
      } while (flight.again && flight.promise === promise);
    } finally {
      if (flight.promise === promise) flight.promise = null;
    }
  })();
  flight.promise = promise;
  return promise;
}

function refreshIfStale(): void {
  if (!sidebarListsAreFresh()) void loadSidebarConversations();
}

/** The window back in focus, or the tab shown again: stale lists load, at most once every FOCUS_THROTTLE_MS. */
function refreshOnFocus(): void {
  const now = Date.now();
  if (sidebarListsAreFresh(now) || now < nextFocusLoadAt) return;
  nextFocusLoadAt = now + FOCUS_THROTTLE_MS;
  void loadSidebarConversations();
}

/**
 * Keeps the rail's lists for whatever page shows it (chat, agents, artifacts). They live in the store, so a rail that
 * mounts again shows them at once: it loads when nothing is loaded yet, and refreshes in the background when they are
 * older than {@link SIDEBAR_LISTS_STALE_MS}, when the window comes back into focus after that, and whenever something
 * bumps `conversationsVersion`. `enabled` false (an agent's or a project's chats show instead): nothing loads until it
 * is true again, and then only what is stale.
 */
export function useSidebarConversations(enabled = true): void {
  // Run dots come from each chat's `harnessState`, so while one listed chat is working the lists are read again on a
  // bounded clock (classic jobs plan §6); pushes and a job's end read them in between (`onJobListsRefresh` below).
  const working = useChatStore((s) => anyWorking([s.conversations, s.sharedConversations, s.agentConversations]));
  useJobListsRefresh(enabled && working);
  // Sign-out clears every rail list, also when this rail shows an agent's or a project's chats and never loads these.
  useEffect(() => watchSidebarSession(), []);
  useEffect(() => {
    if (!enabled) return undefined;
    railsShown += 1;
    listenForListChanges();
    refreshIfStale();
    const onVisible = () => {
      if (document.visibilityState === 'visible') refreshOnFocus();
    };
    window.addEventListener('focus', refreshOnFocus);
    document.addEventListener('visibilitychange', onVisible);
    const stopVersion = useChatStore.subscribe((state, prev) => {
      if (state.conversationsVersion !== prev.conversationsVersion) void loadSidebarConversations({ again: true });
    });
    // Projects turned on or off since Your chats was read changes which chats it lists.
    const stopProjects = useFeatureFlagsStore.subscribe((state) => {
      if (ownedReadWithProjects !== null && selectProjectsEnabled(state) !== ownedReadWithProjects) {
        void loadSidebarConversations({ again: true });
      }
    });
    // These lists are not SWR's: a job that moved (refreshJobLists) reads them again here.
    const stopJobs = onJobListsRefresh(() => void loadSidebarConversations({ again: true }));
    return () => {
      railsShown -= 1;
      if (railsShown === 0) stopListeningForListChanges();
      window.removeEventListener('focus', refreshOnFocus);
      document.removeEventListener('visibilitychange', onVisible);
      stopVersion();
      stopProjects();
      stopJobs();
    };
  }, [enabled]);
}

let watchedUserId: string | null | undefined;

/**
 * Signing out does not reload the page on the desktop app, so the rails' lists go with the person who signed out:
 * the next person to sign in never sees their chats, not even while their own are loading. A load still out for the
 * last person is dropped too, so the next person's rail starts its own. Installed when a rail that keeps a list in the
 * store mounts, and by the first load, not as this module loads: modules that load with the app's config import it.
 */
export function watchSidebarSession(): void {
  if (watchedUserId !== undefined || typeof window === 'undefined') return;
  watchedUserId = getCurrentUserId();
  useAuthStore.subscribe(() => {
    const userId = getCurrentUserId();
    if (userId === watchedUserId) return;
    watchedUserId = userId;
    forgetLoads();
    useChatStore.getState().clearSidebarLists();
  });
  // The session ended: the chat store's own reset empties the rails, and loads still out are dropped as they land.
  // Switched to another org with the app open (`refetch`), a rail on screen reads its lists again at once, once every
  // reset has run, as SWR did for them.
  onSessionEnd(({ refetch }) => {
    forgetLoads();
    if (!refetch) return;
    void Promise.resolve().then(() => {
      if (railsShown > 0) void loadSidebarConversations();
    });
  });
}

/** Forgets the loads in flight and what was loaded: they were the last person's, or the last session's. */
function forgetLoads(): void {
  inFlight = null;
  loadAgain = false;
  loadedVersion = -1;
  ownedReadWithProjects = null;
  for (const list of SIDEBAR_LISTS) askedAt[list] = -Infinity;
  behindAt = -Infinity;
  nextFocusLoadAt = 0;
  for (const flight of Object.values(listFlights)) {
    flight.promise = null;
    flight.again = false;
  }
}

/** Tests only: forget the loads in flight and what was loaded. */
export function resetSidebarConversationsForTests(): void {
  forgetLoads();
}
