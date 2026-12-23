'use client';

import React, { forwardRef, useCallback, useEffect, useImperativeHandle, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Flex, Text } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { ChatApi, type KnowledgeBaseForChat, type ListCollectionsForChatResult } from '@/chat/api';
import { useChatStore } from '@/chat/store';
import { useAuthStore } from '@/config';
import { useActiveOptionInView } from '@/lib/hooks/use-active-option-in-view';
import { getUserIdFromToken } from '@/lib/utils/jwt';
import type { ChatKnowledgeFilters } from '@/chat/types';
import type { MentionNode } from '@/chat/utils/node-mentions';
import {
  MENTION_SEARCH_DEBOUNCE_MS,
  MENTION_SEARCH_GROUP_ROWS,
  MENTION_SEARCH_MIN_CHARS,
  MENTION_SOURCE_ROWS,
  MENTION_SOURCE_ROWS_PER_KIND,
  filterMentionItems,
  layoutMentionGroups,
  rankMentionItems,
  type MentionGroupStatus,
  type MentionGroupView,
  type MentionMenuItem,
  type MentionMenuRow,
  type MentionMenuSection,
} from '@/chat/utils/mention-groups';
import { readRecentSources, recentSourceTimes, rememberRecentSources } from '@/chat/utils/recent-sources';
import { checkStateOf } from '@/chat/utils/tree-selection';
import { CollectionLeadingIcon } from '@/chat/components/chat-panel/expansion-panels/connectors-collections/collection-row';
import {
  NodeCheckbox,
  TreeLoadShimmer,
  useNodeChildren,
  useNodePlaces,
  useNodeSelection,
  useSelectionPlaces,
  type KnowledgeTreeNode,
} from '@/chat/components/chat-panel/expansion-panels/connectors-collections/knowledge-tree';
import { KnowledgeHubApi } from '@/knowledge-base/api';
import { KbNodeNameIcon } from '@/knowledge-base/utils/kb-node-name-icon';
import type { KnowledgeHubApiResponse, KnowledgeHubNode, NodeType } from '@/knowledge-base/types';
import type { MentionParent } from '@/chat/components/mention-composer-field';

const ROOTS_PAGE_SIZE = 50;
const SEARCH_LIMIT = 20;
const ROW_HEIGHT = 40;
const ROW_HEIGHT_PHONE = 44;

/** The drill-in arrow's square: a finger needs most of a phone row's height, a pointer only the icon. */
export const openButtonSize = (rowHeight: number): number => (rowHeight >= ROW_HEIGHT_PHONE ? 40 : 24);
const LOAD_MORE_EDGE_PX = 48;
/** The box holds this height while it shows one list (a source, a group, every source), so Back does not move. */
const DRILLED_HEIGHT = 300;
const KEYS_HINT_KEY = 'chat.mentionKeysHintSeen';

const PHONE_QUERY = '(max-width: 768px)';

/** A phone-sized screen: the menu spans it and its rows are 44 px. False where the browser can't say. */
export function useMentionPhoneLayout(): boolean {
  const [phone, setPhone] = useState(false);
  useEffect(() => {
    if (typeof window.matchMedia !== 'function') return;
    const query = window.matchMedia(PHONE_QUERY);
    setPhone(query.matches);
    const onChange = (event: MediaQueryListEvent) => setPhone(event.matches);
    query.addEventListener?.('change', onChange);
    return () => query.removeEventListener?.('change', onChange);
  }, []);
  return phone;
}

/** A key the composer received; a React or a DOM keyboard event. */
export interface MentionKeyEvent {
  key: string;
  shiftKey: boolean;
  altKey: boolean;
  ctrlKey: boolean;
  metaKey: boolean;
  isComposing?: boolean;
  nativeEvent?: { isComposing?: boolean };
  preventDefault(): void;
}

export interface MentionMenuHandle {
  /**
   * A key the composer received while the menu is open; true when the menu used it.
   * `caretAtEnd`: the caret is at the end of the `@query`, so ArrowRight has no text to move over.
   */
  keyDown: (event: MentionKeyEvent, caretAtEnd: boolean) => boolean;
}

/** What was picked: a source, or a row of a group the host added. */
export type MentionPick = { kind: 'source'; node: MentionNode } | { kind: 'item'; item: MentionMenuItem };

/** Where the Sources group starts and where it sits among the host's groups. */
export interface MentionSourcesOptions {
  /** These first (an agent's or a project's own sources); every source stays a click away. */
  preferred?: readonly MentionNode[] | null;
  /** The Sources group comes before the host's groups. */
  first?: boolean;
  /** No Sources group. */
  hidden?: boolean;
  /**
   * Only these sources and what lies under them (a project's): they are the roots, a search runs under each of them,
   * and no other source is listed or reached. A root the user cannot open is left out.
   */
  onlyUnder?: readonly MentionNode[] | null;
  /** With `onlyUnder`: a collection listed as its own "Project files" group, and searched with the roots. */
  projectFiles?: string | null;
}

interface MentionMenuProps {
  query: string;
  /** Lists and searches under this node first, instead of the hub roots. */
  parent?: MentionParent | null;
  /** With these, each source row gets the picker's checkbox. `from.browse`: the tick was made in Browse all sources. */
  selection?: ChatKnowledgeFilters;
  onSelectionChange?: (next: ChatKnowledgeFilters, from?: { browse: true }) => void;
  onPick: (pick: MentionPick) => void;
  /** A search finished with nothing found. */
  onNoMatches?: () => void;
  /** Drops the typed filter, so a level opened from a filtered list shows all it holds. */
  onClearQuery: () => void;
  maxHeight: number;
  /** Id of the listbox; each row's id is derived from it. */
  listId: string;
  /** The active row's id, for the composer's aria-activedescendant. */
  onActiveChange: (id: string | undefined) => void;
  /** The host's own groups (already matched to `query`), besides Sources. */
  groups?: readonly MentionGroupView[];
  sources?: MentionSourcesOptions;
  /** One line under the list. `undefined` shows the keys the first time the menu ever opens; `null` shows nothing. */
  footer?: React.ReactNode | null;
  /** No row is highlighted until an arrow key or the pointer picks one, so Enter before that is left to the text. */
  manualHighlight?: boolean;
  /** The list's accessible name; unset, it is the `@` menu's. */
  listLabel?: string;
}

interface Row {
  node: KnowledgeTreeNode;
  subType?: string | null;
  isPlaceholder?: boolean;
}

/** A level opened with its chevron. `ancestorIds` is unset while its place is unknown. */
interface Level {
  id: string;
  name: string;
  nodeType: string;
  connector?: string | null;
  ancestorIds?: string[];
}

/** What the box shows besides the groups: every source, one group whole, or what a source holds. */
type View = { kind: 'browse' } | { kind: 'group'; key: string } | { kind: 'level'; level: Level };

function isCollectionRoot(root: KnowledgeBaseForChat): boolean {
  return (root.origin ?? '').toString().trim().toUpperCase() === 'COLLECTION';
}

function rootRow(root: KnowledgeBaseForChat): Row {
  const connector = root.connector?.trim() || root.subType?.trim() || (isCollectionRoot(root) ? 'KB' : '');
  // A connector's own name is often just the app's; the app is worth showing only when it adds something.
  const app = isCollectionRoot(root) || connector.toUpperCase() === 'KB' ? '' : connector;
  return {
    node: {
      id: root.id,
      name: root.name,
      nodeType: 'app',
      connector,
      hasChildren: root.hasChildren,
      ancestorIds: [],
      subtitle: app && app.toLowerCase() !== root.name.trim().toLowerCase() ? app : undefined,
    },
    subType: root.subType,
  };
}

// ── Hub roots: connector apps and collections ──

interface RootsState {
  items: KnowledgeBaseForChat[];
  nextCursor: string | null;
  status: 'loading' | 'ready' | 'error';
  loadingMore: boolean;
}

/**
 * Last roots seen, so reopening the menu shows them at once. Kept per user: the desktop app signs out without a
 * page load. An open within ROOTS_FRESH_MS of the fetch reuses them, and one while a fetch is in flight joins it: a
 * menu that opens and closes fast, or remounts, otherwise asked the server on every open, until the rate limit
 * refused the person's lookups.
 */
let rootsSeen: { userId: string; items: KnowledgeBaseForChat[]; nextCursor: string | null; at: number } | null = null;
let rootsInFlight: { userId: string; run: Promise<ListCollectionsForChatResult> } | null = null;
const ROOTS_FRESH_MS = 30_000;

// The stored profile is the users API's row, keyed `_id`: the session says who is signed in.
const rootsUserId = (): string | undefined => useAuthStore.getState().user?.id || getUserIdFromToken() || undefined;

function seenRoots(): KnowledgeBaseForChat[] | null {
  const userId = rootsUserId();
  return userId && rootsSeen?.userId === userId ? rootsSeen.items : null;
}

function freshRoots(): { items: KnowledgeBaseForChat[]; nextCursor: string | null } | null {
  const userId = rootsUserId();
  if (!userId || rootsSeen?.userId !== userId || Date.now() - rootsSeen.at >= ROOTS_FRESH_MS) return null;
  return rootsSeen;
}

