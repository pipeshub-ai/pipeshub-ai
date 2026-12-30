/**
 * A chat that belongs to a project opens in that project's view, from any link, for anyone who can open the project,
 * and is never drawn under a project that isn't confirmed as its own.
 *
 * Renders the real chat page and the real chat sidebar root (its middle swaps on the address: main list, agent, or the
 * real project rail) under one emulated Next router: router.replace / push really change the address and every
 * useSearchParams reader draws again, as in the app. A MutationObserver records every DOM commit (the sidebar's mode,
 * the address, whether the project's name or its other chats show), so each case checks every frame, not only the end.
 */
import React from 'react';
import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import { render, cleanup, act, fireEvent, within } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';

import '@/lib/__tests__/test-i18n';
import type { ConversationMessage } from '../types';

// ── An emulated Next router: the address is real, readers re-render on change ──
const nav = vi.hoisted(() => {
  let params = new URLSearchParams();
  const subs = new Set<() => void>();
  const log: { kind: 'push' | 'replace'; href: string; t: number }[] = [];
  return {
    log,
    get params() {
      return params;
    },
    set(href: string) {
      params = new URL(href, 'http://app.invalid').searchParams;
      subs.forEach((f) => f());
    },
    subscribe(f: () => void) {
      subs.add(f);
      return () => {
        subs.delete(f);
      };
    },
    reset(search: string) {
      params = new URLSearchParams(search);
      log.length = 0;
    },
  };
});
/**
 * A rewrite Next has not drawn yet: while `on`, a `router.replace` changes the location only (as the page's own
 * `replaceState` before it does) and its draw waits in `pending`. `onHeld` runs once, in the same task as the write.
 */
const hold = vi.hoisted(() => ({ on: false, pending: [] as string[], onHeld: null as (() => void) | null, push: false }));
const router = vi.hoisted(() => ({
  push: (href: string) => {
    nav.log.push({ kind: 'push', href, t: performance.now() });
    window.history.pushState(null, '', href);
    // `hold.push`: Next is still fetching this navigation, and another one overtakes it (it is never drawn).
    if (hold.push) {
      hold.push = false;
      return;
    }
    nav.set(href);
  },
  replace: (href: string) => {
    nav.log.push({ kind: 'replace', href, t: performance.now() });
    window.history.replaceState(null, '', href);
    if (hold.on) {
      hold.pending.push(href);
      const then = hold.onHeld;
      hold.onHeld = null;
      then?.();
      return;
    }
    nav.set(href);
  },
  prefetch: () => {},
  back: () => {},
  forward: () => {},
  refresh: () => {},
}));
vi.mock('next/navigation', async () => {
  const { useSyncExternalStore } = await import('react');
  return {
    useSearchParams: () => useSyncExternalStore(nav.subscribe, () => nav.params),
    usePathname: () => '/chat/',
    useRouter: () => router,
  };
});

const append = vi.fn();
vi.mock('@assistant-ui/react', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@assistant-ui/react')>()),
  AssistantRuntimeProvider: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  useExternalStoreRuntime: () => ({}),
  useAui: () => ({ thread: () => ({ append }) }),
}));

vi.mock('../components', async () => {
  const { useChatStore } = await import('../store');
  const { forkMode } = await vi.importActual<typeof import('../components/continue-privately')>('../components/continue-privately');
  return {
    forkMode,
    MessageList: ({ composer }: { composer?: React.ReactNode }) => {
      const messages = useChatStore((s) => (s.activeSlotId ? s.slots[s.activeSlotId]?.messages : undefined));
      return (
        <>
          <ul aria-label="Messages">
            {(messages ?? []).map((m, i) => (
              <li key={i}>
                {(m.content as readonly { type: string; text?: string }[]).map((p) => p.text ?? '').join('')}
              </li>
            ))}
          </ul>
          {composer}
        </>
      );
    },
    ChatInputWrapper: () => <textarea aria-label="Message composer" />,
    SearchResultsView: () => <div>Search results</div>,
    ContinuePrivately: () => null,
    DemoSuggestions: () => null,
  };
});

vi.mock('@/app/(main)/workspace/connectors/demo-data/use-demo-data', () => ({
  useDemoDataActive: () => false,
  useDemoDataStatus: () => null,
}));
vi.mock('@/app/(main)/workspace/connectors/demo-data/components', () => ({ DemoDataRemovalNotice: () => null }));

vi.mock('@/config', async (importOriginal) => {
  const real = await importOriginal<typeof import('@/config')>();
  return {
    ...real,
    chatModelOptions: (await import('@/app/(main)/chat/utils/chat-model-options')).chatModelOptions,
    chatExtension: real.chatExtension,
    chatSlots: real.chatSlots,
    AgentChatHeader: ({ displayName }: { displayName: string | null }) => <header aria-label="Agent header">{displayName ?? 'Agent'}</header>,
    ConversationHeaderOverlay: (props: { shareGroup: React.ReactNode }) => <>{props.shareGroup}</>,
    ChatSidebarFooter: () => null,
  };
});

const net = vi.hoisted(() => ({ calls: [] as { api: string; arg: unknown; t: number; shared?: boolean }[] }));
const fetchConversations = vi.fn();
const fetchConversation = vi.fn();
const deleteConversation = vi.fn();
const archiveConversation = vi.fn();
vi.mock('@/chat/api', () => ({
  ChatApi: {
    fetchConversations: (...args: unknown[]) => {
      net.calls.push({ api: 'fetchConversations', arg: args[0], t: performance.now() });
      return fetchConversations(...args);
    },
    fetchConversation: (...args: unknown[]) => {
      net.calls.push({ api: 'fetchConversation', arg: args[0], t: performance.now() });
      return fetchConversation(...args);
    },
    deleteConversation: (...args: unknown[]) => {
      net.calls.push({ api: 'deleteConversation', arg: args[0], t: performance.now() });
      return deleteConversation(...args);
    },
    archiveConversation: (...args: unknown[]) => {
      net.calls.push({ api: 'archiveConversation', arg: args[0], t: performance.now() });
      return archiveConversation(...args);
    },
  },
}));

const getAgent = vi.fn();
const fetchAgentConversation = vi.fn();
vi.mock('@/app/(main)/agents/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/app/(main)/agents/api')>()),
  AgentsApi: {
    getAgent: (...args: unknown[]) => {
      net.calls.push({ api: 'getAgent', arg: args[0], t: performance.now() });
      return getAgent(...args);
    },
    fetchAgentConversation: (...args: unknown[]) => {
      net.calls.push({ api: 'fetchAgentConversation', arg: args[0], t: performance.now() });
      return fetchAgentConversation(...args);
    },
  },
}));
vi.mock('@/app/(main)/workspace/api-toolsets/api', () => ({ ApiToolsetsApi: { listInstances: vi.fn().mockResolvedValue([]) } }));
vi.mock('@/chat/utils/fetch-models-for-context', () => ({ fetchModelsForContext: vi.fn().mockResolvedValue(undefined) }));
vi.mock('@/app/components/file-preview', () => ({ FilePreviewInlinePanel: () => null, FilePreviewFullscreen: () => null }));
vi.mock('../share-adapter', () => ({
  createChatShareAdapter: () => ({ getSharedMembers: () => Promise.resolve([]) }),
  toChatSharedMembers: () => Promise.resolve([]),
}));
vi.mock('@/app/components/share', () => ({ ShareSidebar: () => null, ShareHeaderGroup: () => null }));
vi.mock('../components/search', () => ({ ChatSearch: () => null }));
vi.mock('@/app/components/ui/lottie-loader', () => ({ LottieLoader: () => null }));
vi.mock('@/app/components/workspace-menu/hooks/use-github-stars', () => ({ useGitHubStars: () => '1' }));
vi.mock('@/app/components/sidebar/sidebar-expand-button', () => ({ SidebarExpandButton: () => null }));
vi.mock('@/app/components/sidebar/use-nav-hidden', () => ({ useNavHidden: () => false }));
vi.mock('@/app/components/ui/service-gate', () => ({ ServiceGate: ({ children }: { children: React.ReactNode }) => <>{children}</> }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/components/ui/chat-star-icon', () => ({ ChatStarIcon: () => null }));
vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false, useIsBelowDesktop: () => false }));
vi.mock('@/app/(main)/workspace/users/api', () => ({ UsersApi: { getUsersByIds: vi.fn().mockResolvedValue([]) } }));

const getProject = vi.fn();
const listProjectConversations = vi.fn();
vi.mock('@/chat/project-api', async (importActual) => ({
  ...(await importActual<typeof import('@/chat/project-api')>()),
  ProjectApi: {
    get: (...args: unknown[]) => {
      // Read through the shared `useProjectDetail` (the page and its rail), or by another reader of the chat's project.
      const shared = /use-project-detail\.ts/.test(new Error().stack ?? '');
      net.calls.push({ api: 'project.get', arg: args[0], t: performance.now(), shared });
      return getProject(...args);
    },
    listConversations: (...args: unknown[]) => {
      net.calls.push({ api: 'project.listConversations', arg: args[0], t: performance.now() });
      return listProjectConversations(...args);
    },
  },
}));
// The projects the composer's sources were scoped to, in order.
const hydrated = vi.hoisted(() => [] as (string | null)[]);
vi.mock('@/chat/hooks/use-project-scope-hydration', () => ({
  useProjectScopeHydration: (project: { _id: string } | null) => {
    const id = project?._id ?? null;
    if (hydrated.at(-1) !== id) hydrated.push(id);
  },
}));
vi.mock('@/chat/hooks/use-hydrate-unread-conversations', () => ({ useHydrateUnreadConversations: () => {} }));

const toasts = vi.hoisted(() => [] as { kind: string; args: unknown[] }[]);
vi.mock('@/lib/store/toast-store', () => {
  const rec = (kind: string) => (...args: unknown[]) => {
    toasts.push({ kind, args });
  };
  return {
    toast: { error: rec('error'), info: rec('info'), success: rec('success'), loading: rec('loading'), warning: rec('warning') },
    useToastStore: { getState: () => ({ toasts: [] }) },
  };
});

// ── The sidebar root, real; only its heavy neighbours are stubs ──
vi.mock('@/app/components/sidebar', async (importActual) => ({
  ...(await importActual<typeof import('@/app/components/sidebar')>()),
  SidebarBase: ({
    children,
    header,
    contentKey,
    secondaryPanel,
  }: {
    children: React.ReactNode;
    header?: React.ReactNode;
    contentKey?: string;
    secondaryPanel?: React.ReactNode;
  }) => (
    <nav data-testid="sidebar" data-key={contentKey ?? ''}>
      {header}
      {children}
      {/* Beside the rail's list, as the real one draws it: a click there does not pass through the list. */}
      {secondaryPanel ? <div data-testid="more-panel">{secondaryPanel}</div> : null}
    </nav>
  ),
}));
vi.mock('@/app/(main)/chat/sidebar/header', () => ({ ChatSidebarHeader: () => null }));
vi.mock('@/app/(main)/chat/sidebar/static-nav-section', () => ({ StaticNavSection: () => null }));
// The main lists, a stand-in; the rail's own pieces (a project's More mark) stay real.
vi.mock('@/app/(main)/chat/sidebar/chat-sections', async (importActual) => ({
  ...(await importActual<typeof import('@/app/(main)/chat/sidebar/chat-sections')>()),
  ChatSections: () => <div data-testid="main-list">Your chats</div>,
}));
// The More chats panel: nothing, or (`panel.real`) the real one, beside the rail.
const panel = vi.hoisted(() => ({ real: false }));
vi.mock('@/app/(main)/chat/sidebar/more-chats-sidebar', async (importActual) => {
  const real = await importActual<typeof import('@/app/(main)/chat/sidebar/more-chats-sidebar')>();
  return {
    MoreChatsSidebar: (props: React.ComponentProps<typeof real.MoreChatsSidebar>) =>
      panel.real ? <real.MoreChatsSidebar {...props} /> : null,
  };
});
vi.mock('@/app/(main)/chat/sidebar/agent-scoped-chat-sidebar', () => ({ AgentScopedChatSidebar: () => <div data-testid="agent-list" /> }));
vi.mock('@/app/(main)/chat/sidebar/agent-more-chats-sidebar', () => ({ AgentMoreChatsSidebar: () => null }));
// Whether the sidebar root asks for the main lists, per render (the lists' own reads are not part of this test).
const mainLists = vi.hoisted(() => ({ wanted: [] as { enabled: boolean; search: string }[] }));
vi.mock('@/app/(main)/chat/sidebar/use-sidebar-conversations', () => ({
  useSidebarConversations: (enabled = true) => {
    mainLists.wanted.push({ enabled, search: window.location.search });
  },
}));
// Each case is another person: the project rail's row cache is per person (a different user never reads it).
const who = vi.hoisted(() => ({ id: 'user-0', n: 0 }));
vi.mock('@/chat/utils/current-user-id', () => ({ getCurrentUserId: () => who.id }));
vi.mock('@/lib/harness-jobs/use-seen-marks', () => ({ useOpenChatSeenMark: () => {} }));
vi.mock('@/lib/store/mobile-sidebar-store', () => ({
  useMobileSidebarStore: (selector: (s: { close: () => void; isOpen: boolean }) => unknown) => selector({ close: () => {}, isOpen: false }),
}));
// A rail row: a bare stand-in, or (`rows.real`) the real row, whose click is what the person's click does.
const rows = vi.hoisted(() => ({ real: false }));
vi.mock('@/app/(main)/chat/sidebar/chat-section-element', async (importActual) => {
  const real = await importActual<typeof import('@/app/(main)/chat/sidebar/chat-section-element')>();
  return {
    ChatSectionElement: (props: React.ComponentProps<typeof real.ChatSectionElement>) =>
      rows.real ? (
        <real.ChatSectionElement {...props} />
      ) : (
        <a href="#" aria-current={props.isActive ? 'page' : undefined}>
          {props.conversation.title}
        </a>
      ),
    ChatItemSkeleton: () => <span data-testid="skeleton" />,
    GeneratingTitleItem: () => null,
  };
});
// Next's Link: the element's own click handler, then a push of its href (here only while the real rows are on).
vi.mock('@/lib/navigation', async (importActual) => {
  const real = await importActual<typeof import('@/lib/navigation')>();
  const Link = React.forwardRef<HTMLAnchorElement, React.AnchorHTMLAttributes<HTMLAnchorElement> & { href: string; prefetch?: unknown; scroll?: unknown; replace?: unknown }>(
    function Link({ href, onClick, prefetch: _p, scroll: _s, replace: _r, children, ...rest }, ref) {
      return (
        <a
          ref={ref}
          href={href}
          {...rest}
          onClick={(e) => {
            onClick?.(e);
            if (e.defaultPrevented) return;
            e.preventDefault();
            router.push(href);
          }}
        >
          {children}
        </a>
      );
    },
  );
  return { ...real, Link };
});

import ChatPage from '../page';
import ChatSidebar from '../sidebar/index';
import { useChatStore } from '../store';
import { useUserStore } from '@/lib/store/user-store';
import { usePendingChatStore } from '@/lib/store/pending-chat-store';
import { useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import { useServicesHealthStore } from '@/lib/store/services-health-store';
import { clearSessionCache } from '@/lib/api/session-cache';
import { refreshSwrKey, writeSwrKey } from '@/lib/api/swr-cache';
import { PROJECT_VIEW_WAIT_MS } from '../hooks/use-open-in-project';
import { useProjectDetail } from '@/chat/hooks/use-project-detail';
import { openAgainIfShown } from '@/chat/chat-open';
import { projectDetailKey } from '@/chat/project-api';
import { AxiosError, AxiosHeaders } from 'axios';
import { processError } from '@/lib/api/api-error';

// ── Fixtures ──
const P = 'p-1';
const NAME = 'Launch plan';
const PROJECT = { _id: P, id: P, name: NAME, color: '#f00', isArchived: false };
const PAGINATION = { page: 1, limit: 20, totalCount: 2, totalPages: 1, hasNextPage: false, hasPrevPage: false };

function apiMessage(o: Partial<ConversationMessage>): ConversationMessage {
  return {
    _id: 'm', messageType: 'user_query', content: '', contentFormat: 'MARKDOWN', citations: [], followUpQuestions: [],
    referenceData: [], modelInfo: { modelKey: 'k', modelName: 'gpt-x', modelProvider: 'openai', chatMode: 'standard' },
    createdAt: '2026-09-01T10:00:00.000Z', updatedAt: '2026-09-01T10:00:00.000Z', feedback: [], ...o,
  } as ConversationMessage;
}
function detail(projectId: string | null, extra: Record<string, unknown> = {}) {
  const msgs = [
    apiMessage({ _id: 'u1', messageType: 'user_query', content: 'How many vacation days do I get?' }),
    apiMessage({ _id: 'b1', messageType: 'bot_response', content: 'You get 25 days a year.' }),
  ];
  return {
    conversation: {
      id: 'conv-1', title: 'Vacation', initiator: 'u', messages: msgs, status: 'complete', isShared: true, sharedWith: [],
      access: { isOwner: false, accessLevel: 'read' }, ...(projectId ? { projectId } : {}), ...extra,
    },
    messages: msgs,
    pagination: PAGINATION,
  };
}
function httpFailure(status: number) {
  const f = new AxiosError(`Request failed with status code ${status}`);
  f.response = { status, statusText: '', data: {}, headers: new AxiosHeaders(), config: { headers: new AxiosHeaders() } } as never;
  return processError(f as AxiosError<never>);
}
const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));
const later = <T,>(ms: number, v: () => T) => sleep(ms).then(v);
/** How long each act of `settle` lasts. */
const SLICE_MS = 15;
/**
 * Waits `ms` in short acts, as a browser draws: a state set by a timer or an answer draws as a frame of its own, where
 * one long act would hold it until its end. Each slice's frame is recorded (`frames`).
 */
