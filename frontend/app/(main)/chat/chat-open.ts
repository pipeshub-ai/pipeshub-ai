'use client';

import { useEffect, useLayoutEffect, useSyncExternalStore } from 'react';
import { usePathname, useSearchParams } from 'next/navigation';
import { onSessionEnd } from '@/lib/api/session-cache';

/**
 * One open: what the address names, from a navigation to it until the next one. A project's view may show only what
 * this open was told (see `useOpenProjectDetail` and `confirmedChatProject`): every answer about a project, and where
 * a chat is, counts only in the open it was asked in.
 */
export interface ChatOpen {
  /** Opens are numbered in order; a number is never used twice. */
  seq: number;
  /** `chat:<id>`, `home:<projectId>`, `agent:<id>`, `new` (the new-chat view), or `route:<path>` (another page). */
  target: string;
  /** The open that was current when this one began: a click in that open's view led here, if any did. */
  from: number;
}

interface OpenState extends ChatOpen {
  /** The address as it names things: its path and the params that say what is open. */
  address: string | null;
  /**
   * Rewrites this open has asked for and not yet seen committed (a project added, corrected or dropped), oldest first:
   * the same open. One is dropped when it, or a later one, commits, so a later visit to an address it once rewrote to
   * (a link, the main list, Back) is a new open that asks again. All are dropped when another navigation is drawn
   * first, even one to the address already drawn (see `onHistoryWrite`): a rewrite goes on with the open only for the
   * one navigation that draws it.
   */
  writes: string[];
}

/** The params that name what is open; every other one (`orgId`, a panel's) leaves the open as it is. */
const NAMING_PARAMS = ['agentId', 'projectId', 'conversationId', 'messageId'] as const;

let opens = 0;
let current: OpenState = { seq: 0, target: 'none', from: 0, address: null, writes: [] };
/** The open the chat page showed when it left (unmounted): the next one is a new open, even of the same address. */
let leftAt: number | null = null;
/** The person opened the address already open again (a notice for the chat on screen): a new open. */
let openAgain = false;
/** Chats started on a project's home during an open, and the address the page gives each: there, that open goes on. */
const startedOnHome = new Map<string, { seq: number; address: string }>();
const listeners = new Set<() => void>();
/** Changes whenever readers must render again to see the open: one started, or one must start. */
let version = 0;
/** Counts the rewrites dropped before they were drawn, so the page can make one again (`useRewritesDropped`). */
let rewritesDropped = 0;