/** The first page of roots: one request for every menu that asks while it is on its way. */
function firstRootsPage(): Promise<ListCollectionsForChatResult> {
  const userId = rootsUserId() ?? '';
  if (rootsInFlight && rootsInFlight.userId === userId) return rootsInFlight.run;
  const run = ChatApi.listCollectionsForChat({ cursor: null, limit: ROOTS_PAGE_SIZE }).finally(() => {
    if (rootsInFlight?.run === run) rootsInFlight = null;
  });
  rootsInFlight = { userId, run };
  return run;
}

function useHubRoots(enabled: boolean) {
  const [state, setState] = useState<RootsState>(() => {
    const seen = seenRoots();
    return { items: seen ?? [], nextCursor: null, status: seen ? 'ready' : 'loading', loadingMore: false };
  });
  const setCollectionNamesCache = useChatStore((s) => s.setCollectionNamesCache);
  const setCollectionMetaCache = useChatStore((s) => s.setCollectionMetaCache);

  const remember = useCallback(
    (items: KnowledgeBaseForChat[]) => {
      const names: Record<string, string> = {};
      const meta: Record<string, { name: string; nodeType: string; connector: string; ancestorIds: string[] }> = {};
      for (const item of items) {
        names[item.id] = item.name;
        meta[item.id] = { name: item.name, nodeType: item.nodeType, connector: item.connector ?? '', ancestorIds: [] };
      }
      setCollectionNamesCache(names);
      setCollectionMetaCache(meta);
    },
    [setCollectionNamesCache, setCollectionMetaCache]
  );

  const load = useCallback(
    async (cursor: string | null) => {
      const fresh = cursor ? null : freshRoots();
      if (fresh) {
        setState({ items: fresh.items, nextCursor: fresh.nextCursor, status: 'ready', loadingMore: false });
        return;
      }
      setState((s) => (cursor ? { ...s, loadingMore: true } : s.items.length ? s : { ...s, status: 'loading' }));
      try {
        const res = cursor ? await ChatApi.listCollectionsForChat({ cursor, limit: ROOTS_PAGE_SIZE }) : await firstRootsPage();
        remember(res.knowledgeBases);
        setState((s) => {
          const kept = cursor ? s.items : [];
          const seen = new Set(kept.map((item) => item.id));
          const items = [...kept, ...res.knowledgeBases.filter((item) => !seen.has(item.id))];
          const userId = rootsUserId();
          if (!cursor) rootsSeen = userId ? { userId, items, nextCursor: res.nextCursor, at: Date.now() } : null;
          return { items, nextCursor: res.nextCursor, status: 'ready', loadingMore: false };
        });
      } catch {
        setState((s) => (cursor ? { ...s, loadingMore: false } : { ...s, status: s.items.length ? 'ready' : 'error' }));
      }
    },
    [remember]
  );

  useEffect(() => {
    if (enabled) void load(null);
  }, [enabled, load]);

  return {
    ...state,
    retry: () => void load(null),
    loadMore: () => {
      if (state.nextCursor && !state.loadingMore) void load(state.nextCursor);
    },
  };
}

// ── Search under the current level ──

interface SearchState {
  items: KnowledgeHubNode[];
  status: 'idle' | 'loading' | 'ready' | 'error';
  /** Next page of the nested search; the search of the level alone is one page. */
  nextCursor: string | null;
  loadingMore: boolean;
}

const IDLE_SEARCH: SearchState = { items: [], status: 'idle', nextCursor: null, loadingMore: false };

function appendNamed(kept: KnowledgeHubNode[], more: KnowledgeHubNode[]): KnowledgeHubNode[] {
  const seen = new Set(kept.map((item) => item.id));
  const items = [...kept];
  for (const item of more) {
    if (!item.name || seen.has(item.id)) continue;
    seen.add(item.id);
    items.push(item);
  }
  return items;
}