async function settle(ms: number) {
  const end = performance.now() + ms;
  do {
    await act(async () => {
      await sleep(Math.max(0, Math.min(SLICE_MS, end - performance.now())));
    });
    frames.push(snapshot());
  } while (performance.now() < end);
}

type ProjectAnswer = 'ok' | 'archived' | 403 | 404 | 500;
function answerProject(a: ProjectAnswer, ms: number) {
  getProject.mockImplementation((id: string) =>
    later(ms, () => {
      if (id === 'p-9') return { ...PROJECT, _id: id, id, name: 'Old home', isArchived: false };
      if (typeof a === 'number') throw httpFailure(a);
      return { ...PROJECT, _id: id, id, isArchived: a === 'archived' };
    }),
  );
  listProjectConversations.mockImplementation((id: string, params?: { section?: string }) =>
    later(ms, () => {
      // With the rail in sections: both rows are someone else's chats shared here; "own" is empty.
      if (id === 'p-9' || params?.section === 'own') return { conversations: [], pagination: { ...PAGINATION, totalCount: 0 } };
      if (a === 403 || a === 404) throw httpFailure(a);
      if (a === 500) throw httpFailure(500);
      return { conversations: [{ _id: 'conv-1', title: 'Vacation', sessionType: 'chat', userId: 'u', initiator: 'u', isShared: true, isArchived: false, status: 'complete', lastActivityAt: Date.now(), createdAt: 'x', updatedAt: 'x' }, { _id: 'conv-secret', title: 'Secret plan chat', sessionType: 'chat', userId: 'u', initiator: 'u', isShared: false, isArchived: false, status: 'complete', lastActivityAt: Date.now(), createdAt: 'x', updatedAt: 'x' }], pagination: PAGINATION };
    }),
  );
}

// ── The DOM watch ──
interface Frame { t: number; mode: string; search: string; name: boolean; id: boolean; secretChat: boolean; messages: boolean; rail: boolean; held: boolean; focus: string }
/** Where keyboard focus is: `body` (lost), `row:<chat>` (a rail row's link), `rail` (elsewhere in the rail), or `page`. */
function focusOf(): string {
  const a = document.activeElement;
  if (!a || a === document.body) return 'body';
  const side = document.querySelector('[data-testid="sidebar"]');
  if (!side?.contains(a)) return 'page';
  const href = a.getAttribute('href') ?? '';
  const conv = href.includes('?') ? new URLSearchParams(href.slice(href.indexOf('?') + 1)).get('conversationId') : null;
  return conv ? `row:${conv}` : 'rail';
}
let frames: Frame[] = [];
let observer: MutationObserver | null = null;
let t0 = 0;
function snapshot(): Frame {
  const html = document.body.innerHTML + ' ' + document.title;
  const side = document.querySelector('[data-testid="sidebar"]');
  return {
    t: performance.now() - t0,
    mode: side?.getAttribute('data-key') ?? '(none)',
    search: window.location.search,
    name: html.includes(NAME),
    id: html.includes(P) && !!document.querySelector(`[href*="${P}"]`),
    secretChat: html.includes('Secret plan chat'),
    messages: html.includes('You get 25 days a year.'),
    rail: (side?.getAttribute('data-key') ?? '').startsWith('project:'),
    // The rail on screen kept through a click on one of its rows while that open waits (`chat/sidebar/index.tsx`).
    held: document.querySelector('[data-rail-held]') !== null,
    focus: focusOf(),
  };
}
function watch() {
  frames = [];
  t0 = performance.now();
  observer = new MutationObserver(() => frames.push(snapshot()));
  observer.observe(document.body, { subtree: true, childList: true, characterData: true, attributes: true });
}

/** Another screen that keeps reading one project while the chat page changes (as a header labelling the chat can). */
const otherReader = { projectId: null as string | null };
function OtherProjectReader({ projectId }: { projectId: string }) {
  useProjectDetail(projectId);
  return null;
}
/** The layout's rail mounts before the page's content, which waits for its own gates (as in the browser). */
const layout = { pageHidden: false };
function App() {
  return (
    <Theme>
      <ChatSidebar />
      {layout.pageHidden ? null : <ChatPage />}
      {otherReader.projectId ? <OtherProjectReader projectId={otherReader.projectId} /> : null}
    </Theme>
  );
}

async function open(search: string, settleMs: number) {
  window.history.replaceState(null, '', `/chat/?${search}`);
  nav.reset(search);
  const histBefore = window.history.length;
  const pushSpy = vi.spyOn(window.history, 'pushState');
  watch();
  const view = render(<App />);
  frames.push(snapshot());
  await settle(settleMs);
  frames.push(snapshot());
  const pushes = pushSpy.mock.calls.length;
  pushSpy.mockRestore();
  return { view, histDelta: window.history.length - histBefore, pushes };
}

/**
 * Frames that draw a project's view the open chat is not confirmed in: the rail of any project but `home` (the chat's
 * own, when this person can open it), or `home`'s rail before the chat's history said it is there.
 */
function unconfirmed(home: string | null): string[] {
  return frames
    .filter((f) => f.rail && (home === null || f.mode !== `project:${home}` || !f.messages))
    .map((f) => `${Math.round(f.t)}ms ${f.mode} ${f.search} messages=${f.messages}`);
}
/** Frames that show the project's name or its other chats outside its own confirmed view. */
function nameOutsideView(): string[] {
  return frames
    .filter((f) => (f.name || f.secretChat) && !(f.rail && f.mode === `project:${P}`))
    .map((f) => `${Math.round(f.t)}ms ${f.mode} ${f.search}`);
}

/**
 * Frames from `from` that, by `before`, draw more than a rail click's hold may: anything but P's rail kept as it was
 * (held), with none of the chat's messages, once the address names `conv`.
 */
function beyondHold(from: number, before: number, conv: string): string[] {
  return frames
    .slice(from)
    .filter((f) => f.t < before && f.search.includes(`conversationId=${conv}`))
    .filter((f) => f.mode !== `project:${P}` || !f.held || f.messages)
    .map((f) => `${Math.round(f.t)}ms ${f.mode} held=${f.held} messages=${f.messages}`);
}
/** The rail's own element: the same one before and after a hold means it was kept, not drawn again. */
const railElement = () => document.querySelector('[data-chat-rail-list] > *');

afterEach(() => {
  observer?.disconnect();
  cleanup();
});
beforeEach(() => {
  vi.clearAllMocks();
  clearSessionCache();
  useChatStore.getState().reset();
  hold.on = false;
  hold.pending.length = 0;
  hold.onHeld = null;
  hold.push = false;
  useUserStore.setState({ profile: null });
  usePendingChatStore.setState({ pending: null });
  useFeatureFlagsStore.setState({ flags: { ENABLE_PROJECTS: true }, continuePrivately: false } as Partial<ReturnType<typeof useFeatureFlagsStore.getState>>);
  useServicesHealthStore.setState({ apiServerReachable: true });
  net.calls.length = 0;
  toasts.length = 0;
  hydrated.length = 0;
  mainLists.wanted.length = 0;
  otherReader.projectId = null;
  layout.pageHidden = false;
  rows.real = false;
  panel.real = false;
  world.lists = {};
  who.n += 1;
  who.id = `user-${who.n}`;
  // The rail sections rows by the viewer, so it waits for the profile.
  useUserStore.setState({ profile: { userId: who.id } } as never);
  fetchConversations.mockResolvedValue({ conversations: [], pagination: PAGINATION });
  getAgent.mockResolvedValue({ agent: { _key: 'agent-a', name: 'Agent A', toolsets: [] }, toolFullNames: [] });
});

const projectCalls = () => net.calls.filter((c) => c.api.startsWith('project.'));
const toastText = () => JSON.stringify(toasts);
const calls = (api: string) => net.calls.filter((c) => c.api === api);
/**
 * The project reads the page and its rail make (the shared `useProjectDetail`). Another screen that labels a chat
 * with its own project (a header) reads it through its own hook, and is not counted here.
 */
const sharedProjectReads = () => calls('project.get').filter((c) => c.shared);

// ── 1. Entry points × callers ──
// Link shapes, as each entry point builds them.
type Caller = 'member' | 'nonMember' | 'archived' | 'deleted' | 'movedOut' | 'agent' | 'noProject';
const ENTRY: Record<string, (p: string | null) => string> = {
  // `sharedChatLink`: projectId before conversationId, orgId last. The Inbox row opens the same string.
  shareToast: (p) => `${p ? `projectId=${p}&` : ''}conversationId=conv-1&orgId=o-1`,
  // A notice link that puts conversationId first, then the project, the message and the org.
  mentionNotice: (p) => `conversationId=conv-1${p ? `&projectId=${p}` : ''}&messageId=m-7&orgId=o-1`,
  // Search, a pasted link, a Slack hand-off, a run-end notice: no project (a run has none).
  bareLink: () => 'conversationId=conv-1',
  // Links built before they named the project.
  oldShareNotice: () => 'conversationId=conv-1&orgId=o-1',
  oldMentionNotice: () => 'conversationId=conv-1&messageId=m-7&orgId=o-1',
  // A stale link naming another project the viewer can open.
  staleWrongProject: () => 'projectId=p-9&conversationId=conv-1',
  // A fork's origin line, from a project's view or from the plain view.
  forkOriginFromProjectView: (p) => `${p ? `projectId=${p}&` : ''}conversationId=conv-1&messageId=m-7`,
  forkOriginFromPlainView: () => 'conversationId=conv-1&messageId=m-7',
};
const AGENT_ENTRY: Record<string, string> = {
  // An agent's chat: its links carry the agent.
  shareToast: 'agentId=agent-a&conversationId=conv-1&orgId=o-1',
  mentionNotice: 'conversationId=conv-1&agentId=agent-a&messageId=m-7&orgId=o-1',
  bareLink: 'conversationId=conv-1',
  oldShareNotice: 'agentId=agent-a&conversationId=conv-1&orgId=o-1',
  oldMentionNotice: 'conversationId=conv-1&agentId=agent-a&messageId=m-7&orgId=o-1',
  staleWrongProject: 'projectId=p-9&conversationId=conv-1',
  forkOriginFromProjectView: 'agentId=agent-a&conversationId=conv-1&messageId=m-7',
  forkOriginFromPlainView: 'agentId=agent-a&conversationId=conv-1&messageId=m-7',
};

function setupCaller(c: Caller) {
  const inP = c === 'member' || c === 'nonMember' || c === 'archived' || c === 'deleted';
  if (c === 'agent') {
    const d = detail(null, { sessionType: 'agent', agentKey: 'agent-a' });
    fetchConversation.mockImplementation(() => later(30, () => d));
    fetchAgentConversation.mockImplementation(() => later(30, () => d));
  } else {
    fetchConversation.mockImplementation(() => later(30, () => detail(inP ? P : null)));
  }
  answerProject(c === 'nonMember' ? 403 : c === 'deleted' ? 404 : c === 'archived' ? 'archived' : 'ok', 20);
}

describe('a project chat opens in its project, from any link, for anyone who can open the project', () => {
  const callers: Caller[] = ['member', 'nonMember', 'archived', 'deleted', 'movedOut', 'agent', 'noProject'];
  const cases = Object.keys(ENTRY).flatMap((e) => callers.map((c) => [e, c] as const));
  it.each(cases)('%s × %s', { timeout: 15000 }, async (entry, caller) => {
    setupCaller(caller);
    const search = caller === 'agent' ? AGENT_ENTRY[entry] : ENTRY[entry](caller === 'noProject' ? null : P);
    const { histDelta, pushes } = await open(search, 400);
    const final = new URLSearchParams(window.location.search);
    const orig = new URLSearchParams(search);
    // Replaced, never pushed; the message, the org and the agent kept.
    expect(pushes).toBe(0);
    expect(histDelta).toBe(0);
    for (const k of ['messageId', 'orgId', 'agentId']) expect(final.get(k)).toBe(orig.get(k));
    expect(final.get('conversationId')).toBe('conv-1');
    // Its members (an archived project's too, as they open it from the Projects page): the project's view.
    const opens = caller === 'member' || caller === 'archived';
    // At every frame: no project's view the chat is not confirmed in, and nothing of the project outside it.
    expect(unconfirmed(opens ? P : null)).toEqual([]);
    expect(nameOutsideView()).toEqual([]);
    if (opens) {
      expect(final.get('projectId')).toBe(P);
      expect(frames.at(-1)!.rail).toBe(true);
      expect(frames.at(-1)!.name).toBe(true);
      // The rail marks the open chat.
      expect(document.querySelector('[aria-current="page"]')?.textContent).toBe('Vacation');
    } else {
      expect(final.get('projectId')).toBeNull();
      expect(frames.some((f) => f.rail && f.mode === `project:${P}`)).toBe(false);
      expect(frames.at(-1)!.rail).toBe(false);
      expect(toasts.filter((t) => t.kind === 'error')).toHaveLength(0);
    }
    // One read decides: the chat once, the project's detail at most once, and its chats only once it shows.
    expect(calls('fetchConversation').length + calls('fetchAgentConversation').length).toBe(1);
    expect(sharedProjectReads().filter((c) => c.arg === P).length).toBeLessThanOrEqual(1);
    if (!opens) expect(calls('project.listConversations').filter((c) => c.arg === P)).toHaveLength(0);
    if (caller === 'noProject' && !orig.get('projectId')) expect(projectCalls()).toHaveLength(0);
    if (caller === 'agent' && orig.get('agentId')) expect(projectCalls()).toHaveLength(0);
  });
});

// ── 1b. Opened before the feature flags load (a full page load from a notice) ──
describe('a link naming the project, opened before the feature flags have loaded', () => {
  type Flags = Partial<ReturnType<typeof useFeatureFlagsStore.getState>>;
  const flagsLater = (projects: boolean) => {
    useFeatureFlagsStore.setState({ flags: null } as Flags);
    setTimeout(() => useFeatureFlagsStore.setState({ flags: { ENABLE_PROJECTS: projects } } as Flags), 80);
  };
  it.each(['shareToast', 'mentionNotice'] as const)('%s: neutral until the project shows, never the main rail or the plain messages', { timeout: 15000 }, async (entry) => {
    setupCaller('member');
    flagsLater(true);
    await open(ENTRY[entry](P), 600);
    const at = frames.findIndex((f) => f.rail && f.mode === `project:${P}`);
    expect(at).toBeGreaterThan(0);
    const before = frames.slice(0, at);
    expect(before.filter((f) => f.mode === 'main').map((f) => `${Math.round(f.t)}ms main ${f.search}`)).toEqual([]);
    expect(before.filter((f) => f.messages).map((f) => `${Math.round(f.t)}ms messages ${f.search}`)).toEqual([]);
    expect(new URLSearchParams(window.location.search).get('projectId')).toBe(P);
  });
  it('Projects turned off: the plain view and the chat, with no project read or view', { timeout: 15000 }, async () => {
    setupCaller('member');
    flagsLater(false);
    await open(ENTRY.shareToast(P), 600);
    expect(frames.some((f) => f.rail)).toBe(false);
    expect(nameOutsideView()).toEqual([]);
    expect(frames.at(-1)!.mode).toBe('main');
    expect(frames.at(-1)!.messages).toBe(true);
  });
});