function notify(): void {
  version += 1;
  listeners.forEach((listener) => listener());
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

if (typeof window !== 'undefined') {
  // Back and Forward are navigations even to an entry with the same address (a link opened twice), which Next does
  // not draw again: that address is opened again. An entry with another address starts its own open when Next draws
  // it (the location already names it here, before Next's update), and never goes on with this one: a rewrite this
  // open asked for is abandoned, and an entry it once wrote is not that rewrite.
  window.addEventListener('popstate', () => {
    const { address } = addressOf(window.location.pathname, new URLSearchParams(window.location.search));
    if (address !== current.address) {
      current.writes = [];
      startedOnHome.clear();
      return;
    }
    openAgain = true;
    notify();
  });
}

/**
 * A history write (`kind`, to `url`), seen as it is made: the page's own rewrite (registered first, `expectAddress`),
 * Next writing the address it draws (from an insertion effect, so nothing is scheduled here), or anything else. The
 * rewrites still out are dropped when the write is:
 * - a push: always a navigation the person made (the page rewrites with `replaceState`), even to an address a rewrite
 *   goes to;
 * - a replace to the address already drawn that is not a rewrite still out: Next drawing a navigation to the address on
 *   screen (a second click on the chat's own row, which reaches Next as a push of the address it shows) overtook them,
 *   and Next never draws them.
 * Otherwise a rewrite kept here would let a later navigation to its address (a link naming the project) go on with
 * this open, which may have been told yes before the person was removed. A replace to another address leaves them:
 * Next drawing it starts a new open anyway, and a rewrite's own draw is a replace to its address. Dropping one costs
 * at most a new open that asks again; the page then makes the rewrite again (`useRewritesDropped`).
 */
function onHistoryWrite(kind: 'push' | 'replace', url: string | URL | null | undefined): void {
  // A chat started on the home goes on with the home's open only through the page's own write of its address.
  if (kind === 'push') startedOnHome.clear();
  if (!current.writes.length) return;
  const address = addressOfHref(url == null ? window.location.href : String(url));
  if (kind === 'replace' && (address !== current.address || current.writes.includes(address))) return;
  current.writes = [];
  rewritesDropped += 1;
  // After this write's commit, never inside it: readers render again and the page makes its rewrite again.
  queueMicrotask(notify);
}

interface HistoryWatch {
  handler: typeof onHistoryWrite;
}

/**
 * Wraps `history.pushState` and `history.replaceState` once per window (Next wraps them too, inside or outside this,
 * and every write passes through both); a module reloaded in development only swaps the handler.
 */
function watchHistory(): void {
  const slot = window as unknown as { __chatOpenHistoryWatch?: HistoryWatch };
  if (slot.__chatOpenHistoryWatch) {
    slot.__chatOpenHistoryWatch.handler = onHistoryWrite;
    return;
  }
  const watch: HistoryWatch = { handler: onHistoryWrite };
  slot.__chatOpenHistoryWatch = watch;
  const { history } = window;
  const push = history.pushState;
  const replace = history.replaceState;
  const seen = (kind: 'push' | 'replace', url: string | URL | null | undefined) => {
    try {
      watch.handler(kind, url);
    } catch {
      // Never break a history write; an unreadable address keeps the rewrites, as before this watch.
    }
  };
  history.pushState = function pushState(this: History, data: unknown, unused: string, url?: string | URL | null) {
    const result = push.call(this, data, unused, url);
    seen('push', url);
    return result;
  };
  history.replaceState = function replaceState(this: History, data: unknown, unused: string, url?: string | URL | null) {
    const result = replace.call(this, data, unused, url);
    seen('replace', url);
    return result;
  };
}

if (typeof window !== 'undefined') watchHistory();

onSessionEnd(() => {
  // Someone else's session, or another org: nothing the last one was told holds.
  openAgain = true;
  startedOnHome.clear();
  notify();
});

/** What `pathname` and `params` name: the address that keys an open, and its target. */
export function addressOf(pathname: string, params: Pick<URLSearchParams, 'get'>): { address: string; target: string } {
  const path = pathname.replace(/\/+$/, '') || '/';
  if (path !== '/chat') return { address: path, target: `route:${path}` };
  const named = NAMING_PARAMS.map((key) => `${key}=${params.get(key)?.trim() ?? ''}`).join('&');
  const conversationId = params.get('conversationId')?.trim();
  const agentId = params.get('agentId')?.trim();
  const projectId = params.get('projectId')?.trim();
  const target = conversationId
    ? `chat:${conversationId}`
    : agentId
      ? `agent:${agentId}`
      : projectId
        ? `home:${projectId}`
        : 'new';
  return { address: `${path}?${named}`, target };
}

function addressOfHref(href: string): string {
  const url = new URL(href, typeof window === 'undefined' ? 'http://app.invalid' : window.location.href);
  return addressOf(url.pathname, url.searchParams).address;
}

/** A rewrite this open made itself, or the id of a chat started on its project's home: the same open goes on. */
function goesOn(address: string, target: string): boolean {
  if (current.address === null) return false;
  if (target === current.target && current.writes.includes(address)) return true;
  const started = target.startsWith('chat:') ? startedOnHome.get(target.slice('chat:'.length)) : undefined;
  return started !== undefined && started.seq === current.seq && started.address === address;
}

interface Seen {
  open: ChatOpen;
  /** The open this render saw ended (the page left, or the address opened again): its commit starts the next one. */
  renews: number | null;
}

/**
 * The open of the address a render sees, without changing anything: rendering may be thrown away, or run for an
 * address that is never committed (Next renders the next page while the last one stays on screen), so only a commit
 * starts an open (`commitOpen`). A new open is numbered as it will be when committed; nothing has been asked in it,
 * so nothing of a project shows for it.
 */
function see(address: string, target: string): Seen {
  const left = leftAt !== null && leftAt === current.seq;
  if (left || openAgain) return { open: { seq: opens + 1, target, from: current.seq }, renews: current.seq };
  if (address === current.address) return { open: current, renews: null };
  if (goesOn(address, target)) return { open: { seq: current.seq, target, from: current.from }, renews: null };
  return { open: { seq: opens + 1, target, from: current.seq }, renews: null };
}

/**
 * A reader of the address committed: a navigation that changes what the address names (another chat, a project's
 * home, the new-chat view, an agent, another page, the same chat by a new link, Back or Forward) ends the current
 * open, and this address starts the next one. Only two changes go on with it:
 * - a rewrite this open made itself (`expectAddress`): the chat's project added, corrected or dropped;
 * - a chat started on a project's home getting its id (`continueOpenAsChat`): what the home was told still holds.
 * The first reader to commit an address starts its open; the others find it started.
 */
function commitOpen(address: string, target: string, renews: number | null): void {
  const renew = renews !== null && renews === current.seq;
  if (!renew) {
    if (address === current.address) return;
    if (goesOn(address, target)) {
      const committed = current.writes.indexOf(address);
      current = { ...current, target, address, writes: current.writes.slice(committed + 1) };
      notify();
      return;
    }
  }
  leftAt = null;
  openAgain = false;
  startedOnHome.clear();
  opens += 1;
  current = { seq: opens, target, from: current.seq, address, writes: [] };
  notify();
}

const useCommitEffect = typeof window === 'undefined' ? useEffect : useLayoutEffect;

/** The open the address names now (see `commitOpen`). */
export function useChatOpen(): ChatOpen {
  const pathname = usePathname() ?? '/chat';
  const params = useSearchParams();
  const { address, target } = addressOf(pathname, params ?? new URLSearchParams());
  useSyncExternalStore(subscribe, () => version, () => 0);
  // On the server nothing is open: nothing of a project is drawn before the browser asks.
  const seen = typeof window === 'undefined' ? null : see(address, target);
  const renews = seen?.renews ?? null;
  useCommitEffect(() => {
    if (typeof window !== 'undefined') commitOpen(address, target, renews);
  });
  return seen?.open ?? { seq: 0, target, from: 0 };
}

/** The current open's number, for what is asked or learnt outside rendering (a history load, a move, a check). */
export function currentOpenSeq(): number {
  return current.seq;
}

/** The current open (see `useChatOpen`). */
export function currentOpen(): ChatOpen {
  return current;
}

/**
 * Changes when a rewrite the page asked for was dropped before Next drew it (`onHistoryWrite`): the page makes it
 * again, so a member is not left in the plain view.
 */
export function useRewritesDropped(): number {
  return useSyncExternalStore(subscribe, () => rewritesDropped, () => 0);
}

/** Subscribes to opens starting or ending outside rendering (a session end, `openAgainIfShown`). */
export function subscribeChatOpen(listener: () => void): () => void {
  return subscribe(listener);
}

/** The chat page is about to rewrite the address itself (`href`): the same open goes on there. */
export function expectAddress(href: string): void {
  const address = addressOfHref(href);
  if (address === current.address) return;
  current.writes = [...current.writes.filter((write) => write !== address), address];
}

/**
 * A chat started on a project's home got its id: once the address names it, the home's open goes on with it, so what
 * the home was told still holds. Only for the home of the project it was started in, during this open.
 */
export function continueOpenAsChat(conversationId: string, projectId: string | null): void {
  if (!projectId || current.target !== `home:${projectId}`) return;
  const address = addressOfHref(`/chat/?projectId=${encodeURIComponent(projectId)}&conversationId=${encodeURIComponent(conversationId)}`);
  startedOnHome.set(conversationId, { seq: current.seq, address });
}

/**
 * A link to the address already open was followed (a notice for the chat on screen). The address does not change,
 * so this says it was opened again: a new open, which asks again. Any other link to the address on screen (the chat's
 * own row in a list) is not: Next draws nothing for it and only replaces the history entry.
 */
export function openAgainIfShown(href: string): void {
  if (current.address === null || addressOfHref(href) !== current.address) return;
  openAgain = true;
  notify();
}

/**
 * For the chat page: leaving it ends the open it showed, so coming back, even to the same address, is a new open
 * (the person may have been removed meanwhile, and nothing else may have seen the address change). A mount clears it
 * again, so React's StrictMode mounting twice keeps one open.
 */
export function useOpenEndsOnLeave(): void {
  useEffect(() => {
    if (leftAt === current.seq) leftAt = null;
    return () => {
      leftAt = current.seq;
    };
  }, []);
}