function useMentionSearch(query: string, level: { id: string; nodeType: string } | null) {
  const [state, setState] = useState<SearchState>(IDLE_SEARCH);
  const [attempt, setAttempt] = useState(0);
  const levelId = level?.id;
  const levelType = level?.nodeType;
  // A page still in flight for an earlier query or level must not land in this one.
  const generation = useRef(0);

  useEffect(() => {
    generation.current += 1;
    if (query.length < MENTION_SEARCH_MIN_CHARS) {
      setState(IDLE_SEARCH);
      return;
    }
    const controller = new AbortController();
    setState((s) => ({ items: s.items, status: 'loading', nextCursor: null, loadingMore: false }));
    const parent = levelId && levelType ? { id: levelId, nodeType: levelType } : undefined;
    const timer = window.setTimeout(() => {
      // One branch failing still shows what the other found; only both failing is an error.
      const search = (flattened: boolean) =>
        KnowledgeHubApi.searchNodes({ q: query, parent, limit: SEARCH_LIMIT, signal: controller.signal, flattened })
          .catch((error: unknown) => {
            if (controller.signal.aborted) throw error;
            return null;
          });
      // This level first: a root collection is not inside a connector, so the flattened search never returns it.
      Promise.all([search(false), search(true)])
        .then(([here, nested]) => {
          if (controller.signal.aborted) return;
          if (here === null && nested === null) {
            setState({ ...IDLE_SEARCH, status: 'error' });
            return;
          }
          setState({
            items: appendNamed(appendNamed([], here?.items ?? []), nested?.items ?? []),
            status: 'ready',
            nextCursor: nested?.pagination?.nextCursor ?? null,
            loadingMore: false,
          });
        })
        .catch(() => {
          if (!controller.signal.aborted) setState({ ...IDLE_SEARCH, status: 'error' });
        });
    }, MENTION_SEARCH_DEBOUNCE_MS);
    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [query, levelId, levelType, attempt]);

  const { nextCursor, loadingMore, status } = state;
  const loadMore = useCallback(() => {
    if (!nextCursor || loadingMore || status !== 'ready') return;
    const pageOf = generation.current;
    const parent = levelId && levelType ? { id: levelId, nodeType: levelType } : undefined;
    setState((s) => ({ ...s, loadingMore: true }));
    KnowledgeHubApi.searchNodes({ q: query, parent, limit: SEARCH_LIMIT, cursor: nextCursor, flattened: true })
      .then((data) => {
        if (pageOf !== generation.current) return;
        setState((s) => ({
          ...s,
          items: appendNamed(s.items, data.items ?? []),
          nextCursor: data.pagination?.nextCursor ?? null,
          loadingMore: false,
        }));
      })
      .catch(() => {
        if (pageOf === generation.current) setState((s) => ({ ...s, loadingMore: false }));
      });
  }, [nextCursor, loadingMore, status, query, levelId, levelType]);

  const retry = useCallback(() => setAttempt((n) => n + 1), []);
  return { ...state, loadMore, retry };
}

// ── Search under a fixed set of scopes (a project's sources and its files) ──

/** Searches that run at once under a project's scopes; the others wait their turn. */
export const SCOPED_SEARCH_CONCURRENCY = 6;
/** A project search waits for a pause in typing this long: each query asks the server several times. */
export const SCOPED_SEARCH_DEBOUNCE_MS = 300;
/** Apps (connectors and collections) searched together in one request; more go in another, so the URL stays short. */
export const SCOPED_SEARCH_APPS_PER_REQUEST = 100;
/** Scopes that each need a request of their own (record groups, folders, records, the project's files), per query. */
export const SCOPED_SEARCH_MAX_SINGLE = 20;
const NO_ROOTS: readonly MentionNode[] = [];

interface SearchScope {
  id: string;
  nodeType: string;
}

/** One request of a scoped search: under one node, or under several apps at once. */
interface SearchUnit {
  key: string;
  parent?: SearchScope;
  connectorIds?: string[];
}

interface ScopedSearchPlan {
  /** In the order their results are listed: the order of the scopes they cover. */
  units: SearchUnit[];
  /** The same units, in the order they are asked. */
  asked: SearchUnit[];
  /** Scopes left out of this search. */
  skipped: number;
}

const scopeKey = (scope: SearchScope): string => `${scope.nodeType}:${scope.id}`;

/** One key for the scopes, each once, in their order. */
function scopesKey(scopes: readonly SearchScope[]): string {
  return [...new Set(scopes.map(scopeKey))].join('\u0000');
}

function scopesOfKey(key: string): SearchScope[] {
  if (!key) return [];
  return key.split('\u0000').map((entry) => {
    const colon = entry.indexOf(':');
    return { nodeType: entry.slice(0, colon), id: entry.slice(colon + 1) };
  });
}

/** Which one-by-one scopes the cap keeps first: containers hold more than a single record. */
const SINGLE_SCOPE_RANK: Record<string, number> = { recordGroup: 1, folder: 2, record: 4 };
const singleScopeRank = (scope: SearchScope, own: string | null): number =>
  scope.id === own ? 0 : (SINGLE_SCOPE_RANK[scope.nodeType] ?? 3);

/**
 * The requests for one query: the apps in one request per `SCOPED_SEARCH_APPS_PER_REQUEST` (the root search narrowed
 * with `connectorIds`), and every other scope in a request of its own, at most `SCOPED_SEARCH_MAX_SINGLE` of them:
 * `own` (the project's files) first, then record groups, folders and records, each kind in the order given. `own` is a
 * hidden collection the root search leaves out, so it is always searched on its own.
 */
function planScopedSearch(scopes: readonly SearchScope[], own: string | null): ScopedSearchPlan {
  const together = scopes.filter((scope) => scope.nodeType === 'app' && scope.id !== own);
  const alone = scopes.filter((scope) => !(scope.nodeType === 'app' && scope.id !== own));
  // A stable sort: each kind keeps the order given.
  const aloneAsked = [...alone].sort((a, b) => singleScopeRank(a, own) - singleScopeRank(b, own)).slice(0, SCOPED_SEARCH_MAX_SINGLE);
  const position = new Map(scopes.map((scope, i) => [scopeKey(scope), i]));
  const at = (scope: SearchScope) => position.get(scopeKey(scope)) ?? 0;
  const ranked: Array<{ unit: SearchUnit; at: number }> = [];
  for (let i = 0; i < together.length; i += SCOPED_SEARCH_APPS_PER_REQUEST) {
    const chunk = together.slice(i, i + SCOPED_SEARCH_APPS_PER_REQUEST);
    ranked.push({ unit: { key: `apps:${i}`, connectorIds: chunk.map((scope) => scope.id) }, at: at(chunk[0]) });
  }
  const single = aloneAsked.map((scope) => ({ unit: { key: scopeKey(scope), parent: scope }, at: at(scope) }));
  const units = [...ranked, ...single].sort((a, b) => a.at - b.at).map((entry) => entry.unit);
  const asked = [
    ...single.filter((entry) => entry.unit.parent?.id === own).map((entry) => entry.unit),
    ...ranked.map((entry) => entry.unit),
    ...single.filter((entry) => entry.unit.parent?.id !== own).map((entry) => entry.unit),
  ];
  return { units, asked, skipped: alone.length - aloneAsked.length };
}

function searchUnit(unit: SearchUnit, query: string, signal: AbortSignal, cursor?: string): Promise<KnowledgeHubApiResponse> {
  return KnowledgeHubApi.searchNodes({
    q: query,
    ...(unit.parent ? { parent: unit.parent } : { connectorIds: unit.connectorIds }),
    limit: SEARCH_LIMIT,
    ...(cursor ? { cursor } : {}),
    signal,
    flattened: true,
  });
}

/** Runs `task` over `items` in order, at most `limit` at a time; once `signal` aborts, none is started. */
async function eachBounded<T>(items: readonly T[], limit: number, signal: AbortSignal, task: (item: T) => Promise<void>): Promise<void> {
  let next = 0;
  const worker = async () => {
    while (next < items.length && !signal.aborted) {
      const item = items[next];
      next += 1;
      await task(item);
    }
  };
  await Promise.all(Array.from({ length: Math.min(limit, items.length) }, worker));
}

/** A refused search under one scope: the user may not open it, so nothing under it is theirs to find. */
const isRefusal = (err: unknown): boolean => {
  const status = (err as { statusCode?: number } | null)?.statusCode ?? 0;
  return status === 403 || status === 404;
};

/**
 * What `query` matches under `scopes`, and never outside them; `scopes` null: no search. A few requests run at once,
 * and a new query cancels what the last one still had running. Results keep the order of `scopes`. `own` (a scope id)
 * is the project's own collection: asked first, and on its own. `unsearched` counts the scopes left out of the search.
 * `leftOut` names scopes not to ask, read when a search starts: a change to it never restarts one. `excluded` says
 * whether the running search left a scope out.
 */
function useScopedSearch(query: string, scopes: readonly SearchScope[] | null, own: string | null, leftOut: (id: string) => boolean) {
  const [state, setState] = useState<SearchState & { unsearched: number }>({ ...IDLE_SEARCH, unsearched: 0 });
  const [attempt, setAttempt] = useState(0);
  const key = scopes ? scopesKey(scopes) : null;
  const leftOutNow = useRef(leftOut);
  useLayoutEffect(() => {
    leftOutNow.current = leftOut;
  });
  // Each request's next page; a page in flight for an earlier query or scope set must not land in this one.
  const cursors = useRef<Record<string, string>>({});
  const units = useRef<SearchUnit[]>([]);
  const generation = useRef(0);
  const moreRequest = useRef<AbortController | null>(null);
  const excludedIds = useRef<ReadonlySet<string>>(new Set());

  useEffect(() => {
    generation.current += 1;
    cursors.current = {};
    units.current = [];
    excludedIds.current = new Set();
    if (key === null || query.length < MENTION_SEARCH_MIN_CHARS) {
      setState({ ...IDLE_SEARCH, unsearched: 0 });
      return;
    }
    const scopes = scopesOfKey(key);
    excludedIds.current = new Set(scopes.filter((scope) => leftOutNow.current(scope.id)).map((scope) => scope.id));
    const plan = planScopedSearch(
      scopes.filter((scope) => !excludedIds.current.has(scope.id)),
      own
    );
    if (plan.units.length === 0) {
      setState({ ...IDLE_SEARCH, status: 'ready', unsearched: plan.skipped });
      return;
    }
    units.current = plan.units;
    const pageOf = generation.current;
    const controller = new AbortController();
    // Each request's answer: its items, or null when it failed.
    const found = new Map<string, KnowledgeHubNode[] | null>();
    const publish = () => {
      if (controller.signal.aborted || pageOf !== generation.current) return;
      const done = found.size === plan.units.length;
      // One request failing still shows what the others found; only all failing is an error.
      if (done && [...found.values()].every((items) => items === null)) {
        setState({ ...IDLE_SEARCH, status: 'error', unsearched: plan.skipped });
        return;
      }
      const items = plan.units.reduce<KnowledgeHubNode[]>((kept, unit) => appendNamed(kept, found.get(unit.key) ?? []), []);
      const more = done && Object.keys(cursors.current).length > 0;
      setState({ items, status: done ? 'ready' : 'loading', nextCursor: more ? 'more' : null, loadingMore: false, unsearched: plan.skipped });
    };
    setState((s) => ({ items: s.items, status: 'loading', nextCursor: null, loadingMore: false, unsearched: plan.skipped }));
    const timer = window.setTimeout(() => {
      void eachBounded(plan.asked, SCOPED_SEARCH_CONCURRENCY, controller.signal, async (unit) => {
        try {
          const res = await searchUnit(unit, query, controller.signal);
          if (controller.signal.aborted) return;
          found.set(unit.key, res.items ?? []);
          const cursor = res.pagination?.nextCursor;
          if (cursor) cursors.current[unit.key] = cursor;
        } catch (err) {
          if (controller.signal.aborted) return;
          // Under a scope it may not open the server answers like a missing node: nothing found there, not a failure.
          found.set(unit.key, unit.parent && isRefusal(err) ? [] : null);
        }
        publish();
      });
    }, SCOPED_SEARCH_DEBOUNCE_MS);
    return () => {
      window.clearTimeout(timer);
      controller.abort();
      moreRequest.current?.abort();
    };
  }, [query, key, own, attempt]);

  const { nextCursor, loadingMore, status } = state;
  const loadMore = useCallback(() => {
    if (!nextCursor || loadingMore || status !== 'ready' || key === null) return;
    const pageOf = generation.current;
    const order = units.current.map((unit) => unit.key);
    const byKey = new Map(units.current.map((unit) => [unit.key, unit]));
    const pending = Object.entries(cursors.current)
      .filter(([entry]) => byKey.has(entry))
      .sort(([a], [b]) => order.indexOf(a) - order.indexOf(b));
    const controller = new AbortController();
    moreRequest.current = controller;
    const pages = new Map<string, KnowledgeHubApiResponse | null>();
    setState((s) => ({ ...s, loadingMore: true }));
    void eachBounded(pending, SCOPED_SEARCH_CONCURRENCY, controller.signal, async ([entry, cursor]) => {
      const unit = byKey.get(entry);
      if (!unit) return;
      try {
        pages.set(entry, await searchUnit(unit, query, controller.signal, cursor));
      } catch {
        pages.set(entry, null);
      }
    }).then(() => {
      if (controller.signal.aborted || pageOf !== generation.current) return;
      const next: Record<string, string> = {};
      for (const [entry] of pending) {
        const res = pages.get(entry);
        // A page that failed keeps its cursor, so the next "more" asks it again.
        const cursor = res ? res.pagination?.nextCursor : cursors.current[entry];
        if (cursor) next[entry] = cursor;
      }
      cursors.current = next;
      setState((s) => ({
        ...s,
        items: pending.reduce((kept, [entry]) => appendNamed(kept, pages.get(entry)?.items ?? []), s.items),
        nextCursor: Object.keys(next).length > 0 ? 'more' : null,
        loadingMore: false,
      }));
    });
  }, [nextCursor, loadingMore, status, query, key]);

  const retry = useCallback(() => setAttempt((n) => n + 1), []);
  const excluded = useCallback((id: string) => excludedIds.current.has(id), []);
  return { ...state, loadMore, retry, excluded };
}

// ── Rows ──

function ariaCheckedOf(filters: ChatKnowledgeFilters, node: KnowledgeTreeNode, metaCache: Record<string, { ancestorIds?: string[] }>): boolean | 'mixed' {
  const state = checkStateOf(filters, node, (id) => metaCache[id]?.ancestorIds);
  return state === 'indeterminate' ? 'mixed' : state !== 'unchecked';
}

function RowCheckbox({
  node,
  filters,
  onSelectionChange,
  tickKey,
}: {
  node: KnowledgeTreeNode;
  filters: ChatKnowledgeFilters;
  onSelectionChange: (next: ChatKnowledgeFilters) => void;
  /** On the active row: where the menu's tick key finds this box. */
  tickKey?: React.MutableRefObject<(() => void) | null>;
}) {
  const selection = useNodeSelection(node, { filters, onSelectionChange });
  const { toggle } = selection;
  useEffect(() => {
    if (!tickKey) return undefined;
    tickKey.current = toggle;
    return () => {
      tickKey.current = null;
    };
  }, [tickKey, toggle]);
  return <NodeCheckbox name={node.name} description={node.subtitle} selection={selection} inOption />;
}

function NodeIcon({ row, size }: { row: Row; size: number }) {
  const { node } = row;
  if (node.nodeType === 'app' && (node.connector ?? '').trim().toUpperCase() === 'KB') {
    return <CollectionLeadingIcon sourceType="KB" size={size} />;
  }
  return (
    <KbNodeNameIcon
      isKnowledgeHub
      nodeType={node.nodeType as NodeType}
      connector={node.connector || null}
      subType={row.subType}
      mimeType={node.mimeType}
      extension={node.extension}
      name={node.name}
      size={size}
      isPlaceholder={row.isPlaceholder}
    />
  );
}

const iconBox: React.CSSProperties = {
  display: 'inline-flex',
  alignItems: 'center',
  justifyContent: 'center',
  width: 20,
  height: 20,
  flexShrink: 0,
  lineHeight: 0,
};

function ItemRow({
  id,
  item,
  active,
  height,
  onHover,
  onPick,
  onOpen,
  checkbox,
  checked,
}: {
  id: string;
  item: MentionMenuItem;
  active: boolean;
  height: number;
  onHover: () => void;
  onPick: () => void;
  onOpen: () => void;
  checkbox?: React.ReactNode;
  /** The row's tick, said on the option: the box in it is inert, out of the accessibility tree. */
  checked?: boolean | 'mixed';
}) {
  const wraps = Boolean(item.wrapDescription && item.description);
  return (
    <Flex
      align="center"
      gap="2"
      id={id}
      role="option"
      // The active option is the list's one tab stop (a list that scrolls needs a way in by keyboard: axe
      // scrollable-region-focusable). The composer keeps focus and takes Tab to pick, so focus never moves here.
      tabIndex={active ? 0 : -1}
      aria-selected={active}
      aria-checked={checked}
      aria-disabled={item.disabled || undefined}
      aria-label={item.ariaLabel}
      data-mention-active={active ? '' : undefined}
      data-mention-option={item.key}
      onMouseMove={onHover}
      onMouseDown={(event) => event.preventDefault()}
      onClick={item.disabled ? undefined : onPick}
      style={{
        minHeight: height,
        height: wraps ? undefined : height,
        flexShrink: 0,
        minWidth: 0,
        padding: wraps ? '6px 6px 6px 10px' : '0 6px 0 10px',
        borderRadius: 'var(--radius-2)',
        cursor: item.disabled ? 'not-allowed' : 'pointer',
        background: active ? 'var(--fill-muted)' : 'transparent',
        transition: 'background-color var(--motion-micro) var(--motion-ease)',
      }}
    >
      {checkbox ?? item.checkbox}
      {item.icon ? (
        <span style={{ ...iconBox, opacity: item.disabled ? 0.5 : 1 }} aria-hidden>
          {item.icon}
        </span>
      ) : null}
      <Flex
        direction={wraps ? 'column' : 'row'}
        align={wraps ? 'start' : 'center'}
        gap={wraps ? '0' : '2'}
        style={{ flex: 1, minWidth: 0 }}
      >
        <Text
          size="2"
          weight="medium"
          truncate
          title={item.label}
          data-testid="mention-label"
          style={{
            color: item.disabled ? 'var(--text-tertiary)' : 'var(--text-primary)',
            flexShrink: item.description && !wraps ? 0 : 1,
            maxWidth: item.description && !wraps ? '65%' : '100%',
            minWidth: 0,
          }}
        >
          {item.label}
        </Text>
        {item.description ? (
          wraps ? (
            <Text size="1" data-testid="mention-description" style={{ color: 'var(--text-secondary)', minWidth: 0, overflowWrap: 'anywhere', lineHeight: '16px' }}>
              {item.description}
            </Text>
          ) : (
            <>
              <Box aria-hidden style={{ width: 3, height: 3, borderRadius: '50%', background: 'var(--text-tertiary)', flexShrink: 0 }} />
              <Text size="2" truncate title={item.description} data-testid="mention-description" style={{ color: 'var(--text-secondary)', minWidth: 0 }}>
                {item.description}
              </Text>
            </>
          )
        ) : null}
      </Flex>
      {item.trailing}
      {item.canOpen ? (
        // Not a button: an option may hold no control (axe nested-interactive), and focus stays in the composer.
        // The keyboard opens a level with ArrowRight; this is the mouse's way in.
        <span
          aria-hidden
          data-mention-open=""
          onMouseDown={(event) => event.preventDefault()}
          onClick={(event) => {
            event.stopPropagation();
            onOpen();
          }}
          style={{
            width: openButtonSize(height),
            height: openButtonSize(height),
            flexShrink: 0,
            display: 'inline-flex',
            alignItems: 'center',
            justifyContent: 'center',
            border: 'none',
            padding: 0,
            borderRadius: 'var(--radius-1)',
            background: active ? 'var(--olive-5)' : 'transparent',
            color: active ? 'var(--slate-12)' : 'var(--slate-11)',
            cursor: 'pointer',
          }}
        >
          <MaterialIcon name="chevron_right" size={18} />
        </span>
      ) : null}
    </Flex>
  );
}

function MoreRow({
  id,
  label,
  active,
  height,
  onHover,
  onPick,
}: {
  id: string;
  label: string;
  active: boolean;
  height: number;
  onHover: () => void;
  onPick: () => void;
}) {
  return (
    <Flex
      align="center"
      gap="2"
      id={id}
      role="option"
      tabIndex={active ? 0 : -1}
      aria-selected={active}
      data-mention-active={active ? '' : undefined}
      data-mention-more=""
      onMouseMove={onHover}
      onMouseDown={(event) => event.preventDefault()}
      onClick={onPick}
      style={{
        height,
        flexShrink: 0,
        padding: '0 6px 0 10px',
        borderRadius: 'var(--radius-2)',
        cursor: 'pointer',
        background: active ? 'var(--fill-muted)' : 'transparent',
        transition: 'background-color var(--motion-micro) var(--motion-ease)',
      }}
    >
      <Text size="2" weight="medium" truncate data-testid="mention-label" style={{ flex: 1, minWidth: 0, color: 'var(--accent-11)' }}>
        {label}
      </Text>
      <MaterialIcon name="chevron_right" size={18} color="var(--text-tertiary)" />
    </Flex>
  );
}

function Note({ children, tone = 'muted', action }: { children: React.ReactNode; tone?: 'muted' | 'error'; action?: React.ReactNode }) {
  return (
    <Flex align="center" gap="2" role={tone === 'error' ? 'alert' : 'status'} style={{ minHeight: ROW_HEIGHT, padding: '0 10px' }}>
      <Text size="2" style={{ color: tone === 'error' ? 'var(--red-11)' : 'var(--slate-11)' }}>
        {children}
      </Text>
      {action}
    </Flex>
  );
}

/** A line about the whole group, under its label: compact, so the rows and "N more" still fit above the fold. */
function GroupNote({ children }: { children: React.ReactNode }) {
  return (
    <Text as="div" size="1" role="status" style={{ color: 'var(--text-secondary)', padding: '0 10px 6px', flexShrink: 0 }}>
      {children}
    </Text>
  );
}

/** The smallest pointer target on a desktop (WCAG 2.2, 2.5.8); a phone gets a finger-sized one (`minSize`). */
const RETRY_MIN_HEIGHT = 24;

function RetryButton({
  onClick,
  minSize,
  id,
  active,
  describedBy,
}: {
  onClick: () => void;
  minSize?: number;
  id?: string;
  /** The active place of the menu's keys (the composer keeps the focus): ringed as a focused button is. */
  active?: boolean;
  describedBy?: string;
}) {
  const { t } = useTranslation();
  return (
    <button
      type="button"
      id={id}
      aria-describedby={describedBy}
      onMouseDown={(event) => event.preventDefault()}
      onClick={onClick}
      style={{
        background: 'none',
        border: 'none',
        padding: minSize ? '0 var(--space-2)' : '0 2px',
        // A button does not take the page's font by itself.
        fontFamily: 'inherit',
        fontSize: 13,
        cursor: 'pointer',
        color: 'var(--accent-11)',
        flexShrink: 0,
        borderRadius: 'var(--radius-1)',
        minHeight: minSize ?? RETRY_MIN_HEIGHT,
        ...(minSize ? { minWidth: minSize } : {}),
        ...(active ? { outline: '2px solid var(--focus-8)', outlineOffset: -2 } : {}),
      }}
    >
      {t('chat.treeRetry')}
    </button>
  );
}

/**
 * Some of a group's sources failed to load: a compact line with Retry, shown where it is seen without scrolling (under
 * its group's label, or above the list when other groups come first).
 */
function GroupNotice({
  text,
  onRetry,
  retrySize,
  pinned,
  retryId,
  retryActive,
}: {
  text: string;
  onRetry?: () => void;
  retrySize?: number;
  pinned?: boolean;
  /** Id of Try again, the menu's keys' active place when `retryActive`. */
  retryId?: string;
  retryActive?: boolean;
}) {
  const textId = retryId ? `${retryId}-text` : undefined;
  return (
    <Flex
      align="center"
      gap="2"
      role="alert"
      data-testid="mention-group-notice"
      style={{ padding: pinned ? '6px 10px 0' : '0 10px 6px', flexShrink: 0, minWidth: 0 }}
    >
      <Text id={textId} size="1" style={{ color: 'var(--text-secondary)', minWidth: 0 }}>
        {text}
      </Text>
      {onRetry ? <RetryButton onClick={onRetry} minSize={retrySize} id={retryId} active={retryActive} describedBy={textId} /> : null}
    </Flex>
  );
}

function SectionLabel({ id, children, hint }: { id: string; children: React.ReactNode; hint?: string }) {
  return (
    <Text
      as="div"
      id={id}
      size="1"
      weight="medium"
      style={{ color: 'var(--text-secondary)', letterSpacing: '0.04px', padding: '10px 10px 6px', flexShrink: 0 }}
    >
      {children}
      {hint ? <span style={{ color: 'var(--text-secondary)', fontWeight: 400 }}>{` · ${hint}`}</span> : null}
    </Text>
  );
}

function readKeysHintSeen(): boolean {
  try {
    return window.localStorage.getItem(KEYS_HINT_KEY) === '1';
  } catch {
    return true;
  }
}

function markKeysHintSeen(): void {
  try {
    window.localStorage.setItem(KEYS_HINT_KEY, '1');
  } catch {
    // Shown again next time: harmless.
  }
}

/** `projectFiles`: the project's own collection and the name to show for it; its stored name is an internal id. */
function searchRow(
  item: KnowledgeHubNode,
  metaCache: Record<string, { name: string; ancestorIds?: string[] }>,
  projectFiles: { id: string; label: string } | null
): Row {
  const ancestorIds = item.nodeType === 'app' ? [] : metaCache[item.id]?.ancestorIds;
  const placeName = (id: string | undefined, name: string | undefined) => (id && id === projectFiles?.id ? projectFiles.label : name);
  const path = (ancestorIds ?? []).map((id) => placeName(id, metaCache[id]?.name)).filter(Boolean);
  const connector = item.connector || (item.origin === 'COLLECTION' ? 'KB' : '');
  return {
    node: {
      id: item.id,
      name: item.name,
      nodeType: item.nodeType,
      connector,
      hasChildren: item.hasChildren,
      ancestorIds: ancestorIds ?? [],
      placeUnknown: !ancestorIds,
      mimeType: item.mimeType,
      extension: item.extension,
      subtitle: path.length > 0 ? path.join(' / ') : placeName(item.parent?.id, item.parent?.name) || undefined,
    },
    subType: item.subType,
    isPlaceholder: item.isPlaceholder,
  };
}

// Source rows are known by identity, so a host item whose key or value looks like one is never read as one.
const SOURCE_ROWS = new WeakSet<object>();
const rowOfItem = (item: MentionMenuItem): Row | null =>
  typeof item.value === 'object' && item.value !== null && SOURCE_ROWS.has(item.value) ? (item.value as Row) : null;

// ── The menu ──

/**
 * What `@` opens: the host's groups (people, agents) and the Sources group, each a few rows with "N more", or what
 * the typed name matches in each. A source opens in the same box (Back, or ← and Backspace in an empty query), and
 * "Browse all sources" lists them all. A source row's checkbox, when the composer passes a selection, scopes the chat
 * as the picker does; picking the row names it in the message.
 */
export const MentionMenu = forwardRef<MentionMenuHandle, MentionMenuProps>(function MentionMenu(
  {
    query,
    parent,
    selection,
    onSelectionChange,
    onPick,
    onNoMatches,
    onClearQuery,
    maxHeight,
    listId,
    onActiveChange,
    groups: hostGroups,
    sources = {},
    footer,
    manualHighlight = false,
    listLabel,
  },
  ref
) {
  const { t } = useTranslation();
  const isMobile = useMentionPhoneLayout();
  const rowHeight = isMobile ? ROW_HEIGHT_PHONE : ROW_HEIGHT;
  const metaCache = useChatStore((s) => s.collectionMetaCache);
  const userId = useAuthStore((s) => s.user?.id ?? null);
  const [stack, setStack] = useState<View[]>([]);
  const [activeIndex, setActiveIndex] = useState(0);
  // With `manualHighlight`, no row is active until the user moves to one; typing on takes it away again.
  const [idle, setIdle] = useState(manualHighlight);
  // The keys' active place is the line's Try again instead of a row (see `retryStop`).
  const [retryActive, setRetryActive] = useState(false);
  const [atEnd, setAtEnd] = useState(true);
  const [recentTick, setRecentTick] = useState(0);
  const listRef = useRef<HTMLDivElement | null>(null);
  const [showKeysHint] = useState(() => footer === undefined && !readKeysHintSeen());
  useEffect(() => {
    if (showKeysHint) markKeysHintSeen();
  }, [showKeysHint]);

  const top = stack[stack.length - 1] ?? null;
  const levels = stack.flatMap((view) => (view.kind === 'level' ? [view.level] : []));
  const opened = top?.kind === 'level' ? top.level : null;
  const parentLevel: Level | null = parent ? { id: parent.id, name: '', nodeType: parent.nodeType } : null;
  // Inside a source, or under the composer's own node, unless every source was asked for.
  const level: Level | null = opened ?? (top?.kind === 'browse' ? null : parentLevel);
  const levelPlace =
    level === null
      ? undefined
      : level.nodeType === 'app'
        ? []
        : (level.ancestorIds ?? metaCache[level.id]?.ancestorIds);

  const filter = query.trim();
  const searching = filter.length >= MENTION_SEARCH_MIN_CHARS;
  // A project's chat: its sources are the only roots, and nothing outside them is listed or searched.
  const scoped = sources.onlyUnder != null;
  const preferred = !scoped && sources.preferred && sources.preferred.length > 0 && top === null ? sources.preferred : null;
  const sourcesShown = !sources.hidden || (top !== null && top.kind !== 'group');
  const roots = useHubRoots(!scoped && sourcesShown && level === null && (preferred === null || top?.kind === 'browse'));
  const children = useNodeChildren(sourcesShown ? (level?.nodeType ?? '') : '', sourcesShown ? (level?.id ?? '') : '');
  const projectFilesId = scoped && sourcesShown ? (sources.projectFiles ?? null) : null;
  // Projects keep their collections as apps of the Knowledge Hub.
  const files = useNodeChildren(projectFilesId ? 'app' : '', projectFilesId ?? '');
  const scopeRoots: readonly MentionNode[] = scoped && sourcesShown ? (sources.onlyUnder ?? NO_ROOTS) : NO_ROOTS;
  // Whether each root can be opened is learnt from its place: a refused lookup marks it unavailable.
  const rootPlaces = useNodePlaces(scopeRoots.map(({ id, nodeType }) => ({ id, nodeType })));
  const failedRoots = rootPlaces.failed;
  const readableRoots = scopeRoots.filter((node) => metaCache[node.id]?.ancestorIds !== undefined && !metaCache[node.id]?.unavailable);
  // A root whose lookup failed is not waited for, also while it is asked again and in a menu opened after it failed:
  // the group says so and offers to ask again until it loads.
  const rootsPending = scopeRoots.some(
    (node) => metaCache[node.id]?.ancestorIds === undefined && !metaCache[node.id]?.unavailable && !rootPlaces.failing.includes(node.id)
  );
  // Every project source is searched, placed or not: the server answers nothing under one the user cannot open, so a
  // lookup that settles never restarts a search. Those already known refused, or whose lookup gave up, are left out
  // when a search starts. The project's files are searched with them, and asked first. The search keys on the ids, so
  // a new array each render starts nothing.
  const searchScopes: SearchScope[] = [
    ...scopeRoots.map(({ id, nodeType }) => ({ id, nodeType })),
    ...(projectFilesId ? [{ id: projectFilesId, nodeType: 'app' }] : []),
  ];
  const rootLeftOut = useCallback(
    (id: string) => id !== projectFilesId && (Boolean(useChatStore.getState().collectionMetaCache[id]?.unavailable) || failedRoots.includes(id)),
    [projectFilesId, failedRoots]
  );
  const scopedSearch = useScopedSearch(
    sourcesShown && searching && scoped && level === null ? filter : '',
    scoped && level === null ? searchScopes : null,
    projectFilesId,
    rootLeftOut
  );
  const rootsNotice =
    scoped && rootPlaces.failing.length > 0
      ? {
          text: t('chat.atMenu.projectSourcesFailed', { defaultValue: "Some project sources couldn't be loaded." }),
          onRetry: () => {
            // A source the running search left out (its lookup had given up) is searched again once asked again; one the
            // search already covers is not.
            const searchAgain = failedRoots.some(scopedSearch.excluded);
            rootPlaces.retry();
            if (searchAgain) scopedSearch.retry();
          },
        }
      : undefined;
  const hubSearch = useMentionSearch(sourcesShown && searching && !(scoped && level === null) ? filter : '', level);
  const search = scoped && level === null ? scopedSearch : hubSearch;
  const searchNote =
    scoped && level === null && scopedSearch.unsearched > 0
      ? t('chat.atMenu.someSourcesNotSearched', { defaultValue: "Some sources weren't searched. Open a source to search inside it." })
      : undefined;

  const checkable = Boolean(selection && onSelectionChange);
  // A tick in Browse all sources, or anywhere opened from it, says so.
  const browsing = stack.some((view) => view.kind === 'browse');
  const browseChange = useCallback(
    (next: ChatKnowledgeFilters) => onSelectionChange?.(next, { browse: true }),
    [onSelectionChange]
  );
  // The active row's checkbox, when it has one.
  const tickKey = useRef<(() => void) | null>(null);
  useSelectionPlaces(selection ?? { apps: [], kb: [] });
  useNodePlaces(checkable && level && levelPlace === undefined ? [{ id: level.id, nodeType: level.nodeType }] : []);
  useNodePlaces(
    checkable && searching
      ? search.items.filter((item) => item.nodeType !== 'app').map((item) => ({ id: item.id, nodeType: item.nodeType }))
      : []
  );

  // eslint-disable-next-line react-hooks/exhaustive-deps -- `recentTick` re-reads what a pick stored
  const recent = useMemo(() => recentSourceTimes(readRecentSources(userId)), [userId, recentTick]);
  const sourceItem = useCallback(
    (row: Row): MentionMenuItem => {
      SOURCE_ROWS.add(row);
      return {
        key: `source:${row.node.id}`,
        label: row.node.name,
        description: row.node.subtitle,
        icon: <NodeIcon row={row} size={18} />,
        canOpen: Boolean(row.node.hasChildren),
        recentAt: recent.get(row.node.id),
        value: row,
      };
    },
    [recent]
  );

  const searchStatus: MentionGroupStatus = search.status === 'error' ? 'error' : search.status === 'ready' ? 'ready' : 'loading';
  const childrenReady = level !== null && children.status === 'ready' && children.loadedFor === level.id;
  const childrenStatus: MentionGroupStatus =
    level !== null && (children.loadedFor === level.id || children.status === 'error') ? children.status : 'loading';
  const ancestorIds = level && levelPlace ? [...levelPlace, level.id] : [];
  const childRows: Row[] = (childrenReady ? children.items : [])
    .filter((item) => item.name)
    .map((item) => ({
      node: {
        id: item.id,
        name: item.name,
        nodeType: item.nodeType,
        connector: item.connector ?? level?.connector,
        hasChildren: item.hasChildren,
        ancestorIds,
        placeUnknown: !levelPlace,
        mimeType: item.mimeType,
        extension: item.extension,
      },
      subType: item.subType,
      isPlaceholder: item.isPlaceholder,
    }));
  const scopeRootRows: Row[] = readableRoots.map((node) => {
    const meta = metaCache[node.id];
    return {
      node: {
        id: node.id,
        name: meta?.name || node.name,
        nodeType: node.nodeType,
        connector: node.connector || meta?.connector || '',
        hasChildren: node.nodeType !== 'record',
        ancestorIds: meta?.ancestorIds ?? [],
        extension: node.extension ?? meta?.extension,
        mimeType: node.mimeType ?? meta?.mimeType,
      },
    };
  });
  const scopeRootItems = scopeRootRows.map(sourceItem);
  const fileRows: Row[] = (projectFilesId && files.loadedFor === projectFilesId ? files.items : [])
    .filter((item) => item.name)
    .map((item) => ({
      node: {
        id: item.id,
        name: item.name,
        nodeType: item.nodeType,
        connector: item.connector || 'KB',
        hasChildren: item.hasChildren,
        ancestorIds: [projectFilesId ?? ''],
        mimeType: item.mimeType,
        extension: item.extension,
      },
      subType: item.subType,
      isPlaceholder: item.isPlaceholder,
    }));
  const filesStatus: MentionGroupStatus =
    projectFilesId && (files.loadedFor === projectFilesId || files.status === 'error') ? files.status : 'loading';
  const projectFilesLabel = t('chat.atMenu.projectFiles', { defaultValue: 'Project files' });
  const remoteSearchItems = search.items.map((item) =>
    sourceItem(searchRow(item, metaCache, projectFilesId ? { id: projectFilesId, label: projectFilesLabel } : null))
  );
  // A root's own name: the search under it returns what it holds, not the root.
  const searchItems =
    scoped && level === null
      ? [
          ...filterMentionItems(scopeRootItems, filter),
          ...remoteSearchItems.filter((item) => !readableRoots.some((node) => `source:${node.id}` === item.key)),
        ]
      : remoteSearchItems;
  const rootItems = roots.items.filter((root) => root.name);
  const appItems = rootItems.filter((root) => !isCollectionRoot(root)).map((root) => sourceItem(rootRow(root)));
  const collectionItems = rootItems.filter(isCollectionRoot).map((root) => sourceItem(rootRow(root)));
  const browse = { label: t('chat.atMenu.browseSources', { defaultValue: 'Browse all sources' }), open: () => push({ kind: 'browse' }) };
  const sourcesLabel = t('chat.atMenu.sources', { defaultValue: 'Sources' });
  const searchGroup = (limit: number): MentionGroupView => ({
    key: 'sources',
    label: sourcesLabel,
    items: rankMentionItems(searchItems, filter),
    limit,
    status: searchStatus,
    onRetry: search.retry,
    hasMore: Boolean(search.nextCursor),
    loadMore: search.loadMore,
    notice: scoped && level === null ? rootsNotice : undefined,
    note: searchNote,
  });

  // The Sources group as the groups show it: a few rows, and the way to every source.
  let sourceGroups: MentionGroupView[] = [];
  if (sources.hidden) {
    sourceGroups = [];
  } else if (searching) {
    // The note under the label takes a row's room, so "N more" still shows above the fold on a phone.
    sourceGroups = [searchGroup(searchNote ? MENTION_SEARCH_GROUP_ROWS - 1 : MENTION_SEARCH_GROUP_ROWS)];
  } else if (parentLevel) {
    sourceGroups = [
      {
        key: 'sources',
        label: sourcesLabel,
        items: filterMentionItems(childRows.map(sourceItem), filter),
        limit: MENTION_SOURCE_ROWS,
        status: childrenStatus,
        onRetry: children.retry,
        noMore: true,
      },
      { key: 'browse', items: [], limit: 0, status: 'ready', browse },
    ];
  } else if (scoped) {
    sourceGroups = [
      {
        key: 'sources',
        label: sourcesLabel,
        items: filterMentionItems(scopeRootItems, filter),
        limit: MENTION_SOURCE_ROWS,
        status: readableRoots.length === 0 && rootsPending ? 'loading' : 'ready',
        notice: rootsNotice,
      },
      ...(projectFilesId
        ? [
            {
              key: 'projectFiles',
              label: projectFilesLabel,
              items: filterMentionItems(fileRows.map(sourceItem), filter),
              limit: MENTION_SOURCE_ROWS,
              status: filesStatus,
              onRetry: files.retry,
              hasMore: Boolean(files.nextCursor),
              loadMore: files.loadMore,
            },
          ]
        : []),
    ];
  } else if (preferred) {
    const rows = preferred.map((node) => sourceItem({ node: { ...node, ancestorIds: [], hasChildren: false } }));
    sourceGroups = [
      { key: 'sources', label: sourcesLabel, items: filterMentionItems(rows, filter), limit: MENTION_SOURCE_ROWS, status: 'ready', noMore: true },
      { key: 'browse', items: [], limit: 0, status: 'ready', browse },
    ];
  } else {
    sourceGroups = [
      {
        key: 'apps',
        label: t('chat.mentionYourApps', { defaultValue: 'Your apps' }),
        items: filterMentionItems(appItems, filter),
        limit: MENTION_SOURCE_ROWS_PER_KIND,
        status: roots.status,
        onRetry: roots.retry,
        noMore: true,
      },
      {
        key: 'collections',
        label: t('chat.mentionCollections', { defaultValue: 'Collections' }),
        items: filterMentionItems(collectionItems, filter),
        limit: MENTION_SOURCE_ROWS_PER_KIND,
        // The apps group says the roots are loading or failed; once is enough.
        status: 'ready',
        noMore: true,
      },
      ...(roots.status === 'ready' && rootItems.length > 0 ? [{ key: 'browse', items: [], limit: 0, status: 'ready' as const, browse }] : []),
    ];
  }
  const extra = hostGroups ?? [];
  const allGroups = sources.first ? [...sourceGroups, ...extra] : [...extra, ...sourceGroups];

  let sections: MentionMenuSection[] = [];
  let hasMore = false;
  let loadMore: () => void = () => {};
  let heading: string | null = null;
  const unlimited = Number.POSITIVE_INFINITY;
  if (top === null) {
    sections = layoutMentionGroups(allGroups);
  } else if (top.kind === 'group') {
    const group = top.key === 'sources' && searching ? searchGroup(unlimited) : allGroups.find((g) => g.key === top.key);
    heading = group?.label ?? null;
    sections = group ? layoutMentionGroups([group], { expanded: group.key }) : [];
    hasMore = Boolean(group?.hasMore);
    loadMore = group?.loadMore ?? (() => {});
  } else if (top.kind === 'browse') {
    heading = t('chat.atMenu.allSources', { defaultValue: 'All sources' });
    if (searching) {
      sections = layoutMentionGroups([searchGroup(unlimited)], { expanded: 'sources' });
      hasMore = Boolean(search.nextCursor);
      loadMore = search.loadMore;
    } else {
      sections = layoutMentionGroups(
        [
          { key: 'apps', label: t('chat.mentionYourApps', { defaultValue: 'Your apps' }), items: filterMentionItems(appItems, filter), limit: unlimited, status: roots.status, onRetry: roots.retry, noMore: true },
          { key: 'collections', label: t('chat.mentionCollections', { defaultValue: 'Collections' }), items: filterMentionItems(collectionItems, filter), limit: unlimited, status: 'ready', noMore: true },
        ],
        { maxRows: unlimited },
      );
      hasMore = Boolean(roots.nextCursor);
      loadMore = roots.loadMore;
    }
  } else {
    heading = levels.map((l) => l.name).join(' / ');
    if (searching) {
      sections = layoutMentionGroups([{ ...searchGroup(unlimited), label: undefined }], { expanded: 'sources' });
      hasMore = Boolean(search.nextCursor);
      loadMore = search.loadMore;
    } else {
      sections = layoutMentionGroups(
        [{ key: `level:${top.level.id}`, items: filterMentionItems(childRows.map(sourceItem), filter), limit: unlimited, status: childrenStatus, onRetry: children.retry, noMore: true }],
        { expanded: `level:${top.level.id}` },
      );
      // An empty level that loaded is still a section: it says so.
      if (sections[0]) sections[0] = { ...sections[0], group: { ...sections[0].group, status: childrenStatus } };
      hasMore = Boolean(children.nextCursor);
      loadMore = children.loadMore;
    }
  }

  const rows: MentionMenuRow[] = sections.flatMap((section) => section.rows);
  const loading = sections.some((section) => section.group.status === 'loading');
  const viewKey = `${stack.length}|${top?.kind ?? 'groups'}|${opened?.id ?? ''}|${searching ? filter : ''}`;
  const clampedIndex = Math.min(activeIndex, Math.max(rows.length - 1, 0));

  useEffect(() => {
    setIdle(manualHighlight);
  }, [query, manualHighlight]);

  useEffect(() => {
    setActiveIndex(0);
    setRetryActive(false);
    listRef.current?.scrollTo?.({ top: 0 });
  }, [viewKey]);

  // The "couldn't be loaded" line's Try again is a place of the keys, as the rows are, so it is reached without the
  // pointer: above the first row and past the last (it shows above them), or alone when no row shows. The composer
  // keeps the focus, so Tab and Enter still pick a row; on Try again, Enter, Space or Tab press it.
  const retryNotice = sections.find((section) => section.group.notice?.onRetry)?.group.notice;
  const retryStop = retryNotice?.onRetry;
  const onRetryStop = retryActive && retryStop !== undefined;
  const retryId = `${listId}-retry`;
  useEffect(() => {
    if (!retryStop) setRetryActive(false);
  }, [retryStop]);

  const { fromPointer } = useActiveOptionInView(listRef, '[data-mention-active]', idle || onRetryStop ? undefined : clampedIndex);

  const activeId = onRetryStop ? retryId : rows.length > 0 && !idle ? `${listId}-${clampedIndex}` : undefined;
  useEffect(() => {
    onActiveChange(activeId);
  }, [activeId, onActiveChange]);
  useEffect(() => () => onActiveChange(undefined), [onActiveChange]);

  const settled = !sections.some((section) => section.group.status === 'loading') && (!searching || search.status === 'ready' || sources.hidden);
  const noMatches = searching && settled && rows.every((row) => row.type !== 'item');
  const onNoMatchesRef = useRef(onNoMatches);
  useEffect(() => {
    onNoMatchesRef.current = onNoMatches;
  }, [onNoMatches]);
  useEffect(() => {
    if (noMatches) onNoMatchesRef.current?.();
  }, [noMatches, filter]);

  const measureEnd = useCallback(() => {
    const list = listRef.current;
    if (!list) return;
    const remaining = list.scrollHeight - list.scrollTop - list.clientHeight;
    setAtEnd(remaining <= 1);
    if (remaining < LOAD_MORE_EDGE_PX && hasMore) loadMore();
  }, [hasMore, loadMore]);

  useLayoutEffect(measureEnd, [rows.length, loading, measureEnd]);

  function push(view: View) {
    setStack((views) => [...views, view]);
  }

  const open = useCallback(
    (row: Row) => {
      if (!row.node.hasChildren) return;
      push({
        kind: 'level',
        level: {
          id: row.node.id,
          name: row.node.name,
          nodeType: row.node.nodeType,
          connector: row.node.connector,
          ancestorIds: row.node.placeUnknown ? undefined : row.node.ancestorIds,
        },
      });
      if (filter) onClearQuery();
    },
    [filter, onClearQuery]
  );

  const back = useCallback(() => {
    setStack((views) => views.slice(0, -1));
    if (filter) onClearQuery();
  }, [filter, onClearQuery]);

  const pickItem = useCallback(
    (item: MentionMenuItem) => {
      if (item.disabled) return;
      const row = rowOfItem(item);
      if (!row) {
        onPick({ kind: 'item', item });
        return;
      }
      const node: MentionNode = {
        id: row.node.id,
        name: row.node.name,
        nodeType: row.node.nodeType,
        connector: row.node.connector ?? '',
        extension: row.node.extension,
        mimeType: row.node.mimeType,
      };
      rememberRecentSources(userId, [node]);
      setRecentTick((n) => n + 1);
      onPick({ kind: 'source', node });
    },
    [onPick, userId]
  );

  const activate = useCallback(
    (row: MentionMenuRow) => {
      if (row.type === 'item') {
        pickItem(row.item);
        return;
      }
      if (row.browse) {
        row.browse.open();
        if (filter) onClearQuery();
        return;
      }
      push({ kind: 'group', key: row.groupKey });
      const group = allGroups.find((g) => g.key === row.groupKey);
      if (group?.hasMore) group.loadMore?.();
    },
    [pickItem, filter, onClearQuery, allGroups]
  );

  useImperativeHandle(
    ref,
    () => ({
      keyDown: (event, caretAtEnd) => {
        const row = idle ? undefined : rows[clampedIndex];
        const composing = event.isComposing ?? event.nativeEvent?.isComposing ?? false;
        // Alt+Enter ticks the row: a space must stay a space, for a name that has one.
        const ticking = checkable && event.altKey && event.key === 'Enter';
        // Selection, word and line moves, and IME input belong to the text.
        if (composing || (event.altKey && !ticking) || event.ctrlKey || event.metaKey) return false;
        if (event.shiftKey && event.key !== 'Enter') return false;
        if (onRetryStop) {
          switch (event.key) {
            case 'Enter':
            case 'Tab':
            case ' ':
              event.preventDefault();
              retryStop();
              return true;
            case 'ArrowDown':
            case 'ArrowUp':
              event.preventDefault();
              if (rows.length > 0) {
                setRetryActive(false);
                setIdle(false);
                setActiveIndex(event.key === 'ArrowDown' ? 0 : rows.length - 1);
              }
              return true;
            default:
              setRetryActive(false);
              return false;
          }
        }
        switch (event.key) {
          case 'ArrowDown':
            if (rows.length === 0) {
              if (!retryStop) return false;
              event.preventDefault();
              setRetryActive(true);
              return true;
            }
            event.preventDefault();
            if (retryStop && !idle && clampedIndex === rows.length - 1 && !hasMore) {
              setRetryActive(true);
              return true;
            }
            setIdle(false);
            setActiveIndex(idle ? 0 : (clampedIndex + 1) % rows.length);
            if (clampedIndex + 1 >= rows.length - 1 && hasMore) loadMore();
            return true;
          case 'ArrowUp':
            if (rows.length === 0) {
              if (!retryStop) return false;
              event.preventDefault();
              setRetryActive(true);
              return true;
            }
            event.preventDefault();
            if (retryStop && !idle && clampedIndex === 0) {
              setRetryActive(true);
              return true;
            }
            setIdle(false);
            setActiveIndex(idle ? rows.length - 1 : (clampedIndex - 1 + rows.length) % rows.length);
            return true;
          case 'ArrowRight': {
            const source = row?.type === 'item' ? rowOfItem(row.item) : null;
            if (!caretAtEnd || !source?.node.hasChildren) return false;
            event.preventDefault();
            open(source);
            return true;
          }
          case 'ArrowLeft':
          case 'Backspace':
            if (query !== '' || stack.length === 0) return false;
            event.preventDefault();
            back();
            return true;
          case 'Enter':
          case 'Tab': {
            if (event.shiftKey) return false;
            const group = row ? sections.find((section) => section.group.key === row.groupKey)?.group : undefined;
            // The rows shown are the previous query's until this one's search answers.
            if (searching && group?.status === 'loading') {
              event.preventDefault();
              return true;
            }
            if (row) {
              event.preventDefault();
              if (ticking) tickKey.current?.();
              else activate(row);
              return true;
            }
            // Nothing to pick: Tab goes to Try again when the line shows one, as the arrows do, and keeps the menu open.
            if (event.key === 'Tab' && retryStop) {
              event.preventDefault();
              setRetryActive(true);
              return true;
            }
            // Otherwise, even while a search still runs, the key does what it does in the text (Enter sends).
            return false;
          }
          default:
            return false;
        }
      },
    }),
    [rows, clampedIndex, idle, hasMore, loadMore, open, back, stack.length, query, sections, searching, activate, checkable, onRetryStop, retryStop]
  );

  const empty =
    searching || filter
      ? t('chat.atMenu.noMatches', { defaultValue: 'No matches' })
      : opened
        ? t('chat.treeEmpty')
        : t('chat.noCollectionsAvailable');
  const nothingShown =
    rows.length === 0 && !loading && !sections.some((section) => section.group.status === 'error' || section.group.notice || section.group.note);
  const showShortHint = nothingShown && !searching && filter.length > 0;
  const drilled = top !== null;
  const boxHeight = drilled ? Math.min(DRILLED_HEIGHT, maxHeight) : undefined;
  const footerNode =
    footer === undefined
      ? showKeysHint
        ? checkable
          ? t('chat.atMenu.keysHintTick', { defaultValue: '↑ ↓ to move · Enter to pick · Alt+Enter to tick · → to open a source · Esc to close' })
          : t('chat.atMenu.keysHint', { defaultValue: '↑ ↓ to move · Enter to pick · → to open a source · Esc to close' })
        : null
      : footer;
  const backLabel = t('chat.mentionBack', { defaultValue: 'Back' });
  // A group's "couldn't be loaded" line goes under its label when the group comes first; below other groups it would
  // sit past the fold, so it shows above the list instead.
  const pinnedNotice = nothingShown ? undefined : sections.find((section, i) => i > 0 && section.group.notice)?.group.notice;
  const retrySize = isMobile ? ROW_HEIGHT_PHONE : undefined;
  let rowIndex = 0;

  return (
    <Flex
      direction="column"
      style={{ maxHeight, height: boxHeight, minWidth: 0 }}
    >
      {drilled ? (
        <Flex align="center" gap="2" style={{ padding: '6px 6px 8px', flexShrink: 0, minWidth: 0 }}>
          <button
            type="button"
            aria-label={backLabel}
            onMouseDown={(event) => event.preventDefault()}
            onClick={back}
            style={{
              width: 24,
              height: 24,
              flexShrink: 0,
              display: 'inline-flex',
              alignItems: 'center',
              justifyContent: 'center',
              border: 'none',
              padding: 0,
              borderRadius: 'var(--radius-1)',
              background: 'transparent',
              color: 'var(--text-secondary)',
              cursor: 'pointer',
            }}
          >
            <MaterialIcon name="arrow_back" size={18} />
          </button>
          {opened ? (
            <span style={{ display: 'inline-flex', flexShrink: 0, alignItems: 'center', lineHeight: 0 }} aria-hidden>
              <NodeIcon row={{ node: { ...levels[0], ancestorIds: [] } }} size={16} />
            </span>
          ) : null}
          <Text size="2" weight="bold" truncate data-testid="mention-breadcrumb" style={{ color: 'var(--text-primary)', minWidth: 0 }}>
            {heading}
          </Text>
        </Flex>
      ) : null}
      {pinnedNotice ? (
        <GroupNotice
          text={pinnedNotice.text}
          onRetry={pinnedNotice.onRetry}
          retrySize={retrySize}
          pinned
          retryId={pinnedNotice === retryNotice ? retryId : undefined}
          retryActive={pinnedNotice === retryNotice && onRetryStop}
        />
      ) : null}
      <Box
        ref={listRef}
        id={listId}
        role="listbox"
        aria-label={listLabel ?? t('chat.atMenu.label', { defaultValue: 'Mention suggestions' })}
        className="no-scrollbar"
        onScroll={measureEnd}
        style={{
          flex: 1,
          minHeight: 0,
          overflowY: 'auto',
          display: 'flex',
          flexDirection: 'column',
          gap: 2,
          maskImage: atEnd ? undefined : 'linear-gradient(to bottom, #000 calc(100% - 48px), transparent)',
          WebkitMaskImage: atEnd ? undefined : 'linear-gradient(to bottom, #000 calc(100% - 48px), transparent)',
        }}
      >
        {showShortHint ? (
          <Note>{t('chat.nodeSearchTooShort', { defaultValue: 'Type at least 2 characters' })}</Note>
        ) : nothingShown ? (
          <Note>{empty}</Note>
        ) : (
          sections.map((section, sectionIndex) => {
            const { group } = section;
            const labelId = `${listId}-g-${group.key}`;
            const label = drilled ? undefined : group.label;
            return (
              <div
                key={group.key}
                role="group"
                aria-labelledby={label ? labelId : undefined}
                aria-label={label ? undefined : (heading ?? group.label)}
                style={{ display: 'flex', flexDirection: 'column', gap: 2 }}
              >
                {label ? (
                  <SectionLabel id={labelId} hint={group.hint}>
                    {label}
                  </SectionLabel>
                ) : null}
                {/* Under the label, so they show without scrolling: below "N more" they sat past the menu's fold. */}
                {group.notice && sectionIndex === 0 ? (
                  <GroupNotice
                    text={group.notice.text}
                    onRetry={group.notice.onRetry}
                    retrySize={retrySize}
                    retryId={group.notice === retryNotice ? retryId : undefined}
                    retryActive={group.notice === retryNotice && onRetryStop}
                  />
                ) : null}
                {group.note ? <GroupNote>{group.note}</GroupNote> : null}
                {section.rows.length === 0 && group.status === 'loading' ? (
                  <Box style={{ padding: '4px 10px' }} data-testid={`mention-group-loading-${group.key}`}>
                    <TreeLoadShimmer />
                  </Box>
                ) : section.rows.length === 0 && group.status === 'error' ? (
                  <Note tone="error" action={group.onRetry ? <RetryButton onClick={group.onRetry} /> : null}>
                    {searching ? t('chat.treeSearchFailed') : t('chat.treeLoadFailed')}
                  </Note>
                ) : section.rows.length === 0 && (group.notice ? searching : drilled || Boolean(group.note)) ? (
                  <Note>{empty}</Note>
                ) : (
                  section.rows.map((row) => {
                    const index = rowIndex++;
                    const id = `${listId}-${index}`;
                    const active = index === clampedIndex && !idle && !onRetryStop;
                    const hover = () => {
                      if (active) return;
                      fromPointer();
                      setIdle(false);
                      setRetryActive(false);
                      setActiveIndex(index);
                    };
                    if (row.type === 'more') {
                      const moreLabel = row.browse
                        ? row.browse.label
                        : row.count === null
                          ? t('chat.atMenu.showMore', { defaultValue: 'Show more' })
                          : t('chat.atMenu.nMore', { count: row.count, defaultValue: '{{count}} more' });
                      return (
                        <MoreRow
                          key={`more:${group.key}`}
                          id={id}
                          label={moreLabel}
                          active={active}
                          height={rowHeight}
                          onHover={hover}
                          onPick={() => activate(row)}
                        />
                      );
                    }
                    const source = rowOfItem(row.item);
                    return (
                      <ItemRow
                        key={row.item.key}
                        id={id}
                        item={row.item}
                        active={active}
                        height={rowHeight}
                        onHover={hover}
                        onPick={() => pickItem(row.item)}
                        onOpen={() => (source ? open(source) : undefined)}
                        checkbox={
                          source && selection && onSelectionChange ? (
                            <RowCheckbox
                              node={source.node}
                              filters={selection}
                              onSelectionChange={browsing ? browseChange : onSelectionChange}
                              tickKey={active ? tickKey : undefined}
                            />
                          ) : undefined
                        }
                        checked={source && selection && onSelectionChange ? ariaCheckedOf(selection, source.node, metaCache) : undefined}
                      />
                    );
                  })
                )}
              </div>
            );
          })
        )}
        {(searching ? search.loadingMore : roots.loadingMore || children.loadingMore) ? (
          <Box style={{ padding: '0 10px' }}>
            <TreeLoadShimmer />
          </Box>
        ) : null}
      </Box>
      {footerNode ? (
        <Text
          as="div"
          size="1"
          role="note"
          data-testid="mention-footer"
          style={{ color: 'var(--text-secondary)', padding: '6px 8px 2px', borderTop: '1px solid var(--border-subtle)', marginTop: 4, flexShrink: 0 }}
        >
          {footerNode}
        </Text>
      ) : null}
    </Flex>
  );
});