// ── 2. The chat's own project not confirmed yet ──
describe('a chat is never drawn under a project not confirmed as its own', () => {
  type Answer = 'hang' | 'ok' | 403;
  /** The chat is in P. P's detail never answers, answers after 2 s, or refuses after 2 s; Q (p-9) loads at once. */
  function slowP(answer: Answer) {
    fetchConversation.mockImplementation(() => later(0, () => detail(P)));
    getProject.mockImplementation((id: string) => {
      if (id === 'p-9') return later(0, () => ({ ...PROJECT, _id: id, id, name: 'Old home' }));
      if (answer === 'hang') return new Promise(() => {});
      return later(2000, () => {
        if (answer === 403) throw httpFailure(403);
        return PROJECT;
      });
    });
    listProjectConversations.mockImplementation((id: string, params?: { section?: string }) =>
      later(0, () => ({
        conversations: id === P && params?.section !== 'own'
          ? [{ _id: 'conv-1', title: 'Vacation', sessionType: 'chat', userId: 'u', initiator: 'u', isShared: true, isArchived: false, status: 'complete', lastActivityAt: Date.now(), createdAt: 'x', updatedAt: 'x' }]
          : [],
        pagination: PAGINATION,
      })),
    );
  }
  const shapes = [
    ['a link naming the chat’s project', `projectId=${P}&conversationId=conv-1&messageId=m-7`],
    ['a bare link', 'conversationId=conv-1&messageId=m-7'],
    ['a stale link naming another project', 'projectId=p-9&conversationId=conv-1&messageId=m-7'],
  ] as const;
  const answers: [Answer, number][] = [['hang', PROJECT_VIEW_WAIT_MS + 600], ['ok', 2600], [403, 2600]];
  const cases = shapes.flatMap(([label, search]) => answers.map(([answer, settle]) => [label, search, answer, settle] as const));

  it.each(cases)('%s, P’s detail %s', { timeout: 20000 }, async (_label, search, answer, settle) => {
    slowP(answer);
    await open(search, settle);
    const final = new URLSearchParams(window.location.search);
    // At every frame: never Q's view, never P's before both the chat and P's detail say so.
    expect(frames.some((f) => f.mode === 'project:p-9')).toBe(false);
    expect(unconfirmed(answer === 'ok' ? P : null)).toEqual([]);
    expect(nameOutsideView()).toEqual([]);
    // The composer is scoped to P only once P's view shows, never to Q.
    expect(hydrated.filter((id) => id !== null)).toEqual(answer === 'ok' ? [P] : []);
    // Q is gone from the address as soon as the chat's history says it is in P.
    const shownAt = frames.find((f) => f.messages);
    expect(shownAt).toBeTruthy();
    // A link naming P: no messages while P's answer is out, until the wait is over.
    if (answer === 'hang' && search.startsWith(`projectId=${P}`)) expect(shownAt!.t).toBeGreaterThanOrEqual(PROJECT_VIEW_WAIT_MS - 50);
    const withQ = frames.filter((f) => f.messages && f.search.includes('p-9'));
    for (const f of withQ) expect(f.rail).toBe(false);
    expect(final.get('messageId')).toBe('m-7');
    if (answer === 'ok') {
      expect(final.get('projectId')).toBe(P);
      expect(frames.at(-1)!.rail).toBe(true);
      // Not before P's detail answered.
      const firstRail = frames.find((f) => f.rail)!;
      expect(firstRail.t).toBeGreaterThanOrEqual(1900);
    } else if (answer === 403) {
      expect(final.get('projectId')).toBeNull();
      expect(frames.some((f) => f.rail)).toBe(false);
    } else {
      // Never answered: the plain view stays, and Q is not kept. A link naming P keeps it until P answers.
      expect(frames.some((f) => f.rail)).toBe(false);
      expect(final.get('projectId')).toBe(search.startsWith(`projectId=${P}`) ? P : null);
    }
    expect(toasts.filter((t) => t.kind === 'error')).toHaveLength(0);
  });
});

// ── 3. Refusals and failures: one read decides ──
describe('someone who cannot open the project', () => {
  it.each([
    ['refused (403)', 403, 0],
    ['refused (403) after 2 s', 403, 2000],
    ['gone (404)', 404, 0],
  ] as const)('a link naming it: the plain view at every frame, and one read of the project (%s)', { timeout: 20000 }, async (_l, answer, ms) => {
    fetchConversation.mockImplementation(() => later(0, () => detail(P)));
    answerProject(answer, ms);
    await open(`projectId=${P}&conversationId=conv-1&messageId=m-7&orgId=o-1`, ms + 600);
    // Not even the rail's empty shell.
    expect(frames.some((f) => f.rail)).toBe(false);
    expect(nameOutsideView()).toEqual([]);
    expect(window.location.search).toBe('?conversationId=conv-1&messageId=m-7&orgId=o-1');
    expect(sharedProjectReads()).toHaveLength(1);
    expect(calls('project.listConversations')).toHaveLength(0);
    expect(calls('fetchConversation')).toHaveLength(1);
    expect(toastText()).not.toContain(NAME);
    expect(toasts.filter((t) => t.kind === 'error')).toHaveLength(0);
  });

  it('a bare link asks for the project detail only, once', { timeout: 20000 }, async () => {
    fetchConversation.mockImplementation(() => later(0, () => detail(P)));
    answerProject(403, 0);
    await open('conversationId=conv-1', 600);
    expect(sharedProjectReads()).toHaveLength(1);
    expect(calls('project.listConversations')).toHaveLength(0);
    expect(frames.some((f) => f.rail)).toBe(false);
  });
});

describe('a failed read of the project (500) grants nothing and is not read as a refusal', () => {
  it('a link naming it: the address keeps the project, the plain view shows, one read, no loop', { timeout: 20000 }, async () => {
    fetchConversation.mockImplementation(() => later(0, () => detail(P)));
    answerProject(500, 0);
    await open(`projectId=${P}&conversationId=conv-1&messageId=m-7`, 2000);
    expect(window.location.search).toBe(`?projectId=${P}&conversationId=conv-1&messageId=m-7`);
    expect(frames.some((f) => f.rail)).toBe(false);
    expect(nameOutsideView()).toEqual([]);
    expect(nav.log).toHaveLength(0);
    expect(sharedProjectReads()).toHaveLength(1);
    expect(calls('project.listConversations')).toHaveLength(0);
    expect(toasts.filter((t) => t.kind === 'error').map((t) => String(t.args[0]))).toEqual(['Failed to load this project']);
    expect(frames.at(-1)!.messages).toBe(true);
  });

  it('a stale link naming another project, when the chat’s own already failed to load here: that project still goes', { timeout: 20000 }, async () => {
    fetchConversation.mockImplementation(() => later(0, () => detail(P)));
    answerProject(500, 0);
    await open('conversationId=conv-1', 300);
    expect(window.location.search).toBe('?conversationId=conv-1');
    // Now a link naming another project (Q) the person can open, while P's failure is what this tab holds.
    act(() => router.push('/chat/?projectId=p-9&conversationId=conv-1'));
    await settle(300);
    frames.push(snapshot());
    expect(window.location.search).toBe('?conversationId=conv-1');
    expect(frames.some((f) => f.mode === 'project:p-9')).toBe(false);
  });

  it('a bare link: the plain view, no toast, one read, nothing more over 5 s', { timeout: 20000 }, async () => {
    fetchConversation.mockImplementation(() => later(0, () => detail(P)));
    answerProject(500, 0);
    await open('conversationId=conv-1', 5000);
    expect(sharedProjectReads()).toHaveLength(1);
    expect(nav.log).toHaveLength(0);
    expect(frames.some((f) => f.rail)).toBe(false);
    expect(toasts.filter((t) => t.kind === 'error')).toHaveLength(0);
  });
});

// ── 4. Inside the app: a project's own list, a new chat, a move ──
describe('opening a chat from inside its project keeps the project view', () => {
  it("a row of the project's rail: the rail stays as it was, no messages until this open's own answers, then the project's view", { timeout: 20000 }, async () => {
    fetchConversation.mockImplementation((id: string) =>
      later(id === 'conv-1' ? 300 : 0, () => ({ ...detail(P), conversation: { ...detail(P).conversation, id } })),
    );
    answerProject('ok', 0);
    rows.real = true;
    await open(`projectId=${P}&conversationId=conv-secret`, 300);
    expect(frames.at(-1)!.rail).toBe(true);
    const mark = frames.length;
    net.calls.length = 0;
    const rail = railElement();
    const clickAt = performance.now() - t0;
    await clickRow('conv-1', 600);
    const after = frames.slice(mark);
    // Until the chat's history answers (300 ms): the rail as it was on screen, kept, and none of the chat's messages.
    expect(after.filter((f) => f.t < clickAt + 250 && f.held).length).toBeGreaterThan(0);
    expect(beyondHold(mark, clickAt + 250, 'conv-1')).toEqual([]);
    expect(after.filter((f) => f.mode === 'main' || f.mode === 'opening')).toEqual([]);
    expect(railElement()).toBe(rail);
    expect(after.at(-1)!.mode).toBe(`project:${P}`);
    expect(after.at(-1)!.held).toBe(false);
    expect(after.at(-1)!.messages).toBe(true);
    expect(sharedProjectReads()).toHaveLength(1);
    expect(window.location.search).toBe(`?projectId=${P}&conversationId=conv-1`);
  });

  it("a chat picked in the project's More panel: the rail stays as it was, as for a row of the rail, then the project's view", { timeout: 20000 }, async () => {
    fetchConversation.mockImplementation((id: string) =>
      later(id === 'conv-1' ? 300 : 0, () => ({ ...detail(P), conversation: { ...detail(P).conversation, id } })),
    );
    answerProject('ok', 0);
    // One shared chat more than the rail shows: conv-1, the oldest, is only in More.
    const shared = ['conv-a', 'conv-b', 'conv-c', 'conv-1'].map((id, i) => ({
      _id: id, title: `Chat ${id}`, sessionType: 'chat', userId: 'u', initiator: 'u', isShared: true, isArchived: false,
      status: 'complete', lastActivityAt: Date.now() - i * 1000, createdAt: 'x', updatedAt: 'x',
    }));
    listProjectConversations.mockImplementation((id: string, params?: { section?: string }) =>
      later(0, () =>
        id === P && params?.section === 'shared'
          ? { conversations: shared, pagination: { ...PAGINATION, totalCount: shared.length } }
          : { conversations: [], pagination: { ...PAGINATION, totalCount: 0 } },
      ),
    );
    rows.real = true;
    panel.real = true;
    await open(`projectId=${P}&conversationId=conv-a`, 300);
    expect(frames.at(-1)!.mode).toBe(`project:${P}`);
    const list = document.querySelector<HTMLElement>('[data-chat-rail-list]')!;
    expect(list.querySelector('a[href*="conversationId=conv-1"]')).toBeNull();
    act(() => {
      fireEvent.click(within(list).getByRole('button', { name: 'More' }));
    });
    await settle(150);
    const pick = document.querySelector<HTMLAnchorElement>('[data-testid="more-panel"] a[href*="conversationId=conv-1"]');
    if (!pick) throw new Error('no row for conv-1 in the More panel');
    const mark = frames.length;
    const rail = railElement();
    const clickAt = performance.now() - t0;
    act(() => {
      fireEvent.click(pick);
    });
    await settle(600);
    frames.push(snapshot());
    const after = frames.slice(mark);
    // Until the chat's history answers (300 ms): the rail as it was on screen, kept, and none of the chat's messages.
    expect(after.filter((f) => f.t < clickAt + 250 && f.held).length).toBeGreaterThan(0);
    expect(beyondHold(mark, clickAt + 250, 'conv-1')).toEqual([]);
    expect(after.filter((f) => f.mode === 'main' || f.mode === 'opening')).toEqual([]);
    expect(railElement()).toBe(rail);
    expect(after.at(-1)!.mode).toBe(`project:${P}`);
    expect(after.at(-1)!.held).toBe(false);
    expect(after.at(-1)!.messages).toBe(true);
    // The pick closed the panel.
    expect(document.querySelector('[data-testid="more-panel"]')).toBeNull();
    expect(window.location.search).toBe(`?projectId=${P}&conversationId=conv-1`);
  });

  it('a row whose chat moved out since the list was read: the plain view once its history says so', { timeout: 20000 }, async () => {
    fetchConversation.mockImplementation((id: string) =>
      later(0, () => (id === 'conv-2' ? { ...detail(null), conversation: { ...detail(null).conversation, id } } : detail(P))),
    );
    answerProject('ok', 0);
    await open(`projectId=${P}&conversationId=conv-1`, 300);
    act(() => {
      router.push(`/chat/?projectId=${P}&conversationId=conv-2`);
    });
    await settle(400);
    frames.push(snapshot());
    expect(window.location.search).toBe('?conversationId=conv-2');
    expect(frames.at(-1)!.rail).toBe(false);
  });

  it('a chat moved out of the project after its row was opened is not put back by what the list said', { timeout: 20000 }, async () => {
    // The history is slow: until it answers, only what the list said (and the move) is known.
    fetchConversation.mockImplementation((id: string) =>
      later(id === 'conv-2' ? 500 : 0, () => (id === 'conv-2' ? { ...detail(null), conversation: { ...detail(null).conversation, id } } : detail(P))),
    );
    answerProject('ok', 0);
    act(() => {
      useChatStore.getState().moveConversationToProject('conv-2', null);
    });
    await open('conversationId=conv-2', 800);
    expect(frames.some((f) => f.rail)).toBe(false);
    expect(nav.log).toHaveLength(0);
    expect(window.location.search).toBe('?conversationId=conv-2');
  });

  it.each([
    ['as its answer starts', 'connected'],
    ['when its answer ends', 'completed'],
  ] as const)('a new chat started in the project stays in its view when it gets its id %s', { timeout: 20000 }, async (_l, when) => {
    answerProject('ok', 0);
    await open(`projectId=${P}`, 200);
    expect(frames.at(-1)!.rail).toBe(true);
    const mark = frames.length;
    act(() => {
      const store = useChatStore.getState();
      const slotId = store.createSlot(null);
      store.setActiveSlot(slotId);
      store.updateSlot(slotId, { projectId: P });
      if (when === 'connected') store.connectNewConversation(slotId, 'conv-new', 'New plan');
      else store.resolveSlotConvId(slotId, 'conv-new');
    });
    // The page writes the id into the address (`replaceState`), which Next follows.
    act(() => nav.set(window.location.pathname + window.location.search));
    await settle(200);
    frames.push(snapshot());
    expect(window.location.search).toBe(`?projectId=${P}&conversationId=conv-new`);
    expect(frames.slice(mark).every((f) => f.rail && f.mode === `project:${P}`)).toBe(true);
    expect(calls('fetchConversation')).toHaveLength(0);
  });

  it('removed from the project while the chat is open in it: back to the plain view quietly, no loop', { timeout: 20000 }, async () => {
    fetchConversation.mockImplementation(() => later(0, () => detail(P)));
    answerProject('ok', 0);
    await open(`projectId=${P}&conversationId=conv-1&messageId=m-7`, 300);
    expect(frames.at(-1)!.rail).toBe(true);
    const mark = frames.length;
    answerProject(403, 0);
    await act(async () => {
      await refreshSwrKey(projectDetailKey(P));
    });
    await settle(800);
    const after = frames.slice(mark);
    expect(window.location.search).toBe('?conversationId=conv-1&messageId=m-7');
    expect(after.at(-1)!.name).toBe(false);
    expect(after.at(-1)!.rail).toBe(false);
    expect(sharedProjectReads().length).toBeLessThanOrEqual(2);
    expect(toasts.filter((t) => t.kind === 'error')).toHaveLength(0);
  });
});

// ── 5. Sessions ──
describe('switching people in one tab', () => {
  it('B (outside the project) never sees what A (a member) loaded', { timeout: 20000 }, async () => {
    fetchConversation.mockImplementation(() => later(0, () => detail(P)));
    answerProject('ok', 0);
    await open('conversationId=conv-1', 400);
    expect(new URLSearchParams(window.location.search).get('projectId')).toBe(P);
    cleanup();
    observer?.disconnect();
    // A signs out (the session cache and the chat store are cleared), B signs in in the same tab.
    clearSessionCache();
    useChatStore.getState().reset();
    who.id = `${who.id}-B`;
    useUserStore.setState({ profile: { userId: who.id } } as never);
    useFeatureFlagsStore.setState({ flags: { ENABLE_PROJECTS: true } } as Partial<ReturnType<typeof useFeatureFlagsStore.getState>>);
    net.calls.length = 0;
    answerProject(403, 50);
    await open('conversationId=conv-1', 600);
    expect(frames.some((f) => f.name)).toBe(false);
    expect(frames.some((f) => f.rail)).toBe(false);
    expect(window.location.search).toBe('?conversationId=conv-1');
    expect(sharedProjectReads()).toHaveLength(1);
    expect(calls('project.listConversations')).toHaveLength(0);
  });
});

// ── 6. What this tab learnt earlier is checked again ──
// A mutable "server": which project each chat is in now, who can open which project, and how long each answer takes.
const Q = 'p-9';
const Q_NAME = 'Old home';
const OTHER_ANSWER = 'Blue whales are the largest animals.';
type Latency = number | 'hang' | 500;
const world = {
  convProject: {} as Record<string, string | null>,
  convMs: {} as Record<string, Latency>,
  access: {} as Record<string, 'ok' | 403 | 404>,
  projMs: {} as Record<string, number>,
  /** The chats each project's rail lists (none unless a case says). */
  lists: {} as Record<string, string[]>,
};
const SECRET_CHAT = 'conv-secret';
function chatDetail(id: string) {
  const base = detail(world.convProject[id] ?? null);
  const messages =
    id === 'conv-1'
      ? base.messages
      : base.messages.map((m) => (m.messageType === 'bot_response' ? { ...m, content: OTHER_ANSWER } : m));
  return { ...base, messages, conversation: { ...base.conversation, id, title: id, messages } };
}
function wireWorld() {
  fetchConversation.mockImplementation((id: string) => {
    const ms = world.convMs[id] ?? 0;
    if (ms === 'hang') return new Promise(() => {});
    if (ms === 500) return later(0, () => { throw httpFailure(500); });
    return later(ms, () => chatDetail(id));
  });
  getProject.mockImplementation((id: string) =>
    later(world.projMs[id] ?? 0, () => {
      const a = world.access[id] ?? 403;
      if (typeof a === 'number') throw httpFailure(a);
      return { ...PROJECT, _id: id, id, name: id === Q ? Q_NAME : NAME };
    }),
  );
  listProjectConversations.mockImplementation((id: string) =>
    later(world.projMs[id] ?? 0, () => {
      if (world.access[id] !== 'ok') throw httpFailure(403);
      const conversations = (world.lists[id] ?? []).map((c) => ({
        _id: c, title: c === SECRET_CHAT ? 'Secret plan chat' : c, sessionType: 'chat', userId: 'u', initiator: 'u', isShared: true,
        isArchived: false, status: 'complete', lastActivityAt: Date.now(), createdAt: 'x', updatedAt: 'x',
      }));
      return { conversations, pagination: { ...PAGINATION, totalCount: conversations.length } };
    }),
  );
}
async function go(search: string, settleMs: number, how: 'push' | 'replace' = 'push') {
  act(() => router[how](`/chat/?${search}`));
  await settle(settleMs);
  frames.push(snapshot());
}
/** A click on a row of `pid`'s rail: its link, which names the chat in that project. */
async function clickRailRow(pid: string, conv: string, settleMs: number) {
  act(() => {
    router.push(`/chat/?projectId=${pid}&conversationId=${conv}`);
  });
  await settle(settleMs);
  frames.push(snapshot());
}
const conversationReads = (id: string) => calls('fetchConversation').filter((c) => c.arg === id);
/** The person clicks the real row of `conv` in the project rail on screen (`rows.real`): its own click, then Next's. */
async function clickRow(conv: string, settleMs: number) {
  const link = document.querySelector<HTMLAnchorElement>(`[data-testid="sidebar"] a[href*="conversationId=${conv}"]`);
  if (!link) throw new Error(`no row for ${conv} in the rail`);
  act(() => {
    fireEvent.click(link);
  });
  await settle(settleMs);
  frames.push(snapshot());
}

describe('a chat reopened from this tab is checked again before its project’s view is drawn', () => {
  beforeEach(() => {
    world.convProject = { 'conv-1': Q, 'conv-2': null };
    world.convMs = {};
    world.access = { [P]: 'ok', [Q]: 'ok' };
    world.projMs = {};
    wireWorld();
  });

  it.each([
    ['moved to P, reopened by a bare link', P, 'conversationId=conv-1', `?projectId=${P}&conversationId=conv-1`],
    ['moved to P, reopened by a link naming its old project', P, `projectId=${Q}&conversationId=conv-1`, `?projectId=${P}&conversationId=conv-1`],
    ['moved out of any project, reopened by a bare link', null, 'conversationId=conv-1', '?conversationId=conv-1'],
    ['moved to P and this person removed from its old project, reopened by a bare link', 'P-Q-refused', 'conversationId=conv-1', `?projectId=${P}&conversationId=conv-1`],
  ] as const)('%s: never drawn under the project it left', { timeout: 20000 }, async (_l, dest, reopen, final) => {
    await open('conversationId=conv-1', 400);
    expect(window.location.search).toBe(`?projectId=${Q}&conversationId=conv-1`);
    await go('conversationId=conv-2', 300);
    // Another tab, or another person, moves the chat; this tab still holds its first answer.
    world.convProject['conv-1'] = dest === 'P-Q-refused' ? P : dest;
    if (dest === 'P-Q-refused') world.access[Q] = 403;
    net.calls.length = 0;
    const mark = frames.length;
    await go(reopen, 800);
    const after = frames.slice(mark);
    expect(after.filter((f) => f.mode === `project:${Q}`).map((f) => `${Math.round(f.t)}ms ${f.search}`)).toEqual([]);
    // A bare link is never rewritten from what this tab learnt earlier.
    expect(nav.log.filter((n) => n.href.includes(`projectId=${Q}`) && n.t - t0 >= after[0].t)).toEqual([]);
    expect(window.location.search).toBe(final);
    // The one check.
    expect(conversationReads('conv-1')).toHaveLength(1);
    expect(after.at(-1)!.messages).toBe(true);
    expect(document.body.innerHTML.includes(Q_NAME) || document.title.includes(Q_NAME)).toBe(false);
  });

  it('a chat still in its project, reopened by a bare link: back in its view after the check', { timeout: 20000 }, async () => {
    await open('conversationId=conv-1', 400);
    await go('conversationId=conv-2', 300);
    net.calls.length = 0;
    await go('conversationId=conv-1', 600);
    expect(window.location.search).toBe(`?projectId=${Q}&conversationId=conv-1`);
    expect(frames.at(-1)!.mode).toBe(`project:${Q}`);
    expect(conversationReads('conv-1')).toHaveLength(1);
    expect(nav.log.filter((n) => n.kind === 'push')).toHaveLength(2);
  });

  it('a chat that was in no project, reopened by a bare link: no check, nothing more than before', { timeout: 20000 }, async () => {
    await open('conversationId=conv-2', 300);
    await go('conversationId=conv-1', 400);
    net.calls.length = 0;
    await go('conversationId=conv-2', 400);
    expect(calls('fetchConversation')).toHaveLength(0);
    expect(sharedProjectReads()).toHaveLength(0);
    expect(window.location.search).toBe('?conversationId=conv-2');
  });

  it('the check fails: the plain view stays and the address is not rewritten', { timeout: 20000 }, async () => {
    await open('conversationId=conv-1', 400);
    await go('conversationId=conv-2', 300);
    world.convMs['conv-1'] = 500;
    const mark = frames.length;
    await go('conversationId=conv-1', 800);
    expect(frames.slice(mark).some((f) => f.rail)).toBe(false);
    expect(window.location.search).toBe('?conversationId=conv-1');
    expect(frames.at(-1)!.messages).toBe(true);
  });
});

describe('refused earlier in this tab, a member now', () => {
  beforeEach(() => {
    world.convProject = { 'conv-1': P, 'conv-2': null };
    world.convMs = {};
    world.access = { [P]: 403 };
    world.projMs = {};
    wireWorld();
  });

  it.each([
    ['reopened by a bare link', 'conversationId=conv-1', false],
    ['reopened by a link naming the project', `projectId=${P}&conversationId=conv-1`, false],
    ['opened by a bare link after the chat left this tab', 'conversationId=conv-1', true],
    ['reopened by a bare link, while another screen still holds the refusal', 'conversationId=conv-1', false, true],
    ['reopened by a link naming the project, while another screen still holds the refusal', `projectId=${P}&conversationId=conv-1`, false, true],
  ] as const)('%s: the project is asked again and opens', { timeout: 20000 }, async (_l, reopen, evict, held?: boolean) => {
    if (held) otherReader.projectId = P;
    await open('conversationId=conv-1', 400);
    expect(window.location.search).toBe('?conversationId=conv-1');
    await go('conversationId=conv-2', 300);
    // The owner adds this person to the project.
    world.access[P] = 'ok';
    if (evict) {
      const found = useChatStore.getState().getSlotByConvId('conv-1', { forAgentId: null });
      if (found) act(() => useChatStore.getState().evictSlot(found.slotId));
    }
    const navsBefore = nav.log.length;
    await go(reopen, 800);
    expect(window.location.search).toBe(`?projectId=${P}&conversationId=conv-1`);
    expect(frames.at(-1)!.mode).toBe(`project:${P}`);
    expect(frames.at(-1)!.messages).toBe(true);
    // A link naming the project keeps it: the old refusal is not acted on before the fresh answer.
    if (reopen.startsWith('projectId=')) expect(nav.log.slice(navsBefore).map((n) => n.href)).toEqual([`/chat/?${reopen}`]);
  });

  it('within one open, a link naming the project is refused once, and the project is not asked again', { timeout: 20000 }, async () => {
    await open(`projectId=${P}&conversationId=conv-1`, 600);
    expect(window.location.search).toBe('?conversationId=conv-1');
    expect(sharedProjectReads()).toHaveLength(1);
    expect(frames.some((f) => f.rail)).toBe(false);
  });

  it('a project left or deleted in this tab is not asked for again by a bare link', { timeout: 20000 }, async () => {
    world.access[P] = 'ok';
    await open('conversationId=conv-2', 300);
    // What leaving or deleting P here writes (`ProjectApi`): gone, without asking the server.
    act(() => writeSwrKey(projectDetailKey(P), null));
    // The server refuses it now. (Another screen's reader may still ask; the page and its rail do not.)
    world.access[P] = 404;
    net.calls.length = 0;
    await go('conversationId=conv-1', 600);
    expect(sharedProjectReads()).toHaveLength(0);
    expect(window.location.search).toBe('?conversationId=conv-1');
    expect(frames.some((f) => f.rail)).toBe(false);
  });
});

describe('a chat opened from a project’s rail', () => {
  beforeEach(() => {
    world.convProject = { 'conv-1': Q, 'conv-2': Q };
    world.convMs = {};
    world.access = { [P]: 'ok', [Q]: 'ok' };
    world.projMs = {};
    wireWorld();
  });

  it('its history never answers: a neutral rail, then the plain view once the wait is over; nothing of the project', { timeout: 20000 }, async () => {
    await open(`projectId=${Q}`, 300);
    world.convProject['conv-1'] = P;
    world.convMs['conv-1'] = 'hang';
    const mark = frames.length;
    const clickAt = performance.now() - t0;
    await clickRailRow(Q, 'conv-1', PROJECT_VIEW_WAIT_MS + 600);
    const after = frames.slice(mark);
    expect(after.filter((f) => f.rail || f.name)).toEqual([]);
    expect(after.some((f) => f.mode === 'opening')).toBe(true);
    expect(after.filter((f) => f.mode === 'opening' && f.t > clickAt + PROJECT_VIEW_WAIT_MS + 200)).toEqual([]);
    expect(after.at(-1)!.mode).toBe('main');
  });

  it('its history fails: the plain view at once, not after the wait', { timeout: 20000 }, async () => {
    await open(`projectId=${Q}`, 300);
    world.convMs['conv-1'] = 500;
    await clickRailRow(Q, 'conv-1', 600);
    expect(frames.at(-1)!.mode).toBe('main');
  });

  it('it moved since the rail was read: the history corrects the rail, and a later link naming that project draws nothing of it', { timeout: 20000 }, async () => {
    await open(`projectId=${Q}`, 300);
    world.convProject['conv-1'] = P;
    await clickRailRow(Q, 'conv-1', 600);
    expect(window.location.search).toBe(`?projectId=${P}&conversationId=conv-1`);
    await go('conversationId=conv-2', 300);
    const found = useChatStore.getState().getSlotByConvId('conv-1', { forAgentId: null });
    if (found) act(() => useChatStore.getState().evictSlot(found.slotId));
    world.convMs['conv-1'] = 300;
    const mark = frames.length;
    await go(`projectId=${Q}&conversationId=conv-1`, 800);
    expect(frames.slice(mark).filter((f) => f.mode === `project:${Q}`)).toEqual([]);
  });

  it('a chat opened before: a neutral rail and no messages until its check answers, then its project’s view', { timeout: 20000 }, async () => {
    await open(`projectId=${Q}&conversationId=conv-1`, 400);
    expect(frames.at(-1)!.mode).toBe(`project:${Q}`);
    await clickRailRow(Q, 'conv-2', 400);
    world.convMs['conv-1'] = 300;
    const mark = frames.length;
    const clickAt = performance.now() - t0;
    await clickRailRow(Q, 'conv-1', 700);
    const after = frames.slice(mark);
    expect(after.filter((f) => f.t < clickAt + 250 && (f.mode !== 'opening' || f.messages || f.name))).toEqual([]);
    expect(after.filter((f) => f.mode === 'main')).toEqual([]);
    expect(after.at(-1)!.mode).toBe(`project:${Q}`);
    expect(after.at(-1)!.messages).toBe(true);
    expect(conversationReads('conv-1')).toHaveLength(2);
  });

  it('a chat opened before whose check fails: the plain view at once, with its messages', { timeout: 20000 }, async () => {
    await open(`projectId=${Q}&conversationId=conv-1`, 400);
    await clickRailRow(Q, 'conv-2', 400);
    world.convMs['conv-1'] = 500;
    const clickAt = performance.now() - t0;
    await clickRailRow(Q, 'conv-1', 600);
    expect(frames.filter((f) => f.rail && f.t > clickAt + 300)).toEqual([]);
    expect(frames.at(-1)!.messages).toBe(true);
  });

  it('a chat opened before that moved out since: its messages are never drawn in the rail', { timeout: 20000 }, async () => {
    await open(`projectId=${Q}&conversationId=conv-1`, 400);
    await clickRailRow(Q, 'conv-2', 400);
    world.convProject['conv-1'] = null;
    world.convMs['conv-1'] = 300;
    const mark = frames.length;
    await clickRailRow(Q, 'conv-1', 700);
    const after = frames.slice(mark);
    expect(after.some((f) => f.mode === `project:${Q}` && f.messages)).toBe(false);
    expect(window.location.search).toBe('?conversationId=conv-1');
    expect(after.at(-1)!.messages).toBe(true);
  });

  it('a click from the plain view naming a project refused after 2 s: its rail is never drawn', { timeout: 20000 }, async () => {
    world.convProject['conv-2'] = null;
    await open('conversationId=conv-2', 300);
    world.access[Q] = 403;
    world.projMs[Q] = 2000;
    world.convMs['conv-1'] = 'hang';
    const mark = frames.length;
    await clickRailRow(Q, 'conv-1', 2600);
    expect(frames.slice(mark).some((f) => f.rail)).toBe(false);
    expect(document.body.innerHTML.includes(Q_NAME)).toBe(false);
  });
});

describe('the main lists while a project the address names is confirmed', () => {
  beforeEach(() => {
    world.convProject = { 'conv-1': P };
    world.convMs = { 'conv-1': 300 };
    world.access = { [P]: 'ok' };
    world.projMs = { [P]: 600 };
    wireWorld();
  });

  it('a link naming the chat’s project: the main lists are not asked for before its view shows', { timeout: 20000 }, async () => {
    await open(`projectId=${P}&conversationId=conv-1`, 1200);
    expect(frames.at(-1)!.mode).toBe(`project:${P}`);
    expect(mainLists.wanted.filter((w) => w.enabled)).toEqual([]);
  });

  it('a bare link: the main lists load, as before', { timeout: 20000 }, async () => {
    await open('conversationId=conv-1', 1200);
    expect(mainLists.wanted.some((w) => w.enabled)).toBe(true);
  });
});

// ── 7. Only this open's answer about the project counts ──
const projectReads = (id: string) => sharedProjectReads().filter((c) => c.arg === id);

describe('removed from the project since the chat was last opened in this tab', () => {
  beforeEach(() => {
    world.convProject = { 'conv-1': P, 'conv-2': null };
    world.convMs = {};
    world.access = { [P]: 'ok' };
    world.projMs = {};
    wireWorld();
  });

  it.each([
    ['a bare link', 'conversationId=conv-1', '?conversationId=conv-1'],
    ['a link naming the project', `projectId=${P}&conversationId=conv-1`, '?conversationId=conv-1'],
  ] as const)('reopened by %s within a minute: nothing of the project, and it is asked again', { timeout: 20000 }, async (_l, reopen, final) => {
    await open('conversationId=conv-1', 400);
    expect(window.location.search).toBe(`?projectId=${P}&conversationId=conv-1`);
    expect(frames.at(-1)!.mode).toBe(`project:${P}`);
    await go('conversationId=conv-2', 300);
    // The owner removes this person; the chat stays shared with them. The tab still holds the project's 200.
    world.access[P] = 403;
    net.calls.length = 0;
    const mark = frames.length;
    await go(reopen, 800);
    const after = frames.slice(mark);
    expect(after.filter((f) => f.rail || f.name || f.secretChat).map((f) => `${Math.round(f.t)}ms ${f.mode}`)).toEqual([]);
    expect(nav.log.filter((n) => n.href.includes(`projectId=${P}`) && n.t - t0 >= after[0].t && !reopen.includes(P))).toEqual([]);
    expect(window.location.search).toBe(final);
    expect(projectReads(P)).toHaveLength(1);
    expect(after.at(-1)!.messages).toBe(true);
  });

  it('removed while the reopened chat’s check is out: nothing of the project once it answers', { timeout: 20000 }, async () => {
    await open(`projectId=${P}&conversationId=conv-1`, 400);
    await go('conversationId=conv-2', 300);
    world.convMs['conv-1'] = 400;
    const mark = frames.length;
    await go(`projectId=${P}&conversationId=conv-1`, 100);
    world.access[P] = 403;
    await go(`projectId=${P}&conversationId=conv-1`, 0, 'replace');
    await settle(900);
    frames.push(snapshot());
    // The reopen's own read was asked before the removal and answered yes; the replace is the same open.
    expect(frames.slice(mark).filter((f) => f.rail && !f.messages)).toEqual([]);
  });

  it('left the chat page and came back to the same chat: a new open, nothing of the project once refused', { timeout: 20000 }, async () => {
    const first = await open('conversationId=conv-1', 400);
    expect(frames.at(-1)!.mode).toBe(`project:${P}`);
    // Another screen of the app; the owner removes this person meanwhile. The chat stays shared with them.
    first.view.unmount();
    world.access[P] = 403;
    net.calls.length = 0;
    await open(`projectId=${P}&conversationId=conv-1`, 800);
    expect(frames.filter((f) => f.rail || f.name || f.secretChat).map((f) => `${Math.round(f.t)}ms ${f.mode}`)).toEqual([]);
    expect(projectReads(P)).toHaveLength(1);
    expect(window.location.search).toBe('?conversationId=conv-1');
  });

  it('strict mode mounts the page twice: still one open, one read of the project, then its view', { timeout: 20000 }, async () => {
    window.history.replaceState(null, '', `/chat/?projectId=${P}&conversationId=conv-1`);
    nav.reset(`projectId=${P}&conversationId=conv-1`);
    watch();
    render(
      <React.StrictMode>
        <App />
      </React.StrictMode>,
    );
    await settle(800);
    frames.push(snapshot());
    expect(frames.at(-1)!.mode).toBe(`project:${P}`);
    expect(projectReads(P)).toHaveLength(1);
  });

  it('still a member: one read of the project for the reopen, then its view', { timeout: 20000 }, async () => {
    await open('conversationId=conv-1', 400);
    await go('conversationId=conv-2', 300);
    net.calls.length = 0;
    await go('conversationId=conv-1', 600);
    expect(window.location.search).toBe(`?projectId=${P}&conversationId=conv-1`);
    expect(frames.at(-1)!.mode).toBe(`project:${P}`);
    expect(projectReads(P)).toHaveLength(1);
  });

  it('the first frame of a reopen is judged by the new open, not the one before it', { timeout: 20000 }, async () => {
    await open(`projectId=${P}&conversationId=conv-1`, 400);
    await go('conversationId=conv-2', 300);
    world.access[P] = 403;
    world.projMs[P] = 300;
    const mark = frames.length;
    act(() => router.push(`/chat/?projectId=${P}&conversationId=conv-1`));
    frames.push(snapshot());
    await settle(700);
    frames.push(snapshot());
    expect(frames.slice(mark).filter((f) => f.rail || f.name)).toEqual([]);
  });
});

describe('the rail mounts before the page (the layout keeps it)', () => {
  beforeEach(() => {
    world.convProject = { 'conv-1': P };
    world.convMs = {};
    world.access = { [P]: 403 };
    world.projMs = {};
    wireWorld();
  });

  it('a link naming a project this person cannot open: one read of it, shared by the rail and the page', { timeout: 20000 }, async () => {
    layout.pageHidden = true;
    const { view } = await open(`projectId=${P}&conversationId=conv-1&messageId=m-7`, 200);
    expect(projectReads(P)).toHaveLength(1);
    layout.pageHidden = false;
    view.rerender(<App />);
    await settle(600);
    frames.push(snapshot());
    expect(window.location.search).toBe('?conversationId=conv-1&messageId=m-7');
    expect(projectReads(P)).toHaveLength(1);
    expect(frames.some((f) => f.rail || f.name)).toBe(false);
  });

  it('a member: one read, then the project view', { timeout: 20000 }, async () => {
    world.access[P] = 'ok';
    layout.pageHidden = true;
    const { view } = await open(`projectId=${P}&conversationId=conv-1`, 200);
    layout.pageHidden = false;
    view.rerender(<App />);
    await settle(600);
    frames.push(snapshot());
    expect(frames.at(-1)!.mode).toBe(`project:${P}`);
    expect(projectReads(P)).toHaveLength(1);
  });

  it("a project's home: the page mounting after the rail's answer does not read the project again", { timeout: 20000 }, async () => {
    world.access[P] = 'ok';
    layout.pageHidden = true;
    const { view } = await open(`projectId=${P}`, 200);
    expect(projectReads(P)).toHaveLength(1);
    layout.pageHidden = false;
    view.rerender(<App />);
    await settle(600);
    frames.push(snapshot());
    expect(frames.at(-1)!.mode).toBe(`project:${P}`);
    expect(projectReads(P)).toHaveLength(1);
  });
});

describe("another screen's reader of the project, while this open reads it", () => {
  beforeEach(() => {
    world.convProject = { 'conv-1': P };
    world.convMs = {};
    world.access = { [P]: 'ok' };
    world.projMs = { [P]: 300 };
    wireWorld();
  });

  it.each([
    ['a member', 'ok'],
    ['a non-member', 403],
  ] as const)('%s: a reader mounting while the read is out waits for it (one read)', { timeout: 20000 }, async (_label, access) => {
    world.access[P] = access as 'ok';
    const { view } = await open(`projectId=${P}&conversationId=conv-1`, 50);
    expect(projectReads(P)).toHaveLength(1);
    otherReader.projectId = P;
    view.rerender(<App />);
    await settle(600);
    expect(projectReads(P)).toHaveLength(1);
  });

  it('a member: a reader mounting after the answer does not read it again', { timeout: 20000 }, async () => {
    const { view } = await open(`projectId=${P}&conversationId=conv-1`, 600);
    expect(projectReads(P)).toHaveLength(1);
    otherReader.projectId = P;
    view.rerender(<App />);
    await settle(400);
    frames.push(snapshot());
    expect(frames.at(-1)!.mode).toBe(`project:${P}`);
    expect(projectReads(P)).toHaveLength(1);
  });
});

describe('a failed read of the project is asked again by the next open', () => {
  beforeEach(() => {
    world.convProject = { 'conv-1': P, 'conv-2': P };
    world.convMs = {};
    world.access = { [P]: 500 as unknown as 403 };
    world.projMs = {};
    wireWorld();
  });

  it('after a 500, a chat in the project opened on the same project address reads it again and opens in it', { timeout: 20000 }, async () => {
    await open(`projectId=${P}&conversationId=conv-1`, 500);
    expect(frames.at(-1)!.rail).toBe(false);
    world.access[P] = 'ok';
    net.calls.length = 0;
    await go(`projectId=${P}&conversationId=conv-2`, 800);
    expect(projectReads(P)).toHaveLength(1);
    expect(frames.at(-1)!.mode).toBe(`project:${P}`);
  });
});

describe('the main lists whenever the plain view stays', () => {
  beforeEach(() => {
    world.convProject = { 'conv-1': P };
    world.convMs = {};
    world.access = { [P]: 'ok' };
    world.projMs = {};
    wireWorld();
  });

  it.each([
    ['the project read fails (500)', () => { world.access[P] = 500 as unknown as 403; }, 600],
    ['the history fails (500)', () => { world.convMs['conv-1'] = 500; }, 600],
    ['the history never answers', () => { world.convMs['conv-1'] = 'hang'; }, PROJECT_VIEW_WAIT_MS + 600],
  ] as const)('a link naming the project, %s: the plain view loads the main lists', { timeout: 20000 }, async (_l, setup, settleMs) => {
    setup();
    await open(`projectId=${P}&conversationId=conv-1`, settleMs);
    expect(window.location.search).toBe(`?projectId=${P}&conversationId=conv-1`);
    expect(frames.at(-1)!.rail).toBe(false);
    expect(mainLists.wanted.at(-1)!.enabled).toBe(true);
  });
});

describe('a rail click waits for this open’s own answers', () => {
  beforeEach(() => {
    world.convProject = { 'conv-1': Q, 'conv-2': null };
    world.convMs = {};
    world.access = { [P]: 'ok', [Q]: 'ok' };
    world.projMs = {};
    wireWorld();
  });

  it('a history slower than the wait is read once, and the chat shows when it answers', { timeout: 20000 }, async () => {
    await open(`projectId=${Q}`, 300);
    world.convMs['conv-1'] = PROJECT_VIEW_WAIT_MS + 100;
    net.calls.length = 0;
    const clickAt = performance.now() - t0;
    await clickRailRow(Q, 'conv-1', PROJECT_VIEW_WAIT_MS + 900);
    expect(conversationReads('conv-1')).toHaveLength(1);
    const shown = frames.find((f) => f.messages && f.t > clickAt);
    expect(shown).toBeDefined();
    expect(shown!.t - clickAt).toBeLessThan(PROJECT_VIEW_WAIT_MS + 700);
    expect(frames.at(-1)!.mode).toBe(`project:${Q}`);
  });

  it('the project answers after the history: neutral until it answers, never the plain view or the messages, then its view', { timeout: 20000 }, async () => {
    await open(`projectId=${Q}`, 300);
    world.convMs['conv-1'] = 100;
    world.projMs[Q] = 700;
    const mark = frames.length;
    const clickAt = performance.now() - t0;
    await clickRailRow(Q, 'conv-1', 1100);
    const after = frames.slice(mark);
    expect(after.filter((f) => f.mode !== 'opening' && f.mode !== `project:${Q}`).map((f) => `${Math.round(f.t - clickAt)}ms ${f.mode}`)).toEqual([]);
    expect(after.filter((f) => (f.messages || f.rail) && f.t < clickAt + 600)).toEqual([]);
    expect(after.at(-1)!.mode).toBe(`project:${Q}`);
    expect(after.at(-1)!.messages).toBe(true);
  });

  it('this person was removed from the project whose rail was clicked: nothing of it, and the plain view once it refuses', { timeout: 20000 }, async () => {
    await open(`projectId=${Q}`, 300);
    world.access[Q] = 403;
    world.projMs[Q] = 200;
    world.convMs['conv-1'] = 'hang';
    const mark = frames.length;
    await clickRailRow(Q, 'conv-1', 700);
    expect(frames.slice(mark).filter((f) => f.rail || f.name)).toEqual([]);
    expect(frames.at(-1)!.mode).toBe('main');
  });
});

describe('an open is what the address names, and each open asks for itself', () => {
  beforeEach(() => {
    world.convProject = { 'conv-1': P, 'conv-2': null };
    world.convMs = {};
    world.access = { [P]: 'ok', [Q]: 'ok' };
    world.projMs = {};
    wireWorld();
  });
  const drawnOfP = (from: number) =>
    frames.slice(from).filter((f) => f.rail || f.name || f.secretChat).map((f) => `${Math.round(f.t)}ms ${f.mode} ${f.search}`);

  // An address naming no chat (the new-chat view, an agent's home) ends the chat's open.
  it.each([
    ['the new-chat view', ''],
    ['an agent’s home', 'agentId=agent-a'],
  ])('the chat in P, then %s, removed from P, the chat again by a bare link: nothing of P', { timeout: 20000 }, async (_l, away) => {
    await open('conversationId=conv-1', 400);
    expect(frames.at(-1)!.mode).toBe(`project:${P}`);
    act(() => router.push(away ? `/chat/?${away}` : '/chat/'));
    await settle(300);
    world.access[P] = 403;
    net.calls.length = 0;
    const mark = frames.length;
    await go('conversationId=conv-1', 800);
    expect(drawnOfP(mark)).toEqual([]);
    expect(projectReads(P)).toHaveLength(1);
    expect(window.location.search).toBe('?conversationId=conv-1');
  });

  // A project's home asks on every open, even with a yes from a moment ago.
  it('P’s home after a chat’s open was told yes, removed since: asked again, nothing of P', { timeout: 20000 }, async () => {
    await open('conversationId=conv-1', 400);
    world.access[P] = 403;
    net.calls.length = 0;
    const mark = frames.length;
    await go(`projectId=${P}`, 600);
    expect(projectReads(P)).toHaveLength(1);
    // A home is in its project's mode from the start; its name and its chats wait for this open's answer.
    expect(frames.slice(mark).filter((f) => f.name || f.secretChat).map((f) => `${Math.round(f.t)}ms ${f.search}`)).toEqual([]);
  });

  it('a chat started on P’s home goes on with the home’s open: no new read of P, its view throughout', { timeout: 20000 }, async () => {
    await open(`projectId=${P}`, 400);
    expect(frames.at(-1)!.name).toBe(true);
    world.convProject['conv-new'] = P;
    net.calls.length = 0;
    let slotId = '';
    await act(async () => {
      const st = useChatStore.getState();
      slotId = st.createSlot(null);
      st.updateSlot(slotId, { projectId: P });
      st.setActiveSlot(slotId);
    });
    const mark = frames.length;
    await act(async () => {
      useChatStore.getState().connectNewConversation(slotId, 'conv-new', 'Brand new');
    });
    await settle(400);
    expect(projectReads(P)).toHaveLength(0);
    expect(window.location.search).toBe(`?projectId=${P}&conversationId=conv-new`);
    expect(frames.slice(mark).filter((f) => f.mode !== `project:${P}`).map((f) => f.mode)).toEqual([]);
  });

  // A notice for the chat already open is a new open: it asks again, and draws nothing it was not told.
  it('a notice for the chat on screen, removed from P meanwhile: asked again, nothing of P', { timeout: 20000 }, async () => {
    await open('conversationId=conv-1', 400);
    expect(window.location.search).toBe(`?projectId=${P}&conversationId=conv-1`);
    world.access[P] = 403;
    net.calls.length = 0;
    const mark = frames.length;
    const href = `/chat/?projectId=${P}&conversationId=conv-1`;
    act(() => {
      useChatStore.getState().invalidateConversation('conv-1');
      openAgainIfShown(href);
      router.push(href);
    });
    await settle(800);
    frames.push(snapshot());
    expect(projectReads(P)).toHaveLength(1);
    expect(drawnOfP(mark)).toEqual([]);
  });

  it('Back to an entry with the same address, removed from P meanwhile: asked again, nothing of P', { timeout: 20000 }, async () => {
    await open('conversationId=conv-1', 400);
    world.access[P] = 403;
    net.calls.length = 0;
    const mark = frames.length;
    act(() => {
      window.dispatchEvent(new PopStateEvent('popstate'));
    });
    await settle(800);
    frames.push(snapshot());
    expect(projectReads(P)).toHaveLength(1);
    expect(drawnOfP(mark)).toEqual([]);
  });

  // Another screen refreshing the project while this open's read is out.
  it('a refresh of P while this open’s read is out, removed in between: P never shows', { timeout: 20000 }, async () => {
    // Both reads take 600 ms, so the yes asked before the removal lands first.
    world.projMs[P] = 600;
    const mark = frames.length;
    await open(`projectId=${P}&conversationId=conv-1`, 100);
    world.access[P] = 403;
    act(() => refreshSwrKey(projectDetailKey(P)));
    await settle(1500);
    frames.push(snapshot());
    expect(drawnOfP(mark)).toEqual([]);
    expect(frames.at(-1)!.rail).toBe(false);
  });

  // Found by the model test: the check's answer still counts after the stale project left the address.
  it('a stale link naming a project this person cannot open, the chat moved to P since: P’s view, asked in this open', { timeout: 20000 }, async () => {
    // First opened here while in no project: the page holds it as in none.
    world.convProject['conv-1'] = null;
    await open('conversationId=conv-1', 400);
    await go('conversationId=conv-2', 300);
    world.convProject['conv-1'] = P;
    world.access[Q] = 403;
    // The check answers after Q's refusal has dropped Q from the address.
    world.convMs['conv-1'] = 150;
    net.calls.length = 0;
    await go(`projectId=${Q}&conversationId=conv-1`, 800);
    expect(window.location.search).toBe(`?projectId=${P}&conversationId=conv-1`);
    expect(frames.at(-1)!.mode).toBe(`project:${P}`);
    expect(projectReads(P)).toHaveLength(1);
  });

  // Found by the model test: an answer asked before a move made here does not undo the move.
  it('the chat moved out of P here while its check is out: the check’s older answer does not put it back', { timeout: 20000 }, async () => {
    await open('conversationId=conv-1', 400);
    await go('conversationId=conv-2', 300);
    // The check says where the chat was when it was asked (in P), and answers after the move.
    fetchConversation.mockImplementation((id: string) => {
      const asked = chatDetail(id);
      return later(id === 'conv-1' ? 200 : 0, () => asked);
    });
    const mark = frames.length;
    await go('conversationId=conv-1', 50);
    await act(async () => {
      world.convProject['conv-1'] = null;
      useChatStore.getState().moveConversationToProject('conv-1', null);
    });
    await settle(500);
    frames.push(snapshot());
    expect(frames.slice(mark).filter((f) => f.rail && f.messages).map((f) => `${Math.round(f.t)}ms ${f.mode}`)).toEqual([]);
    expect(frames.at(-1)!.rail).toBe(false);
    expect(window.location.search).toBe('?conversationId=conv-1');
  });

  it('the chat moved out of P here while its history is out: the history’s older answer does not put it back', { timeout: 20000 }, async () => {
    // The check answers at once; the history says where the chat was when it was asked, and answers after the move.
    fetchConversation.mockImplementation((id: string, _page?: number, _limit?: number, opts?: { quiet?: boolean }) => {
      const asked = chatDetail(id);
      return later(id === 'conv-1' && !opts?.quiet ? 200 : 0, () => asked);
    });
    await open('conversationId=conv-1', 50);
    const mark = frames.length;
    await act(async () => {
      world.convProject['conv-1'] = null;
      useChatStore.getState().moveConversationToProject('conv-1', null);
    });
    await settle(500);
    frames.push(snapshot());
    expect(frames.slice(mark).filter((f) => f.rail).map((f) => `${Math.round(f.t)}ms ${f.mode}`)).toEqual([]);
    expect(window.location.search).toBe('?conversationId=conv-1');
  });

  it('a check asked in an earlier open answering late: the open on screen keeps its own answer', { timeout: 20000 }, async () => {
    world.access[P] = 'ok';
    let checks = 0;
    fetchConversation.mockImplementation((id: string, _page?: number, _limit?: number, opts?: { quiet?: boolean }) => {
      const asked = chatDetail(id);
      const first = id === 'conv-1' && opts?.quiet && (checks += 1) === 1;
      return later(first ? 700 : 0, () => asked);
    });
    await open('conversationId=conv-1', 100);
    await go('conversationId=conv-2', 100);
    // Back on the chat: its check is asked in this open and answers late.
    await go('conversationId=conv-1', 50);
    await go('conversationId=conv-2', 100);
    await go('conversationId=conv-1', 300);
    expect(checks).toBe(2);
    expect(frames.at(-1)!.mode).toBe(`project:${P}`);
    const mark = frames.length;
    await settle(700);
    frames.push(snapshot());
    expect(frames.slice(mark).filter((f) => f.mode !== `project:${P}`).map((f) => `${Math.round(f.t)}ms ${f.mode}`)).toEqual([]);
  });

  // A chat's filters go back under the address's project only when the chat is in it.
  it('a stale link naming another project: the chat’s filters are not restored under that project', { timeout: 20000 }, async () => {
    const restoredUnder: string[] = [];
    const real = useChatStore.getState().restoreProjectKnowledgeScope;
    useChatStore.setState({
      restoreProjectKnowledgeScope: (projectId: string, scope: Parameters<typeof real>[1]) => {
        restoredUnder.push(projectId);
        real(projectId, scope);
      },
    });
    const base = chatDetail('conv-1');
    const asked = {
      ...base.messages[0],
      appliedFilters: { apps: [{ id: 'app-1', name: 'Drive' }], kb: [] },
      author: { userId: who.id },
    };
    const messages = [asked, base.messages[1]];
    fetchConversation.mockImplementation(() => later(0, () => ({ ...base, messages, conversation: { ...base.conversation, messages } })));
    await open(`projectId=${Q}&conversationId=conv-1`, 600);
    expect(restoredUnder).not.toContain(Q);
  });
});

describe('a link or Back to an address this open rewrote itself earlier is a new open', () => {
  beforeEach(() => {
    world.convProject = { 'conv-1': P, 'conv-2': null };
    world.convMs = {};
    world.access = { [P]: 'ok', [Q]: 'ok' };
    world.projMs = {};
    wireWorld();
  });
  const drawnOf = (pid: string, from: number) =>
    frames
      .slice(from)
      .filter((f) => f.mode === `project:${pid}` || (pid === P && (f.name || f.secretChat)))
      .map((f) => `${Math.round(f.t)}ms ${f.mode} ${f.search}`);
  /** The browser's Back or Forward: the location changes, popstate fires, then Next draws the entry. */
  const back = async (search: string, settleMs: number) => {
    act(() => {
      window.history.replaceState(null, '', `/chat/?${search}`);
      window.dispatchEvent(new PopStateEvent('popstate'));
      nav.set(`/chat/?${search}`);
    });
    await settle(settleMs);
    frames.push(snapshot());
  };

  // A stale link: the page drops the project it names, then adds the chat's own (two rewrites in one open).
  it.each([
    ['a project this person can open', 'ok'],
    ['a project this person cannot open', 403],
  ] as const)('a stale link naming %s, the chat’s project added; removed from it; a bare link to the chat: nothing of it, asked again', { timeout: 20000 }, async (_l, qAccess) => {
    world.access[Q] = qAccess;
    await open(`projectId=${Q}&conversationId=conv-1`, 900);
    expect(window.location.search).toBe(`?projectId=${P}&conversationId=conv-1`);
    world.access[P] = 403;
    net.calls.length = 0;
    const mark = frames.length;
    await go('conversationId=conv-1', 1200);
    expect(drawnOf(P, mark)).toEqual([]);
    expect(projectReads(P)).toHaveLength(1);
    expect(window.location.search).toBe('?conversationId=conv-1');
  });

  it('the same by the Inbox’s link to the chat', { timeout: 20000 }, async () => {
    await open(`projectId=${Q}&conversationId=conv-1`, 900);
    expect(window.location.search).toBe(`?projectId=${P}&conversationId=conv-1`);
    world.access[P] = 403;
    net.calls.length = 0;
    const mark = frames.length;
    act(() => {
      openAgainIfShown('/chat/?conversationId=conv-1');
      router.push('/chat/?conversationId=conv-1');
    });
    await settle(1200);
    frames.push(snapshot());
    expect(drawnOf(P, mark)).toEqual([]);
    expect(projectReads(P)).toHaveLength(1);
    expect(window.location.search).toBe('?conversationId=conv-1');
  });

  it('Back to an earlier bare entry of the chat, after a stale link in which its project was added; removed since: nothing of it', { timeout: 20000 }, async () => {
    world.access[P] = 403;
    await open('conversationId=conv-1', 600);
    expect(window.location.search).toBe('?conversationId=conv-1');
    world.access[P] = 'ok';
    await go(`projectId=${Q}&conversationId=conv-1`, 900);
    expect(window.location.search).toBe(`?projectId=${P}&conversationId=conv-1`);
    world.access[P] = 403;
    net.calls.length = 0;
    const mark = frames.length;
    await back('conversationId=conv-1', 1200);
    expect(drawnOf(P, mark)).toEqual([]);
    expect(projectReads(P)).toHaveLength(1);
    expect(window.location.search).toBe('?conversationId=conv-1');
  });

  it('a link naming a project to an address the page rewrote to earlier, the chat moved here since: asked again, nothing of the project it was moved to', { timeout: 20000 }, async () => {
    await open(`projectId=${Q}&conversationId=conv-1`, 900);
    expect(window.location.search).toBe(`?projectId=${P}&conversationId=conv-1`);
    world.convProject['conv-1'] = Q;
    act(() => useChatStore.getState().moveConversationToProject('conv-1', Q));
    await settle(600);
    frames.push(snapshot());
    expect(window.location.search).toBe(`?projectId=${Q}&conversationId=conv-1`);
    // Moved back to P elsewhere, and this person removed from Q.
    world.convProject['conv-1'] = P;
    world.access[Q] = 403;
    net.calls.length = 0;
    const mark = frames.length;
    await go(`projectId=${P}&conversationId=conv-1`, 1200);
    expect(drawnOf(Q, mark)).toEqual([]);
    expect(projectReads(P)).toHaveLength(1);
    expect(frames.at(-1)!.mode).toBe(`project:${P}`);
    expect(window.location.search).toBe(`?projectId=${P}&conversationId=conv-1`);
  });

  // Refused, then added: the address on screen is the bare one the page wrote.
  it('a link naming a project this person cannot open, dropped to bare; added to it; the Inbox’s link to the chat asks again', { timeout: 20000 }, async () => {
    world.access[P] = 403;
    await open(`projectId=${P}&conversationId=conv-1`, 900);
    expect(window.location.search).toBe('?conversationId=conv-1');
    world.access[P] = 'ok';
    net.calls.length = 0;
    act(() => {
      openAgainIfShown('/chat/?conversationId=conv-1');
      router.push('/chat/?conversationId=conv-1');
    });
    await settle(1200);
    frames.push(snapshot());
    expect(projectReads(P)).toHaveLength(1);
    expect(frames.at(-1)!.mode).toBe(`project:${P}`);
    expect(window.location.search).toBe(`?projectId=${P}&conversationId=conv-1`);
  });

  // A known limit: Next draws nothing for a link to the address on screen (it only replaces the history entry), so
  // there is no new open to ask in. A notice, a reload or any other navigation asks again.
  it('the same, by another link to the address on screen: no navigation, nothing asked, the plain view stays', { timeout: 20000 }, async () => {
    world.access[P] = 403;
    await open(`projectId=${P}&conversationId=conv-1`, 900);
    expect(window.location.search).toBe('?conversationId=conv-1');
    world.access[P] = 'ok';
    net.calls.length = 0;
    await go('conversationId=conv-1', 1200);
    expect(projectReads(P)).toHaveLength(0);
    expect(frames.at(-1)!.mode).toBe('main');
  });
});

describe('a rail click keeps the rail on screen, and nothing more, until this open’s own answers', () => {
  beforeEach(() => {
    world.convProject = { 'conv-1': P, 'conv-2': P };
    world.convMs = {};
    world.access = { [P]: 'ok', [Q]: 'ok' };
    world.projMs = {};
    world.lists = { [P]: ['conv-1', 'conv-2', SECRET_CHAT] };
    wireWorld();
    rows.real = true;
  });
  const ofP = (from: number, before: number) =>
    frames
      .slice(from)
      .filter((f) => f.t < before && (f.rail || f.name || f.secretChat || f.messages))
      .map((f) => `${Math.round(f.t)}ms ${f.mode} ${f.search}`);

  it('a click in P’s rail while its home’s answer is still out: the rail stays, still with nothing of P, until the chat’s history says where it is', { timeout: 20000 }, async () => {
    world.projMs[P] = 300;
    await open(`projectId=${P}`, 400);
    world.convMs['conv-2'] = 1200;
    const mark = frames.length;
    const clickAt = performance.now() - t0;
    await clickRow('conv-2', 1600);
    // The chat is not drawn before its history says where it is; the rail shows only what this open was told yes for.
    expect(frames.slice(mark).filter((f) => f.t < clickAt + 1100 && f.messages)).toEqual([]);
    expect(frames.slice(mark).some((f) => f.held)).toBe(true);
    expect(beyondHold(mark, clickAt + 1100, 'conv-2')).toEqual([]);
    expect(frames.at(-1)!.mode).toBe(`project:${P}`);
  });

  it('a click in P’s rail once its home was told yes: the rail stays as it was, no messages until this open’s own answers', { timeout: 20000 }, async () => {
    await open(`projectId=${P}`, 300);
    expect(frames.at(-1)!.name).toBe(true);
    world.convMs['conv-2'] = 1200;
    net.calls.length = 0;
    const mark = frames.length;
    const clickAt = performance.now() - t0;
    await clickRow('conv-2', 1600);
    expect(frames.slice(mark).some((f) => f.held && f.name)).toBe(true);
    expect(beyondHold(mark, clickAt + 1100, 'conv-2')).toEqual([]);
    expect(frames.slice(mark).filter((f) => f.mode === 'main' || f.mode === 'opening')).toEqual([]);
    expect(frames.at(-1)!.mode).toBe(`project:${P}`);
    expect(sharedProjectReads()).toHaveLength(1);
  });

  it('a click in P’s rail on a chat opened before: the rail stays until its check answers, never its cached messages', { timeout: 20000 }, async () => {
    await open(`projectId=${P}&conversationId=conv-2`, 400);
    await clickRow('conv-1', 400);
    world.convMs['conv-2'] = 600;
    const mark = frames.length;
    const clickAt = performance.now() - t0;
    await clickRow('conv-2', 1000);
    expect(frames.slice(mark).some((f) => f.held)).toBe(true);
    expect(beyondHold(mark, clickAt + 500, 'conv-2')).toEqual([]);
    expect(frames.at(-1)!.mode).toBe(`project:${P}`);
  });

  it('its history never answers: the rail is kept for the wait at most, then the plain view', { timeout: 20000 }, async () => {
    await open(`projectId=${P}&conversationId=conv-1`, 400);
    world.convMs['conv-2'] = 'hang';
    const mark = frames.length;
    const clickAt = performance.now() - t0;
    await clickRow('conv-2', PROJECT_VIEW_WAIT_MS + 600);
    const after = frames.slice(mark);
    expect(after.some((f) => f.held)).toBe(true);
    expect(after.filter((f) => f.held && f.t > clickAt + PROJECT_VIEW_WAIT_MS + 200)).toEqual([]);
    expect(beyondHold(mark, clickAt + PROJECT_VIEW_WAIT_MS - 100, 'conv-2')).toEqual([]);
    expect(after.at(-1)!.mode).toBe('main');
    expect(after.at(-1)!.name || after.at(-1)!.secretChat).toBe(false);
  });

  it('removed from P, then a click in its rail: only the rail already on screen, no read of its chats, then the plain view once refused', { timeout: 20000 }, async () => {
    await open(`projectId=${P}&conversationId=conv-1`, 400);
    expect(frames.at(-1)!.secretChat).toBe(true);
    world.access[P] = 403;
    world.projMs[P] = 200;
    const lists = calls('project.listConversations').length;
    const mark = frames.length;
    await clickRow('conv-2', 800);
    const after = frames.slice(mark);
    expect(after.some((f) => f.held)).toBe(true);
    expect(after.filter((f) => f.messages)).toEqual([]);
    expect(calls('project.listConversations')).toHaveLength(lists);
    expect(after.at(-1)!.mode).toBe('main');
    expect(after.at(-1)!.name || after.at(-1)!.secretChat).toBe(false);
  });

  it('a row whose link carries orgId, dropped from the address once drawn: still the same click, the rail kept', { timeout: 20000 }, async () => {
    await open(`projectId=${P}&conversationId=conv-1`, 400);
    world.convMs['conv-2'] = 600;
    const link = document.querySelector<HTMLAnchorElement>(`[data-testid="sidebar"] a[href*="conversationId=conv-2"]`)!;
    // As a link can carry the org; the address Next draws has none.
    link.setAttribute('href', `${link.getAttribute('href')}&orgId=org-1`);
    const mark = frames.length;
    const clickAt = performance.now() - t0;
    await clickRow('conv-2', 1000);
    expect(window.location.search).not.toContain('orgId');
    expect(frames.slice(mark).some((f) => f.held)).toBe(true);
    expect(beyondHold(mark, clickAt + 500, 'conv-2')).toEqual([]);
    expect(frames.slice(mark).filter((f) => f.mode === 'opening' || f.mode === 'main')).toEqual([]);
    expect(frames.at(-1)!.mode).toBe(`project:${P}`);
  });

  it('a link naming P (not a click in its rail) still waits in the neutral state, the rail on screen or not', { timeout: 20000 }, async () => {
    await open(`projectId=${P}&conversationId=conv-1`, 400);
    world.convMs['conv-2'] = 300;
    const mark = frames.length;
    await go(`projectId=${P}&conversationId=conv-2`, 900);
    expect(frames.slice(mark).some((f) => f.mode === 'opening')).toBe(true);
    expect(frames.slice(mark).filter((f) => f.held)).toEqual([]);
    expect(frames.at(-1)!.mode).toBe(`project:${P}`);
  });
});

describe('a rewrite overtaken by another navigation before Next draws it keeps nothing for a later one', () => {
  const IN_P = `/chat/?projectId=${P}&conversationId=conv-1`;
  beforeEach(() => {
    world.convProject = { 'conv-1': P, 'conv-2': null };
    world.convMs = {};
    world.access = { [P]: 'ok', [Q]: 'ok' };
    world.projMs = {};
    wireWorld();
  });
  const drawnOf = (from: number) =>
    frames
      .slice(from)
      .filter((f) => f.rail || f.name || f.secretChat)
      .map((f) => `${Math.round(f.t)}ms ${f.mode} ${f.search}`);
  /** Next draws a link the person followed while the page's rewrites are held: it never draws those. */
  async function clickOverHeld(search: string, settleMs: number, keepHolding = false) {
    act(() => {
      hold.pending.length = 0;
      hold.on = keepHolding;
      router.push(`/chat/?${search}`);
    });
    await settle(settleMs);
  }
  /** The Inbox's link: it says the address is opened again if it is on screen, then Next navigates. */
  function inboxLink(href: string) {
    act(() => {
      openAgainIfShown(href);
      router.push(href);
    });
  }

  it.each([60, 400, 900])(
    'the chat’s own row clicked again %i ms into the rewrite to its project: the rewrite is made again; removed; the Inbox’s link naming the project asks again, nothing of it shows',
    { timeout: 20000 },
    async (ms) => {
      hold.on = true;
      await open('conversationId=conv-1', ms);
      const held = [...hold.pending];
      await clickOverHeld('conversationId=conv-1', 600);
      const afterClick = { search: window.location.search, mode: frames.at(-1)!.mode };
      world.access[P] = 403;
      net.calls.length = 0;
      const mark = frames.length;
      inboxLink(IN_P);
      await settle(1200);
      expect(drawnOf(mark)).toEqual([]);
      expect(projectReads(P)).toHaveLength(1);
      expect(window.location.search).toBe('?conversationId=conv-1');
      expect(held).toEqual([IN_P]);
      // A member is not left in the plain view: the rewrite overtaken is made again, and drawn.
      expect(afterClick).toEqual({ search: `?projectId=${P}&conversationId=conv-1`, mode: `project:${P}` });
    },
  );

  it('the same click in the same task as the rewrite, before Next draws it', { timeout: 20000 }, async () => {
    hold.on = true;
    hold.onHeld = () => {
      hold.pending.length = 0;
      hold.on = false;
      router.push('/chat/?conversationId=conv-1');
    };
    await open('conversationId=conv-1', 600);
    const afterClick = { search: window.location.search, mode: frames.at(-1)!.mode };
    world.access[P] = 403;
    net.calls.length = 0;
    const mark = frames.length;
    inboxLink(IN_P);
    await settle(1200);
    expect(drawnOf(mark)).toEqual([]);
    expect(projectReads(P)).toHaveLength(1);
    expect(afterClick).toEqual({ search: `?projectId=${P}&conversationId=conv-1`, mode: `project:${P}` });
  });

  it('a pasted link naming the project, pushed while the rewrite made again is still out; removed before it: asked again, nothing of it', { timeout: 20000 }, async () => {
    hold.on = true;
    await open('conversationId=conv-1', 400);
    await clickOverHeld('conversationId=conv-1', 400, true);
    const heldAgain = [...hold.pending];
    world.access[P] = 403;
    net.calls.length = 0;
    const mark = frames.length;
    act(() => {
      hold.pending.length = 0;
      hold.on = false;
      router.push(IN_P);
    });
    await settle(1200);
    expect(drawnOf(mark)).toEqual([]);
    expect(projectReads(P)).toHaveLength(1);
    expect(heldAgain).toEqual([IN_P]);
  });

  it('control: the rewrite drawn as usual; removed; the Inbox’s link naming the project asks again', { timeout: 20000 }, async () => {
    await open('conversationId=conv-1', 600);
    expect(window.location.search).toBe(`?projectId=${P}&conversationId=conv-1`);
    world.access[P] = 403;
    net.calls.length = 0;
    const mark = frames.length;
    inboxLink(IN_P);
    await settle(1200);
    expect(drawnOf(mark)).toEqual([]);
    expect(projectReads(P)).toHaveLength(1);
  });

  it('a member: the rewrite held, then drawn, is the same open (one read)', { timeout: 20000 }, async () => {
    hold.on = true;
    await open('conversationId=conv-1', 400);
    act(() => {
      hold.on = false;
      const last = hold.pending.at(-1);
      hold.pending.length = 0;
      if (last) nav.set(last);
    });
    await settle(600);
    expect(projectReads(P)).toHaveLength(1);
    expect(frames.at(-1)!.mode).toBe(`project:${P}`);
    expect(window.location.search).toBe(`?projectId=${P}&conversationId=conv-1`);
  });
});

describe('a click that navigates nowhere keeps no rail for a later open', () => {
  const IN_P = `/chat/?projectId=${P}&conversationId=conv-1`;
  beforeEach(() => {
    world.convProject = { 'conv-1': P, 'conv-2': P };
    world.convMs = {};
    world.access = { [P]: 'ok', [Q]: 'ok' };
    world.projMs = {};
    wireWorld();
  });
  const drawnOf = (from: number) =>
    frames
      .slice(from)
      .filter((f) => f.rail || f.name || f.secretChat)
      .map((f) => `${Math.round(f.t)}ms ${f.mode} ${f.search}`);
  /** Removed from P, and the next open's answers are slow. */
  function removedNowSlow() {
    world.projMs[P] = 300;
    world.convMs['conv-1'] = 600;
    world.access[P] = 403;
  }

  it('the open chat’s own row in its project’s rail; removed; a notice for it naming the project: nothing of the project', { timeout: 20000 }, async () => {
    await open(`projectId=${P}&conversationId=conv-1`, 700);
    expect(frames.at(-1)!.mode).toBe(`project:${P}`);
    await clickRailRow(P, 'conv-1', 200);
    removedNowSlow();
    const mark = frames.length;
    act(() => {
      openAgainIfShown(`${IN_P}&messageId=m-7`);
      router.push(`${IN_P}&messageId=m-7`);
    });
    await settle(1500);
    expect(drawnOf(mark)).toEqual([]);
  });

  it('the same, then Back to an earlier entry of the chat in the project', { timeout: 20000 }, async () => {
    await open(`projectId=${P}&conversationId=conv-1&messageId=m-1`, 700);
    await go(`projectId=${P}&conversationId=conv-1`, 700);
    expect(frames.at(-1)!.mode).toBe(`project:${P}`);
    await clickRailRow(P, 'conv-1', 200);
    removedNowSlow();
    const mark = frames.length;
    act(() => {
      window.history.replaceState(null, '', `${IN_P}&messageId=m-1`);
      window.dispatchEvent(new PopStateEvent('popstate'));
      nav.set(`${IN_P}&messageId=m-1`);
    });
    await settle(1500);
    expect(drawnOf(mark)).toEqual([]);
  });

  it('a member, the chat opened from a notice (its address names a message): a click on its row is a navigation, the rail kept while it loads, then its view', { timeout: 20000 }, async () => {
    world.lists = { [P]: ['conv-1', 'conv-2'] };
    rows.real = true;
    await open(`projectId=${P}&conversationId=conv-1&messageId=m-1`, 700);
    expect(frames.at(-1)!.mode).toBe(`project:${P}`);
    world.convMs['conv-1'] = 600;
    world.projMs[P] = 300;
    const mark = frames.length;
    const clickAt = performance.now() - t0;
    await clickRow('conv-1', 1200);
    const after = frames.slice(mark);
    // The row's address is not the notice's (no message named): a new open, the rail kept while it waits.
    expect(after.filter((f) => f.t < clickAt + 250 && !f.search.includes('messageId') && (f.messages || !f.held))).toEqual([]);
    expect(after.filter((f) => f.mode === 'main' || f.mode === 'opening')).toEqual([]);
    expect(after.at(-1)!.mode).toBe(`project:${P}`);
  });
});

describe('a click in a project’s rail keeps nothing of the project for a later open', () => {
  const X = 'conv-1';
  const Y = 'conv-2';
  const IN_P = `/chat/?projectId=${P}&conversationId=${X}`;
  beforeEach(() => {
    world.convProject = { [X]: P, [Y]: P };
    world.convMs = {};
    world.access = { [P]: 'ok' };
    world.projMs = {};
    world.lists = { [P]: [X, Y, SECRET_CHAT] };
    wireWorld();
    rows.real = true;
  });
  const drawnOfP = (from: number) =>
    frames
      .slice(from)
      .filter((f) => f.rail || f.name || f.secretChat)
      .map((f) => `${Math.round(f.t)}ms ${f.mode} ${f.search}`);
  function removedNowSlow() {
    world.projMs[P] = 300;
    world.convMs[X] = 600;
    world.access[P] = 403;
  }
  /** P's rail "New chat": the slot is cleared and P's home written with `replaceState` only; Next draws it later. */
  function newChatInRail() {
    act(() => {
      useChatStore.getState().clearActiveSlot();
      window.history.replaceState(null, '', `/chat/?projectId=${P}`);
    });
  }
  async function noticeFor(search: string) {
    act(() => {
      openAgainIfShown(`/chat/?${search}`);
      router.push(`/chat/?${search}`);
    });
    await settle(1500);
  }
  const shownChat = () => {
    const s = useChatStore.getState();
    return s.activeSlotId ? (s.slots[s.activeSlotId]?.convId ?? 'new') : null;
  };

  it('New chat in P’s rail, not drawn yet, then a click on the chat just left: that chat opens again', { timeout: 20000 }, async () => {
    await open(`projectId=${P}&conversationId=${Y}`, 700);
    await clickRow(X, 900);
    newChatInRail();
    await clickRow(X, 300);
    expect(shownChat()).toBe(X);
  });

  it('the same: the chat stays open once Next draws, and another click on its row keeps it', { timeout: 30000 }, async () => {
    await open(`projectId=${P}&conversationId=${Y}`, 700);
    await clickRow(X, 900);
    newChatInRail();
    await clickRow(X, 300);
    await settle(2500);
    await clickRow(X, 900);
    expect({ shown: shownChat(), at: window.location.search }).toEqual({ shown: X, at: `?projectId=${P}&conversationId=${X}` });
  });

  it('the location ahead of the screen (New chat in P’s rail, not drawn yet), a click on the open chat’s row; removed; a notice for it: nothing of P', { timeout: 20000 }, async () => {
    await open(`projectId=${P}&conversationId=${Y}`, 700);
    await clickRow(X, 900);
    newChatInRail();
    await clickRow(X, 200);
    removedNowSlow();
    const mark = frames.length;
    await noticeFor(`projectId=${P}&conversationId=${X}&messageId=m-7`);
    expect(drawnOfP(mark)).toEqual([]);
  });

  it('the same, with Back to an earlier entry of the chat in P instead of the notice', { timeout: 20000 }, async () => {
    await open(`projectId=${P}&conversationId=${X}&messageId=m-1`, 700);
    await go(`projectId=${P}&conversationId=${Y}`, 500);
    await clickRow(X, 900);
    newChatInRail();
    await clickRow(X, 200);
    removedNowSlow();
    const mark = frames.length;
    act(() => {
      window.history.replaceState(null, '', `${IN_P}&messageId=m-1`);
      window.dispatchEvent(new PopStateEvent('popstate'));
      nav.set(`${IN_P}&messageId=m-1`);
    });
    await settle(1500);
    expect(drawnOfP(mark)).toEqual([]);
  });

  it('control: New chat drawn before the notice, no click', { timeout: 20000 }, async () => {
    await open(`projectId=${P}&conversationId=${Y}`, 700);
    await clickRow(X, 900);
    newChatInRail();
    act(() => nav.set(`/chat/?projectId=${P}`));
    await settle(200);
    removedNowSlow();
    const mark = frames.length;
    await noticeFor(`projectId=${P}&conversationId=${X}&messageId=m-7`);
    expect(drawnOfP(mark)).toEqual([]);
  });

  it('a click in P’s rail on its home, overtaken by a notice for the same chat before Next draws it; removed: nothing of P', { timeout: 20000 }, async () => {
    world.convMs[X] = 600;
    await open(`projectId=${P}`, 700);
    expect(frames.at(-1)!.secretChat).toBe(true);
    hold.push = true;
    await clickRow(X, 0);
    expect(nav.params.get('conversationId')).toBeNull();
    world.projMs[P] = 300;
    world.access[P] = 403;
    const mark = frames.length;
    await noticeFor(`projectId=${P}&conversationId=${X}&messageId=m-8`);
    expect(drawnOfP(mark)).toEqual([]);
    expect(window.location.search).toBe(`?conversationId=${X}&messageId=m-8`);
  });

  it('control: the same notice without the click', { timeout: 20000 }, async () => {
    world.convMs[X] = 600;
    await open(`projectId=${P}`, 700);
    world.projMs[P] = 300;
    world.access[P] = 403;
    const mark = frames.length;
    await noticeFor(`projectId=${P}&conversationId=${X}&messageId=m-8`);
    expect(drawnOfP(mark)).toEqual([]);
  });
});

describe('a chat started on P’s home goes on with the home’s open only through the page’s own write of its address', () => {
  beforeEach(() => {
    world.convProject = { 'conv-1': P };
    world.convMs = {};
    world.access = { [P]: 'ok' };
    world.projMs = {};
    wireWorld();
  });
  /** A chat started on P's home: the page writes its address with `replaceState`, which Next has not drawn yet. */
  async function startOnHome(id: string) {
    await open(`projectId=${P}`, 400);
    expect(frames.at(-1)!.name).toBe(true);
    world.convProject[id] = P;
    let slotId = '';
    await act(async () => {
      const st = useChatStore.getState();
      slotId = st.createSlot(null);
      st.updateSlot(slotId, { projectId: P });
      st.setActiveSlot(slotId);
    });
    await act(async () => {
      useChatStore.getState().connectNewConversation(slotId, id, 'Brand new');
      await sleep(20);
    });
    expect(window.location.search).toBe(`?projectId=${P}&conversationId=${id}`);
    expect(nav.params.get('conversationId')).toBeNull();
  }
  const drawnOfP = (from: number) =>
    frames
      .slice(from)
      .filter((f) => f.rail || f.name || f.secretChat)
      .map((f) => `${Math.round(f.t)}ms ${f.mode} ${f.search}`);

  it('removed; the person pushes the new chat’s address (its rail row, a pasted link) before Next draws the page’s write: asked again, nothing of P', { timeout: 20000 }, async () => {
    await startOnHome('conv-new');
    world.access[P] = 403;
    world.projMs[P] = 300;
    net.calls.length = 0;
    const mark = frames.length;
    await go(`projectId=${P}&conversationId=conv-new`, 900);
    expect(drawnOfP(mark)).toEqual([]);
    expect(projectReads(P)).toHaveLength(1);
  });

  it('a push to P’s home (its own link) while the page’s write is out; removed; a link naming P and the new chat: asked again, nothing of P', { timeout: 20000 }, async () => {
    await startOnHome('conv-new');
    await go(`projectId=${P}`, 200);
    world.access[P] = 403;
    world.projMs[P] = 300;
    net.calls.length = 0;
    const mark = frames.length;
    await go(`projectId=${P}&conversationId=conv-new`, 900);
    expect(drawnOfP(mark)).toEqual([]);
    expect(projectReads(P)).toHaveLength(1);
  });

  it('a member: Next drawing the page’s write is the same open, no new read of P', { timeout: 20000 }, async () => {
    await startOnHome('conv-new');
    net.calls.length = 0;
    const mark = frames.length;
    act(() => nav.set(window.location.pathname + window.location.search));
    await settle(300);
    frames.push(snapshot());
    expect(projectReads(P)).toHaveLength(0);
    expect(frames.slice(mark).filter((f) => f.mode !== `project:${P}`).map((f) => f.mode)).toEqual([]);
  });
});

describe('keyboard focus through a rail click', () => {
  beforeEach(() => {
    world.convProject = { 'conv-1': P, 'conv-2': P };
    world.convMs = {};
    world.access = { [P]: 'ok', [Q]: 'ok' };
    world.projMs = {};
    world.lists = { [P]: ['conv-1', 'conv-2', SECRET_CHAT] };
    wireWorld();
    rows.real = true;
  });
  const rowLink = (conv: string) =>
    document.querySelector<HTMLAnchorElement>(`[data-testid="sidebar"] a[href*="conversationId=${conv}"]`);
  /** Enter on a row's link (a link's Enter is its click), the row having keyboard focus. */
  function enterOnRow(conv: string) {
    const link = rowLink(conv);
    if (!link) throw new Error(`no row for ${conv} in the rail`);
    act(() => link.focus());
    expect(document.activeElement).toBe(link);
    act(() => {
      fireEvent.click(link);
    });
  }
  const focusAfter = (from: number) => frames.slice(from).map((f) => `${f.mode} ${f.focus}`);

  it('a member: focus stays on the clicked row while the rail is kept, and there in the project’s view', { timeout: 20000 }, async () => {
    await open(`projectId=${P}&conversationId=conv-1`, 400);
    expect(frames.at(-1)!.mode).toBe(`project:${P}`);
    world.convMs['conv-2'] = 300;
    const mark = frames.length;
    enterOnRow('conv-2');
    await settle(900);
    const after = frames.slice(mark);
    expect(after.some((f) => f.held)).toBe(true);
    expect(after.filter((f) => f.mode === 'opening')).toEqual([]);
    expect(focusAfter(mark).filter((f) => f.endsWith(' body') || f.endsWith(' page'))).toEqual([]);
    expect(after.filter((f) => f.held && f.focus !== 'row:conv-2').map((f) => `${Math.round(f.t)}ms ${f.focus}`)).toEqual([]);
    expect(frames.at(-1)!.mode).toBe(`project:${P}`);
    expect(document.activeElement).toBe(rowLink('conv-2'));
  });

  it('the neutral rail (a link naming the project) is a busy status named as loading, its placeholder rows hidden from assistive technology', { timeout: 20000 }, async () => {
    await open(`projectId=${P}&conversationId=conv-1`, 400);
    world.convMs['conv-2'] = 'hang';
    act(() => rowLink('conv-2')!.focus());
    await go(`projectId=${P}&conversationId=conv-2`, 200);
    expect(frames.at(-1)!.mode).toBe('opening');
    const status = document.querySelector('[data-testid="sidebar"] [role="status"]');
    expect(status).not.toBeNull();
    expect(status!.getAttribute('aria-busy')).toBe('true');
    expect(status!.getAttribute('aria-label')).toBe('Loading…');
    expect(document.activeElement).toBe(status);
    for (const s of document.querySelectorAll('[data-testid="sidebar"] [data-testid="skeleton"]')) {
      expect(s.closest('[aria-hidden="true"]')).not.toBeNull();
    }
  });

  it('removed from the project meanwhile: focus stays in the rail through the kept rail and the plain view', { timeout: 20000 }, async () => {
    await open(`projectId=${P}&conversationId=conv-1`, 400);
    world.access[P] = 403;
    world.projMs[P] = 200;
    const mark = frames.length;
    enterOnRow('conv-2');
    await settle(800);
    expect(frames.slice(mark).some((f) => f.held)).toBe(true);
    expect(frames.slice(mark).filter((f) => f.messages)).toEqual([]);
    expect(focusAfter(mark).filter((f) => f.endsWith(' body') || f.endsWith(' page'))).toEqual([]);
    expect(frames.at(-1)!.mode).toBe('main');
  });

  it('focus moved elsewhere while the rail is kept stays where the person put it', { timeout: 20000 }, async () => {
    await open(`projectId=${P}&conversationId=conv-1`, 400);
    world.convMs['conv-2'] = 400;
    const elsewhere = document.createElement('button');
    document.body.appendChild(elsewhere);
    try {
      enterOnRow('conv-2');
      await settle(100);
      expect(frames.at(-1)!.held).toBe(true);
      act(() => elsewhere.focus());
      await settle(800);
      expect(frames.at(-1)!.mode).toBe(`project:${P}`);
      expect(document.activeElement).toBe(elsewhere);
    } finally {
      elsewhere.remove();
    }
  });

  it('focus that was not in the rail is not moved into it by a link naming the project', { timeout: 20000 }, async () => {
    await open(`projectId=${P}&conversationId=conv-1`, 400);
    act(() => (document.activeElement as HTMLElement | null)?.blur());
    world.convMs['conv-2'] = 300;
    const mark = frames.length;
    await go(`projectId=${P}&conversationId=conv-2`, 900);
    expect(frames.slice(mark).some((f) => f.mode === 'opening')).toBe(true);
    expect(frames.slice(mark).filter((f) => f.focus !== 'body').map((f) => `${f.mode} ${f.focus}`)).toEqual([]);
  });
});

describe('each open is judged only by the answers asked in it', () => {
  beforeEach(() => {
    world.convProject = { 'conv-1': P, 'conv-2': P };
    world.convMs = {};
    world.access = { [P]: 'ok' };
    world.projMs = {};
    wireWorld();
  });
  const ofP = (from: number) =>
    frames
      .slice(from)
      .filter((f) => f.rail || f.name || f.secretChat)
      .map((f) => `${Math.round(f.t)}ms ${f.mode} ${f.search}`);
  /** When each check answered (ms on the frames' clock). */
  let checkAnswers: number[] = [];
  /** The history says where the chat was when it was asked and answers after `historyMs`; a check, after `checkMs`. */
  function slowHistory(historyMs: number, checkMs: number) {
    checkAnswers = [];
    fetchConversation.mockImplementation((id: string, _page?: number, _limit?: number, opts?: { quiet?: boolean }) => {
      const asked = chatDetail(id);
      return later(opts?.quiet ? checkMs : historyMs, () => {
        if (opts?.quiet) checkAnswers.push(performance.now() - t0);
        return asked;
      });
    });
  }

  it('a history asked in one open answers in the next, the chat moved out of P meanwhile: nothing of P, the address not rewritten', { timeout: 20000 }, async () => {
    slowHistory(600, 0);
    await open(`projectId=${P}&conversationId=conv-1`, 100);
    // Another tab moves the chat out of P; then a bare link to it is a new open, and the history lands in it.
    world.convProject['conv-1'] = null;
    net.calls.length = 0;
    const mark = frames.length;
    await go('conversationId=conv-1', 1500);
    expect(ofP(mark)).toEqual([]);
    expect(window.location.search).toBe('?conversationId=conv-1');
    // The new open asked for itself.
    expect(conversationReads('conv-1')).toHaveLength(1);
    expect(checkAnswers).toHaveLength(1);
  });

  it('a history asked in one open answers in the next, the chat still in P: nothing of P before the next open’s own check', { timeout: 20000 }, async () => {
    slowHistory(600, 400);
    await open(`projectId=${P}&conversationId=conv-1`, 100);
    net.calls.length = 0;
    const mark = frames.length;
    await go(`conversationId=conv-1&projectId=${P}&messageId=m-7`, 1600);
    // The history landed in this open; only the check asked in it (one, answering 400 ms later) says where the chat is.
    expect(checkAnswers).toHaveLength(1);
    expect(frames.slice(mark).filter((f) => f.rail && f.t < checkAnswers[0]).map((f) => `${Math.round(f.t)}ms ${f.mode}`)).toEqual([]);
    expect(frames.at(-1)!.mode).toBe(`project:${P}`);
  });

  it('an open after one whose wait ran out waits again: neutral, never the plain view, then the project’s view', { timeout: 20000 }, async () => {
    world.convMs['conv-1'] = 'hang';
    await open(`projectId=${P}&conversationId=conv-1`, PROJECT_VIEW_WAIT_MS + 300);
    expect(frames.at(-1)!.mode).toBe('main');
    world.convMs['conv-2'] = 400;
    const mark = frames.length;
    await go(`projectId=${P}&conversationId=conv-2`, 900);
    const after = frames.slice(mark);
    expect(after.filter((f) => f.mode !== 'opening' && f.mode !== `project:${P}`).map((f) => `${Math.round(f.t)}ms ${f.mode}`)).toEqual([]);
    expect(after.some((f) => f.mode === 'opening')).toBe(true);
    expect(frames.at(-1)!.mode).toBe(`project:${P}`);
  });

  it('a history refused (a failure that does not pass) while the check hangs: the plain view at once, not after the wait', { timeout: 20000 }, async () => {
    fetchConversation.mockImplementation((_id: string, _page?: number, _limit?: number, opts?: { quiet?: boolean }) =>
      opts?.quiet ? new Promise(() => {}) : later(50, () => { throw httpFailure(404); }),
    );
    await open(`projectId=${P}&conversationId=conv-1`, 900);
    expect(frames.filter((f) => f.mode === 'opening' && f.t > 600).map((f) => `${Math.round(f.t)}ms`)).toEqual([]);
    expect(frames.at(-1)!.mode).toBe('main');
    expect(ofP(0)).toEqual([]);
  });
});

// ── 9. The open chat deleted or archived from its project's rail ──
describe('the open chat deleted or archived from its project’s rail', () => {
  const OWN = 'conv-own';
  const TITLE = 'Draft notes';
  const server = { gone: false };
  beforeEach(() => {
    server.gone = false;
    fetchConversation.mockImplementation((id: string) =>
      later(0, () => {
        if (server.gone) throw httpFailure(404);
        const d = detail(P);
        return {
          ...d,
          conversation: { ...d.conversation, id, title: TITLE, initiator: who.id, isShared: false, access: { isOwner: true, accessLevel: 'owner' } },
        };
      }),
    );
    getProject.mockImplementation((id: string) => later(0, () => ({ ...PROJECT, _id: id, id })));
    listProjectConversations.mockImplementation((_id: string, params?: { section?: string }) =>
      later(0, () => {
        const mine =
          params?.section === 'own' && !server.gone
            ? [{ _id: OWN, title: TITLE, sessionType: 'chat', userId: who.id, initiator: who.id, isShared: false, isArchived: false, status: 'complete', lastActivityAt: Date.now(), createdAt: 'x', updatedAt: 'x' }]
            : [];
        return { conversations: mine, pagination: { ...PAGINATION, totalCount: mine.length } };
      }),
    );
    const takeAway = () => later(20, () => {
      server.gone = true;
    });
    deleteConversation.mockImplementation(takeAway);
    archiveConversation.mockImplementation(takeAway);
    rows.real = true;
  });

  /** Next draws the address the row's `router.replace` wrote. */
  function drawHeld() {
    act(() => {
      hold.on = false;
      const last = hold.pending.at(-1);
      hold.pending.length = 0;
      if (last) nav.set(last);
    });
  }

  /** The person picks `item` in the open chat's row menu (and, for Delete, confirms it). */
  async function choose(item: 'Delete' | 'Archive') {
    const link = document.querySelector<HTMLAnchorElement>(`[data-testid="sidebar"] a[href*="conversationId=${OWN}"]`);
    if (!link) throw new Error('no row for the open chat in the rail');
    const rowEl = link.parentElement as HTMLElement;
    fireEvent.mouseEnter(rowEl);
    const trigger = within(rowEl).getByRole('button', { name: `Actions for ${TITLE}` });
    await act(async () => {
      trigger.focus();
      trigger.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
    });
    await act(async () => {
      fireEvent.click(within(document.body).getByRole('menuitem', { name: item }));
    });
    if (item === 'Delete') {
      const dialog = within(document.body).getByRole('dialog');
      fireEvent.change(within(dialog).getByRole('textbox'), { target: { value: 'DELETE' } });
      await act(async () => {
        fireEvent.click(within(dialog).getByRole('button', { name: 'Delete' }));
      });
    }
  }

  it.each(['Delete', 'Archive'] as const)(
    '%s, drawn by Next after the chat left the store (as in the browser): the chat is not opened again; the project’s home',
    { timeout: 20000 },
    async (item) => {
      await open(`projectId=${P}&conversationId=${OWN}`, 300);
      expect(frames.at(-1)!.mode).toBe(`project:${P}`);
      expect(frames.at(-1)!.messages).toBe(true);
      net.calls.length = 0;
      toasts.length = 0;
      const railBefore = railElement();
      const mark = frames.length;
      // Next draws the row's `router.replace` in a transition, after the store's change has drawn.
      hold.on = true;
      await choose(item);
      await settle(150);
      // The draw is still held: the chat has left the store and the address still names it.
      expect(nav.params.get('conversationId')).toBe(OWN);
      expect(useChatStore.getState().activeSlotId).toBeNull();
      drawHeld();
      await settle(300);
      expect(frames.slice(mark).filter((f) => f.mode !== `project:${P}`).map((f) => `${Math.round(f.t)}ms ${f.mode}`)).toEqual([]);
      expect(railElement()).toBe(railBefore);
      expect(calls(item === 'Delete' ? 'deleteConversation' : 'archiveConversation')).toHaveLength(1);
      // Read again, the chat that just went answers 404, which the app shows as a "Not found" error toast.
      expect(conversationReads(OWN)).toEqual([]);
      expect(toasts.filter((x) => x.kind === 'error')).toEqual([]);
      expect(window.location.search).toBe(`?projectId=${P}`);
      expect(frames.at(-1)!.mode).toBe(`project:${P}`);
    },
  );

  it.each(['Delete', 'Archive'] as const)('%s with the project’s More panel open: the panel stays open', { timeout: 20000 }, async (item) => {
    panel.real = true;
    await open(`projectId=${P}&conversationId=${OWN}`, 300);
    act(() => useChatStore.getState().toggleMoreChatsPanel('your', P));
    await settle(150);
    expect(document.querySelector('[data-testid="more-panel"]')).not.toBeNull();
    hold.on = true;
    await choose(item);
    await settle(150);
    expect(document.querySelector('[data-testid="more-panel"]')).not.toBeNull();
    drawHeld();
    await settle(300);
    expect(window.location.search).toBe(`?projectId=${P}`);
    expect(useChatStore.getState().isMoreChatsPanelOpen).toBe(true);
    expect(document.querySelector('[data-testid="more-panel"]')).not.toBeNull();
  });
});

// ── 10. New chat or the + pressed in a project's rail while a chat of the project is open ──
describe('a new chat started from a project’s rail while one of its chats is open, before Next draws the new address', () => {
  beforeEach(() => {
    world.convProject = { 'conv-1': P };
    world.convMs = {};
    world.access = { [P]: 'ok' };
    world.projMs = {};
    world.lists = { [P]: ['conv-1'] };
    wireWorld();
    rows.real = true;
  });

  /** Every chat that becomes the open one from here on (`null` for none). */
  function openChats() {
    const seen: (string | null)[] = [];
    const stop = useChatStore.subscribe((s, prev) => {
      if (s.activeSlotId !== prev.activeSlotId) seen.push(s.activeSlotId ? (s.slots[s.activeSlotId]?.convId ?? 'new') : null);
    });
    return { seen, stop };
  }
  const press = (name: string) => {
    const list = document.querySelector<HTMLElement>('[data-chat-rail-list]')!;
    const el = name === 'New chat' ? within(list).getAllByText(name)[0] : within(list).getByRole('button', { name });
    act(() => {
      fireEvent.click(el);
    });
  };
  /** Next draws the address the page wrote with `replaceState`. */
  const draw = () => act(() => nav.set(window.location.pathname + window.location.search));

  it.each([
    ['New chat', 0],
    ['New chat', 60],
    ['New chat only you can see', 60],
    ['New chat only you can see', 400],
  ] as const)('%s, drawn %d ms late: the chat left is not opened again and the rail is kept', { timeout: 20000 }, async (control, lateMs) => {
    await open(`projectId=${P}&conversationId=conv-1`, 400);
    expect(frames.at(-1)!.mode).toBe(`project:${P}`);
    const railBefore = railElement();
    const mark = frames.length;
    net.calls.length = 0;
    const chats = openChats();
    press(control);
    if (lateMs > 0) await settle(lateMs);
    expect(nav.params.get('conversationId')).toBe('conv-1');
    draw();
    await settle(300);
    chats.stop();
    expect(chats.seen).toEqual([null]);
    expect(nav.params.get('conversationId')).toBeNull();
    expect(frames.slice(mark).filter((f) => f.mode !== `project:${P}`).map((f) => `${Math.round(f.t)}ms ${f.mode}`)).toEqual([]);
    expect(railElement()).toBe(railBefore);
    expect(calls('project.listConversations')).toEqual([]);
    expect(conversationReads('conv-1')).toEqual([]);
    expect(useChatStore.getState().onlyMeChatIn).toBe(control === 'New chat' ? null : P);
  });

  it('the project is deleted or left while the draw is still out: the chat left is not opened again', { timeout: 20000 }, async () => {
    await open(`projectId=${P}&conversationId=conv-1`, 400);
    const chats = openChats();
    press('New chat');
    await settle(30);
    await act(async () => {
      writeSwrKey(projectDetailKey(P), null);
    });
    await settle(100);
    // The view changed while the address still named the chat left.
    expect(frames.at(-1)!.mode).toBe('main');
    chats.stop();
    expect(chats.seen).toEqual([null]);
  });
});

// ── 11. A history refused for good, under a link that names a project ──
describe('a link naming a project to a chat that is gone or refused', () => {
  it.each([404, 403])('history answers %s: the chat is read once', { timeout: 20000 }, async (status) => {
    fetchConversation.mockImplementation(() => later(10, () => { throw httpFailure(status); }));
    answerProject('ok', 0);
    await open(`projectId=${P}&conversationId=conv-gone`, 700);
    expect(conversationReads('conv-gone')).toHaveLength(1);
    expect(frames.at(-1)!.mode).toBe('main');
  });
});

// ── 12. A project's More panel while the next chat of it waits for its answers ──
describe('a project’s More panel while another chat of the project is opening', () => {
  beforeEach(() => {
    world.convProject = { 'conv-1': P, 'conv-2': P };
    world.convMs = { 'conv-2': 400 };
    world.access = { [P]: 'ok' };
    world.projMs = {};
    world.lists = { [P]: ['conv-1', 'conv-2'] };
    wireWorld();
    panel.real = true;
  });

  it('is not closed by the neutral wait, and is back with the project’s rail', { timeout: 20000 }, async () => {
    await open(`projectId=${P}&conversationId=conv-1`, 400);
    act(() => useChatStore.getState().toggleMoreChatsPanel('your', P));
    await settle(150);
    const mark = frames.length;
    // Not a rail click: the open waits in the neutral state, where no panel of a project is drawn.
    await go(`projectId=${P}&conversationId=conv-2`, 900);
    expect(frames.slice(mark).some((f) => f.mode === 'opening')).toBe(true);
    expect(frames.at(-1)!.mode).toBe(`project:${P}`);
    expect(useChatStore.getState().isMoreChatsPanelOpen).toBe(true);
    expect(document.querySelector('[data-testid="more-panel"]')).not.toBeNull();
  });
});
