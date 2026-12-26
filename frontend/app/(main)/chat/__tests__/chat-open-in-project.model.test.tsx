/**
 * A model-based test of the rule behind "a project chat opens in its project": a project's name, its rail (other
 * chats' titles), the composer scoped to it, or an address rewritten to it, appear only when answers asked after the
 * latest navigation to this chat or project home say so. For a chat: the project's detail says this person can open
 * it AND the chat's history or a check (or a move or start made here) says the chat is in it. For a home: the detail.
 *
 * Seeded random sequences drive the real chat page and the real sidebar root (the entry-points harness) through links,
 * notices, rail clicks, Back and Forward, the new-chat view, an agent's home, another page and back, project homes,
 * chats started on a home, moves, people added and removed, and answers that are fast, slow, refused, failing or
 * hanging. Every DOM commit and every address write is judged against a reference model built only from what the app
 * asked and was told (the request log), never from the app's own state. A few steps also check the other way: right
 * after a navigation, with fast, definite answers, the chat ends up in its project's view for a member, and plain for
 * anyone else. Only a navigation asks again: an open keeps what it was told (a yes, a refusal, a read still out)
 * until the next one, as when the person is removed while the chat stays on screen.
 *
 * No exception: a click in a project's rail carries nothing into the open it leads to, even when that rail showed for
 * an open that was told yes. Rail clicks go through the real row (its own click handler, then Next's push).
 *
 * A link to exactly the address already on screen is not a navigation: Next draws nothing again (it only replaces
 * the history entry). A notice for the chat on screen (`openAgainIfShown`) and Back or Forward are.
 *
 * Half of the bare links go to the chat on screen (its row in a list, the Inbox, a pasted link), and half of the links
 * naming a project name one the chat is not in (a stale link): the shapes where an open rewrites its own address.
 *
 * A second seeded stream (it leaves the first one's draws as they were) sometimes holds the page's own address writes
 * before Next draws them (the location changes at once, the draw waits, as in a browser), then lets Next draw them or
 * has the person click the chat's row for the address Next shows while they are out (Next draws nothing new for it,
 * so it is no navigation, and the held writes are never drawn). It also clicks the open chat's own row in its
 * project's rail, which navigates nowhere (also while the page's writes are out), and pushes a link to a held write's
 * own address.
 *
 * A third seeded stream clicks the open chat's own row while "New chat" in its project's rail has written that
 * project's home and Next has not drawn it, and lets a notice or Back overtake a rail click Next has not drawn yet.
 *
 * Seeds: CHAT_OPEN_MODEL_SEEDS (default 5), CHAT_OPEN_MODEL_STEPS (default 200), CHAT_OPEN_MODEL_SEED_BASE (default 1).
 * CHAT_OPEN_MODEL_TIMEOUT_MS: each seed's time limit (default the larger of 120 s and 1 s per step).
 * Waits run in 15 ms acts, so a state a timer or an answer sets is judged as the frame it is in a browser.
 * CHAT_OPEN_MODEL_STATS=<file> appends each seed's counts (frames, writes, navigations, reads, the second stream's
 * actions) as a JSON line.
 * A failure prints the seed, the step and the last actions, so `CHAT_OPEN_MODEL_SEED_BASE=<seed> CHAT_OPEN_MODEL_SEEDS=1`
 * replays it (timings are real, so a replay follows the same actions but not always the same interleaving).
 */
import React from 'react';
import { appendFileSync } from 'node:fs';
import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import { render, cleanup, act, fireEvent } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';

import '@/lib/__tests__/test-i18n';
import type { ConversationMessage } from '../types';

// ── An emulated Next router over a real history: pushState/replaceState are seen as Next sees them ──
const nav = vi.hoisted(() => {
  let params = new URLSearchParams();
  let pathname = '/chat/';
  const subs = new Set<() => void>();
  return {
    get params() {
      return params;
    },
    get pathname() {
      return pathname;
    },
    /** Next's view of the address after a write or a pop: readers draw again only when it changed. */
    sync(href: string) {
      const url = new URL(href, 'http://app.invalid');
      if (url.pathname === pathname && url.searchParams.toString() === params.toString()) return;
      pathname = url.pathname;
      params = url.searchParams;
      subs.forEach((f) => f());
    },
    subscribe(f: () => void) {
      subs.add(f);
      return () => {
        subs.delete(f);
      };
    },
  };
});
const router = vi.hoisted(() => ({
  push: (href: string) => window.history.pushState(null, '', href),
  replace: (href: string) => window.history.replaceState(null, '', href),
  prefetch: () => {},
  back: () => {},
  forward: () => {},
  refresh: () => {},
}));
vi.mock('next/navigation', async () => {
  const { useSyncExternalStore } = await import('react');
  return {
    useSearchParams: () => useSyncExternalStore(nav.subscribe, () => nav.params),
    usePathname: () => useSyncExternalStore(nav.subscribe, () => nav.pathname),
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

const fetchConversations = vi.fn();
const fetchConversation = vi.fn();
vi.mock('@/chat/api', () => ({
  ChatApi: {
    fetchConversations: (...args: unknown[]) => fetchConversations(...args),
    fetchConversation: (...args: unknown[]) => fetchConversation(...args),
  },
}));
const getAgent = vi.fn();
vi.mock('@/app/(main)/agents/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/app/(main)/agents/api')>()),
  AgentsApi: {
    getAgent: (...args: unknown[]) => getAgent(...args),
    fetchAgentConversation: () => new Promise(() => {}),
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
    get: (...args: unknown[]) => getProject(...args),
    listConversations: (...args: unknown[]) => listProjectConversations(...args),
  },
}));
// The project the composer's sources are scoped to now (the latest render's).
const scope = vi.hoisted(() => ({ now: null as string | null }));
vi.mock('@/chat/hooks/use-project-scope-hydration', () => ({
  useProjectScopeHydration: (project: { _id: string } | null) => {
    scope.now = project?._id ?? null;
  },
}));
vi.mock('@/chat/hooks/use-hydrate-unread-conversations', () => ({ useHydrateUnreadConversations: () => {} }));
vi.mock('@/lib/store/toast-store', () => {
  const rec = () => () => {};
  return {
    toast: { error: rec(), info: rec(), success: rec(), loading: rec(), warning: rec() },
    useToastStore: { getState: () => ({ toasts: [] }) },
  };
});

vi.mock('@/app/components/sidebar', async (importActual) => ({
  ...(await importActual<typeof import('@/app/components/sidebar')>()),
  SidebarBase: ({ children, header, contentKey }: { children: React.ReactNode; header?: React.ReactNode; contentKey?: string }) => (
    <nav data-testid="sidebar" data-key={contentKey ?? ''}>
      {header}
      {children}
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
vi.mock('@/app/(main)/chat/sidebar/more-chats-sidebar', () => ({ MoreChatsSidebar: () => null }));
vi.mock('@/app/(main)/chat/sidebar/agent-scoped-chat-sidebar', () => ({ AgentScopedChatSidebar: () => <div data-testid="agent-list" /> }));
vi.mock('@/app/(main)/chat/sidebar/agent-more-chats-sidebar', () => ({ AgentMoreChatsSidebar: () => null }));
vi.mock('@/app/(main)/chat/sidebar/use-sidebar-conversations', () => ({ useSidebarConversations: () => {} }));
const who = vi.hoisted(() => ({ id: 'user-0', n: 0 }));
vi.mock('@/chat/utils/current-user-id', () => ({ getCurrentUserId: () => who.id }));
vi.mock('@/lib/harness-jobs/use-seen-marks', () => ({ useOpenChatSeenMark: () => {} }));
vi.mock('@/lib/store/mobile-sidebar-store', () => ({
  useMobileSidebarStore: (selector: (s: { close: () => void; isOpen: boolean }) => unknown) => selector({ close: () => {}, isOpen: false }),
}));
// Next's Link: the element's own click handler, then a push of its href, unless Next is still fetching it (`linkHold`).
const linkHold = vi.hoisted(() => ({ on: false }));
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
            if (linkHold.on) return;
            router.push(href.replace(/^\/chat\?/, '/chat/?'));
          }}
        >
          {children}
        </a>
      );
    },
  );
  return { ...real, Link };
});
vi.mock('@/app/(main)/chat/sidebar/chat-section-element', () => ({
  ChatSectionElement: ({ conversation, isActive }: { conversation: { title: string }; isActive: boolean }) => (
    <a href="#" aria-current={isActive ? 'page' : undefined}>
      {conversation.title}
    </a>
  ),
  ChatItemSkeleton: () => <span data-testid="skeleton" />,
  GeneratingTitleItem: () => null,
}));

import ChatPage from '../page';
import ChatSidebar from '../sidebar/index';
import { useChatStore } from '../store';
import { PROJECT_VIEW_WAIT_MS } from '../hooks/use-open-in-project';
import * as projectDetailModule from '../hooks/use-project-detail';
import { currentOpen } from '../chat-open';
import { useUserStore } from '@/lib/store/user-store';
import { usePendingChatStore } from '@/lib/store/pending-chat-store';
import { useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import { useServicesHealthStore } from '@/lib/store/services-health-store';
import { clearSessionCache } from '@/lib/api/session-cache';
import { AxiosError, AxiosHeaders } from 'axios';
import { processError } from '@/lib/api/api-error';

// The real row of a chat list (the rail's rows above are stand-ins): a rail click is its click.
const { ChatSectionElement: RealRow } = await vi.importActual<typeof import('../sidebar/chat-section-element')>('../sidebar/chat-section-element');
/**
 * The row of `conv` in `project`'s rail, drawn outside the act that clicks it (an act inside another flushes only when
 * the outer one ends). Its click runs its own handler, then Next's push (unless `held`: Next is still fetching it).
 */
function realRow(conv: string, project: string) {
  // Kept out of the page: the frames are the page's, and a row's own state on click is not one of them.
  const rowHost = document.createElement('div');
  const view = render(
    <Theme>
      <RealRow conversation={{ id: conv, title: conv, isOwner: true } as never} isActive={false} onClick={() => {}} projectId={project} />
    </Theme>,
    { container: rowHost },
  );
  const link = rowHost.querySelector<HTMLAnchorElement>('a[href*="conversationId="]');
  if (!link) throw new Error(`no row for ${conv}`);
  return {
    click(held = false) {
      linkHold.on = held;
      try {
        fireEvent.click(link);
      } finally {
        linkHold.on = false;
      }
    },
    unmount: () => {
      view.unmount();
    },
  };
}

// ── The world (the server's truth), changed by the steps ──
const X = 'conv-1';
const Y = 'conv-2';
const W = 'conv-3';
const P = 'p-1';
const Q = 'p-9';
const PROJECTS = [P, Q] as const;
const NAME: Record<string, string> = { [P]: 'Launch plan', [Q]: 'Old home' };
const SECRET: Record<string, string> = { [P]: 'Secret plan chat', [Q]: 'Hidden roadmap chat' };
const TEXT: Record<string, string> = {};
const textOf = (c: string) => (TEXT[c] ??= `ANSWER-OF-${c}-whale`);
type Access = 'ok' | 403 | 404 | 500 | 'hang';
type Latency = number | 'fail' | 'hang';
const world = {
  convProject: {} as Record<string, string | null>,
  convMs: {} as Record<string, Latency>,
  checkMs: {} as Record<string, Latency>,
  access: {} as Record<string, Access>,
  projMs: {} as Record<string, number>,
};
const PAGINATION = { page: 1, limit: 20, totalCount: 2, totalPages: 1, hasNextPage: false, hasPrevPage: false };

function apiMessage(o: Partial<ConversationMessage>): ConversationMessage {
  return {
    _id: 'm', messageType: 'user_query', content: '', contentFormat: 'MARKDOWN', citations: [], followUpQuestions: [],
    referenceData: [], modelInfo: { modelKey: 'k', modelName: 'gpt-x', modelProvider: 'openai', chatMode: 'standard' },
    createdAt: '2026-09-01T10:00:00.000Z', updatedAt: '2026-09-01T10:00:00.000Z', feedback: [], ...o,
  } as ConversationMessage;
}
function detailOf(id: string, projectId: string | null) {
  const msgs = [
    apiMessage({ _id: `${id}-u`, messageType: 'user_query', content: `question in ${id}` }),
    apiMessage({ _id: `${id}-b`, messageType: 'bot_response', content: textOf(id) }),
  ];
  return {
    conversation: {
      id, title: id, initiator: 'u', messages: msgs, status: 'complete', isShared: true, sharedWith: [],
      access: { isOwner: false, accessLevel: 'read' }, ...(projectId ? { projectId } : {}),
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
const now = () => performance.now();

// ── What the app asked and was told (the model's only input about answers) ──
interface ProjectAsk { id: string; tReq: number; tAns?: number; res?: 'ok' | 'refused' | 'failed' }
interface ConvAsk { id: string; tReq: number; tAns?: number; res?: string | null | 'failed'; check: boolean }
interface Learnt { t: number; conv: string; project: string | null; how: 'move' | 'start' }
interface Nav { t: number; target: string; how: string; href: string }
interface AddressWrite { t: number; href: string; prev: string; by: 'driver' | 'app' }
const log = {
  projects: [] as ProjectAsk[],
  convs: [] as ConvAsk[],
  learnt: [] as Learnt[],
  navs: [] as Nav[],
  writes: [] as AddressWrite[],
  startedOnHome: new Map<string, number>(),
};

function wireServer() {
  getProject.mockImplementation((id: string) => {
    const ask: ProjectAsk = { id, tReq: now() };
    log.projects.push(ask);
    const access = world.access[id] ?? 403;
    if (access === 'hang') return new Promise(() => {});
    return sleep(world.projMs[id] ?? 0).then(() => {
      ask.tAns = now();
      if (access === 'ok') {
        ask.res = 'ok';
        return { _id: id, id, name: NAME[id], color: '#f00', isArchived: false };
      }
      ask.res = access === 500 ? 'failed' : 'refused';
      throw httpFailure(access);
    });
  });
  listProjectConversations.mockImplementation((id: string) => {
    const access = world.access[id] ?? 403;
    if (access === 'hang') return new Promise(() => {});
    return sleep(world.projMs[id] ?? 0).then(() => {
      if (access !== 'ok') throw httpFailure(access === 500 ? 500 : access);
      const rows = [`${id}-own`, `${id}-secret`].map((c, i) => ({
        _id: c, title: i ? SECRET[id] : `${id} chat`, sessionType: 'chat', userId: 'u', initiator: 'u', isShared: true,
        isArchived: false, status: 'complete', lastActivityAt: Date.now(), createdAt: 'x', updatedAt: 'x',
      }));
      return { conversations: rows, pagination: { ...PAGINATION, totalCount: rows.length } };
    });
  });
  fetchConversation.mockImplementation((id: string, page?: number, limit?: number) => {
    const check = page === 1 && limit === 1;
    const ask: ConvAsk = { id, tReq: now(), check };
    log.convs.push(ask);
    const ms = (check ? world.checkMs[id] : world.convMs[id]) ?? 0;
    const projectId = world.convProject[id] ?? null;
    if (ms === 'hang') return new Promise(() => {});
    return sleep(ms === 'fail' ? 5 : ms).then(() => {
      ask.tAns = now();
      if (ms === 'fail') {
        ask.res = 'failed';
        throw httpFailure(500);
      }
      ask.res = projectId;
      return detailOf(id, projectId);
    });
  });
}

// ── The model ──
function targetOf(href: string): string {
  const url = new URL(href, 'http://app.invalid');
  if (url.pathname.replace(/\/+$/, '') !== '/chat') return `route:${url.pathname}`;
  const q = url.searchParams;
  if (q.get('conversationId')) return `chat:${q.get('conversationId')}`;
  if (q.get('agentId')) return `agent:${q.get('agentId')}`;
  if (q.get('projectId')) return `home:${q.get('projectId')}`;
  return 'new';
}
const projectOfHref = (href: string) => new URL(href, 'http://app.invalid').searchParams.get('projectId');
function lastNavAt(t: number): Nav | undefined {
  for (let i = log.navs.length - 1; i >= 0; i -= 1) if (log.navs[i].t <= t) return log.navs[i];
  return undefined;
}
/** What the newest project answer asked since `since` and answered by `t` said (failures say nothing). */
function told(project: string, t: number, since: number): 'ok' | 'refused' | undefined {
  let best: ProjectAsk | undefined;
  for (const a of log.projects) {
    if (a.id !== project || a.tReq < since || a.tAns === undefined || a.tAns > t || a.res === 'failed') continue;
    if (!best || a.tReq > best.tReq) best = a;
  }
  return best?.res as 'ok' | 'refused' | undefined;
}
/** Where the chat is, by the newest of: its history or a check asked since `since` and answered by `t`, a move or start made here. */
function where(conv: string, t: number, since: number): string | null | undefined {
  let at = -Infinity;
  let value: string | null | undefined;
  for (const a of log.convs) {
    if (a.id !== conv || a.tReq < since || a.tAns === undefined || a.tAns > t || a.res === 'failed') continue;
    if (a.tReq > at) {
      at = a.tReq;
      value = a.res as string | null;
    }
  }
  for (const l of log.learnt) {
    if (l.conv !== conv || l.t < since || l.t > t) continue;
    if (l.t > at) {
      at = l.t;
      value = l.project;
    }
  }
  return value;
}
type Kind = 'rail' | 'name' | 'secret' | 'scope' | 'msgs' | 'rewrite';
/** Whether the model allows `kind` of `project` at time `t` on the address `href`. */
function allowed(project: string, kind: Kind, t: number, href: string): boolean {
  const open = lastNavAt(t);
  if (!open) return false;
  const target = targetOf(href);
  if (target === `home:${project}` && open.target === target) return told(project, t, open.t) === 'ok';
  if (!target.startsWith('chat:')) return false;
  const conv = target.slice('chat:'.length);
  const yes = told(project, t, open.t) === 'ok';
  const loc = where(conv, t, open.t);
  return yes && loc === project;
}

// ── The page and its watch ──
interface Frame { t: number; href: string; mode: string; names: string[]; secrets: string[]; scope: string | null; msgs: boolean }
let frames: Frame[] = [];
let observer: MutationObserver | null = null;
function snapshot(): Frame {
  const text = (document.body.textContent ?? '') + ' ' + document.title;
  const side = document.querySelector('[data-testid="sidebar"]');
  // What Next draws: a held write of the page has changed the location only.
  const href = drawnHref();
  const target = targetOf(href);
  const conv = target.startsWith('chat:') ? target.slice('chat:'.length) : null;
  return {
    t: now(),
    href,
    mode: side?.getAttribute('data-key') ?? '(none)',
    names: PROJECTS.filter((p) => text.includes(NAME[p])),
    secrets: PROJECTS.filter((p) => text.includes(SECRET[p])),
    // The composer (and its scope) is the chat page's: another page has none.
    scope: target.startsWith('route:') ? null : scope.now,
    msgs: conv !== null && text.includes(textOf(conv)),
  };
}
function violations(f: Frame): string[] {
  const out: string[] = [];
  const target = targetOf(f.href);
  for (const p of PROJECTS) {
    const kinds: Kind[] = [];
    if (f.mode === `project:${p}` && target !== `home:${p}`) kinds.push('rail');
    if (f.mode === `project:${p}` && f.msgs) kinds.push('msgs');
    if (f.names.includes(p)) kinds.push('name');
    if (f.secrets.includes(p)) kinds.push('secret');
    if (f.scope === p) kinds.push('scope');
    for (const k of kinds) if (!allowed(p, k, f.t, f.href)) out.push(`${k} of ${p}`);
  }
  return out;
}

const origPush = window.history.pushState.bind(window.history);
const origReplace = window.history.replaceState.bind(window.history);
const hist = {
  entries: ['/chat/'],
  index: 0,
  by: 'app' as 'driver' | 'app',
  how: '',
  /**
   * While on, the page's own address writes change the location only; Next draws the last one later (`held`). It
   * stays on through the person's navigations until a write was held, and ends when those are drawn or dropped.
   */
  holding: false,
  held: [] as string[],
};
/** The address Next draws (what the page shows), which a held write has not reached yet. */
const drawnHref = () => `${nav.pathname}${nav.params.toString() ? `?${nav.params.toString()}` : ''}`;
/**
 * Records a write (`log.writes`, judged as it is made) and whether it is a navigation (`log.navs`): a held write of the
 * page is one only when Next draws it (`record` false then, as it was recorded when made).
 */
function noteWrite(href: string, prev: string, by: 'driver' | 'app' = hist.by, record = true, shown = prev) {
  if (record) log.writes.push({ t: now(), href, prev, by });
  const from = targetOf(prev);
  const to = targetOf(href);
  if (by === 'driver') {
    // A link to exactly the address on screen (the one Next draws, `shown`; a held write has changed only the location)
    // draws nothing again in Next (as when the person was removed while the chat stayed open); only a notice for it
    // (`openAgainIfShown`) and Back or Forward open it again.
    if (href === shown && hist.how !== 'again' && hist.how !== 'back' && hist.how !== 'forward') return;
    // The chat's row for the address Next shows, clicked while the page's own writes are out: Next draws nothing new.
    if (hist.how === 'row again') return;
    log.navs.push({ t: now(), target: to, how: hist.how, href });
    return;
  }
  const sameAddress = from === to && projectOfHref(prev) === projectOfHref(href) && new URL(href, 'http://a').searchParams.get('messageId') === new URL(prev, 'http://a').searchParams.get('messageId');
  if (sameAddress) return;
  if (from === to) return; // the app's own rewrite of the chat's project: judged, not an open
  const started = to.startsWith('chat:') ? log.startedOnHome.get(to.slice('chat:'.length)) : undefined;
  const open = log.navs.at(-1);
  if (started !== undefined && open && log.navs.length - 1 === started && from === open.target) {
    log.navs[log.navs.length - 1] = { ...open, target: to };
    return;
  }
  log.navs.push({ t: now(), target: to, how: 'app', href });
}
/** A navigation drawn by Next: the page's writes still held are never drawn. */
function dropHeld() {
  if (!hist.held.length) return;
  hist.holding = false;
  hist.held = [];
}
window.history.pushState = (state: unknown, unused: string, url?: string | URL | null) => {
  const prev = `${window.location.pathname}${window.location.search}`;
  const shown = hist.held.length ? drawnHref() : prev;
  origPush(state, unused, url);
  const href = `${window.location.pathname}${window.location.search}`;
  hist.entries = [...hist.entries.slice(0, hist.index + 1), href];
  hist.index += 1;
  noteWrite(href, prev, hist.by, true, shown);
  dropHeld();
  nav.sync(href);
};
window.history.replaceState = (state: unknown, unused: string, url?: string | URL | null) => {
  const prev = `${window.location.pathname}${window.location.search}`;
  origReplace(state, unused, url);
  const href = `${window.location.pathname}${window.location.search}`;
  hist.entries[hist.index] = href;
  if (hist.by === 'app' && hist.holding) {
    log.writes.push({ t: now(), href, prev, by: 'app' });
    hist.held.push(href);
    return;
  }
  noteWrite(href, prev);
  nav.sync(href);
};
/** Next draws the last of the page's held writes. */
function drawHeld() {
  const last = hist.held.at(-1);
  dropHeld();
  if (!last) return;
  noteWrite(last, drawnHref(), 'app', false);
  nav.sync(last);
}
function stopHolding() {
  hist.holding = false;
  hist.held = [];
}

function App() {
  const pathname = React.useSyncExternalStore(nav.subscribe, () => nav.pathname);
  return (
    <Theme>
      <ChatSidebar />
      {pathname.replace(/\/+$/, '') === '/chat' ? <ChatPage /> : <div>Artifacts page</div>}
    </Theme>
  );
}

// ── Seeded choices ──
function rng(seed: number) {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

afterEach(() => {
  observer?.disconnect();
  cleanup();
});
beforeEach(() => {
  vi.clearAllMocks();
  clearSessionCache();
  useChatStore.getState().reset();
  usePendingChatStore.setState({ pending: null });
  useFeatureFlagsStore.setState({ flags: { ENABLE_PROJECTS: true }, continuePrivately: false } as Partial<ReturnType<typeof useFeatureFlagsStore.getState>>);
  useServicesHealthStore.setState({ apiServerReachable: true });
  who.n += 1;
  who.id = `user-${who.n}`;
  useUserStore.setState({ profile: { userId: who.id } } as never);
  fetchConversations.mockResolvedValue({ conversations: [], pagination: PAGINATION });
  getAgent.mockResolvedValue({ agent: { _key: 'agent-a', name: 'Agent A', toolsets: [] }, toolFullNames: [] });
  scope.now = null;
});

const SEEDS = Number(process.env.CHAT_OPEN_MODEL_SEEDS ?? 5);
const STEPS = Number(process.env.CHAT_OPEN_MODEL_STEPS ?? 200);
const BASE = Number(process.env.CHAT_OPEN_MODEL_SEED_BASE ?? 1);
/** CHAT_OPEN_MODEL_COLLECT=1: record every wrong open and go on (to survey an older build), and fail at the end. */
const COLLECT = process.env.CHAT_OPEN_MODEL_COLLECT === '1';
/** CHAT_OPEN_MODEL_TIMEOUT_MS: each seed's time limit (a stricter or longer run needs more than the default). */
const TIMEOUT_MS = Number(process.env.CHAT_OPEN_MODEL_TIMEOUT_MS ?? 0) || Math.max(120000, STEPS * 1000);
/** How long each act of `settle` lasts. */
const SLICE_MS = 15;
const collected: { seed: number; open: number; what: string; path: string }[] = [];

async function runSeed(seed: number) {
  const r = rng(seed);
  // The second stream (see the header): its draws leave the first stream's as they were.
  const rnd2 = rng(seed ^ 0x5bd1e995);
  // The third stream (see the header): its draws leave the first two streams' as they were.
  const rnd3 = rng(seed ^ 0x27d4eb2f);
  const pick = <T,>(xs: readonly T[]): T => xs[Math.floor(r() * xs.length)];
  const chance = (p: number) => r() < p;
  const fast = () => pick([0, 0, 5, 15, 30]);
  world.convProject = { [X]: P, [Y]: Q, [W]: null };
  world.convMs = {};
  world.checkMs = {};
  world.access = { [P]: 'ok', [Q]: 'ok' };
  world.projMs = {};
  log.projects = [];
  log.convs = [];
  log.learnt = [];
  log.navs = [];
  log.writes = [];
  log.startedOnHome = new Map();
  frames = [];
  const chats = [X, Y, W];
  let newChats = 0;
  let notices = 0;
  const actions: string[] = [];
  const judged = { frames: 0, writes: 0 };
  const second = { held: 0, drawn: 0, rowAgain: 0, ownRow: 0 };
  const third = { newChatOwnRow: 0, overtakenClick: 0 };

  const fail = (what: string, detail: unknown): never => {
    const open = lastNavAt(now());
    if (COLLECT) {
      // One per open: the kind of fault and the navigations that led to it.
      const at = open ? log.navs.indexOf(open) : -1;
      if (!collected.some((c) => c.seed === seed && c.open === at)) {
        collected.push({ seed, open: at, what: what.replace(/ of p-\d+/g, ''), path: log.navs.slice(Math.max(0, at - 3), at + 1).map((n) => n.how).join(' > ') });
      }
      return undefined as never;
    }
    const recent = (xs: { tReq?: number; t?: number }[]) => xs.slice(-8).map((x) => JSON.stringify(x));
    throw new Error(
      [
        `seed ${seed}, step ${actions.length}: ${what}`,
        `detail: ${JSON.stringify(detail)}`,
        `open: ${JSON.stringify(open)}`,
        `last actions:\n  ${actions.slice(-25).join('\n  ')}`,
        `project answers:\n  ${recent(log.projects).join('\n  ')}`,
        `chat answers:\n  ${recent(log.convs).join('\n  ')}`,
        `world: ${JSON.stringify(world)}`,
        `app: ${JSON.stringify({
          open: currentOpen(),
          slot: (() => {
            const st = useChatStore.getState();
            const slot = st.activeSlotId ? st.slots[st.activeSlotId] : undefined;
            return slot && { convId: slot.convId, projectId: slot.projectId, at: slot.conversationProjectId, in: (slot as { conversationProjectOpen?: number }).conversationProjectOpen, init: slot.isInitialized, failed: Boolean(slot.failedLoad) };
          })(),
        })}`,
        `writes: ${JSON.stringify(log.writes.slice(-6))}`,
      ].join('\n'),
    );
  };
  const judge = () => {
    for (; judged.frames < frames.length; judged.frames += 1) {
      const f = frames[judged.frames];
      const v = violations(f);
      if (v.length) fail(`wrong frame: ${v.join(', ')}`, f);
    }
    for (; judged.writes < log.writes.length; judged.writes += 1) {
      const w = log.writes[judged.writes];
      const p = projectOfHref(w.href);
      if (w.by !== 'app' || !p || p === projectOfHref(w.prev) || targetOf(w.href) !== targetOf(w.prev)) continue;
      if (!allowed(p, 'rewrite', w.t, w.href)) fail(`address rewritten to ${p}`, w);
    }
  };
  // In short acts, as a browser draws: a state set by a timer or an answer is judged as a frame of its own, where one
  // long act would hold it until its end.
  const settle = async (ms: number) => {
    const end = performance.now() + ms;
    do {
      await act(async () => {
        await sleep(Math.max(0, Math.min(SLICE_MS, end - performance.now())));
      });
      frames.push(snapshot());
      judge();
    } while (performance.now() < end);
  };
  const driver = async (how: string, run: () => void) => {
    await act(async () => {
      hist.by = 'driver';
      hist.how = how;
      try {
        run();
      } finally {
        hist.by = 'app';
      }
    });
    frames.push(snapshot());
    judge();
  };
  const go = (how: string, search: string) => driver(how, () => router.push(search ? `/chat/?${search}` : '/chat/'));
  /** The person clicks the real row of `conv` in `project`'s rail (`held`: Next has not drawn it yet). */
  const clickRealRow = async (how: string, conv: string, project: string, held = false) => {
    const row = realRow(conv, project);
    try {
      await driver(how, () => row.click(held));
    } finally {
      act(() => row.unmount());
    }
  };
  const current = () => frames.at(-1)!;
  const currentTarget = () => targetOf(`${window.location.pathname}${window.location.search}`);

  /** With fast, definite answers, the chat (or home) ends in the view the truth gives. */
  const live = async () => {
    // Next draws what it holds within a moment, and the writes this check waits for are not held.
    await act(async () => {
      drawHeld();
      stopHolding();
    });
    const target = currentTarget();
    const calm = (p: string | null | undefined) => !p || ((world.access[p] === 'ok' || world.access[p] === 403 || world.access[p] === 404) && (world.projMs[p] ?? 0) <= 30);
    if (target.startsWith('chat:')) {
      const c = target.slice('chat:'.length);
      const t = world.convProject[c] ?? null;
      const a = projectOfHref(window.location.search);
      const quick = (l: Latency | undefined) => typeof (l ?? 0) === 'number' && (l as number ?? 0) <= 30;
      const found = useChatStore.getState().getSlotByConvId(c, { forAgentId: null });
      const slot = found ? useChatStore.getState().slots[found.slotId] : undefined;
      if (!calm(t) || !calm(a) || !quick(world.convMs[c]) || !quick(world.checkMs[c]) || slot?.failedLoad || slot?.isTemp) return;
      await settle(250);
      const expectProject = t && world.access[t] === 'ok' ? t : null;
      const f = current();
      // Accepted under-admit: a bare reopen of a chat this page already holds as in no project asks nothing, so a
      // move into a project made elsewhere shows on its next load or notice, not here.
      const navT = log.navs.at(-1)?.t ?? 0;
      const held = slot && !slot.conversationProjectId;
      if (expectProject && !a && held && !log.convs.some((r) => r.id === c && r.tReq >= navT) && !f.mode.startsWith('project:')) return;
      if (expectProject ? f.mode !== `project:${expectProject}` || projectOfHref(f.href) !== expectProject : f.mode.startsWith('project:')) {
        fail(`liveness: expected ${expectProject ? `the view of ${expectProject}` : 'the plain view'}`, f);
      }
    } else if (target.startsWith('home:')) {
      const p = target.slice('home:'.length);
      if (!calm(p)) return;
      await settle(250);
      const f = current();
      if ((world.access[p] === 'ok') !== f.names.includes(p)) fail(`liveness: home of ${p}, access ${world.access[p]}`, f);
    }
  };

  // The first open.
  wireServer();
  hist.entries = ['/chat/'];
  hist.index = 0;
  stopHolding();
  // The last seed's address is not this one's: the first open is a navigation even to the same chat.
  origReplace(null, '', '/chat/');
  hist.by = 'driver';
  hist.how = 'start';
  window.history.replaceState(null, '', `/chat/?conversationId=${pick(chats)}`);
  hist.by = 'app';
  frames = [];
  observer = new MutationObserver(() => frames.push(snapshot()));
  observer.observe(document.body, { subtree: true, childList: true, characterData: true, attributes: true });
  render(<App />);
  frames.push(snapshot());
  await settle(60);

  for (let step = 0; step < STEPS; step += 1) {
    const roll = r();
    const navsBefore = log.navs.length;
    const c = pick(chats);
    const p = pick(PROJECTS);
    let navStep = false;
    if (roll < 0.1) {
      const onScreen = targetOf(current().href);
      const bare = onScreen.startsWith('chat:') && chance(0.5) ? onScreen.slice('chat:'.length) : c;
      actions.push(`bare link ${bare}`);
      await go('bare', `conversationId=${bare}`);
      navStep = true;
    } else if (roll < 0.18) {
      const linked = chance(0.5) ? (PROJECTS.find((x) => x !== world.convProject[c]) ?? p) : p;
      actions.push(`named link ${c} in ${linked}`);
      await go('named', `projectId=${linked}&conversationId=${c}`);
      navStep = true;
    } else if (roll < 0.26) {
      const rail = current().mode.startsWith('project:') ? current().mode.slice('project:'.length) : null;
      const open = targetOf(current().href);
      const others = [...chats.filter((x) => `chat:${x}` !== open)];
      if (rail && others.length) {
        const to = pick(others);
        actions.push(`rail click ${to} in ${rail}`);
        await clickRealRow('click', to, rail);
        navStep = true;
      } else {
        actions.push(`project home ${p}`);
        await go('home', `projectId=${p}`);
        navStep = true;
      }
    } else if (roll < 0.33) {
      notices += 1;
      const named = chance(0.4);
      actions.push(`notice ${c}${named ? ` naming ${p}` : ''}`);
      await go('notice', `${named ? `projectId=${p}&` : ''}conversationId=${c}&messageId=m-${notices}`);
      navStep = true;
    } else if (roll < 0.37) {
      const href = `${window.location.pathname}${window.location.search}`;
      const target = targetOf(href);
      if (target.startsWith('chat:')) {
        actions.push(`notice again for the open chat (${href})`);
        await driver('again', () => {
          useChatStore.getState().invalidateConversation(target.slice('chat:'.length));
          (projectDetailModule as { openAgainIfShown?: (h: string) => void }).openAgainIfShown?.(href);
          router.push(href);
        });
      } else {
        actions.push('settle 40');
        await settle(40);
      }
    } else if (roll < 0.44) {
      const back = chance(0.7);
      const to = hist.index + (back ? -1 : 1);
      if (to >= 0 && to < hist.entries.length) {
        actions.push(`${back ? 'Back' : 'Forward'} to ${hist.entries[to]}`);
        await driver(back ? 'back' : 'forward', () => {
          dropHeld();
          hist.index = to;
          const href = hist.entries[to];
          const prev = `${window.location.pathname}${window.location.search}`;
          origReplace(null, '', href);
          noteWrite(href, prev);
          window.dispatchEvent(new PopStateEvent('popstate'));
          nav.sync(href);
        });
        navStep = true;
      }
    } else if (roll < 0.48) {
      actions.push('new chat');
      await go('new', '');
    } else if (roll < 0.51) {
      actions.push('agent home');
      await go('agent', 'agentId=agent-a');
    } else if (roll < 0.54) {
      actions.push('another page');
      await driver('route', () => router.push('/artifacts/'));
    } else if (roll < 0.59) {
      actions.push(`project home ${p}`);
      await go('home', `projectId=${p}`);
      navStep = true;
    } else if (roll < 0.62) {
      const target = currentTarget();
      const home = target.startsWith('home:') ? target.slice('home:'.length) : null;
      if (home && current().names.includes(home)) {
        newChats += 1;
        const id = `conv-new-${newChats}`;
        world.convProject[id] = home;
        chats.push(id);
        actions.push(`start ${id} on the home of ${home}`);
        let slotId = '';
        await act(async () => {
          const st = useChatStore.getState();
          slotId = st.createSlot(null);
          st.updateSlot(slotId, { projectId: home });
          st.setActiveSlot(slotId);
        });
        await settle(10);
        log.startedOnHome.set(id, log.navs.length - 1);
        log.learnt.push({ t: now(), conv: id, project: home, how: 'start' });
        await act(async () => {
          useChatStore.getState().connectNewConversation(slotId, id, 'Brand new');
        });
        frames.push(snapshot());
        judge();
      }
    } else if (roll < 0.66) {
      const target = currentTarget();
      const open = target.startsWith('chat:') ? target.slice('chat:'.length) : null;
      const to = pick([P, Q, null]);
      if (open) {
        actions.push(`move ${open} here to ${to}`);
        world.convProject[open] = to;
        log.learnt.push({ t: now(), conv: open, project: to, how: 'move' });
        await act(async () => {
          useChatStore.getState().moveConversationToProject(open, to);
        });
        frames.push(snapshot());
        judge();
      }
    } else if (roll < 0.7) {
      const to = pick([P, Q, null]);
      actions.push(`${c} moved elsewhere to ${to}`);
      world.convProject[c] = to;
    } else if (roll < 0.8) {
      const a = pick<Access>(['ok', 'ok', 403, 403, 404, 500, 'hang']);
      actions.push(`access to ${p}: ${a}`);
      world.access[p] = a;
    } else if (roll < 0.86) {
      const ms = pick([0, 5, 15, 30, 250]);
      actions.push(`${p} answers in ${ms} ms`);
      world.projMs[p] = ms;
    } else if (roll < 0.92) {
      const l = pick<Latency>([0, 5, 30, 250, 'fail', 'fail', 'hang']);
      const which = chance(0.5) ? 'convMs' : 'checkMs';
      actions.push(`${c} ${which === 'convMs' ? 'history' : 'check'}: ${l}`);
      world[which][c] = l;
    } else {
      const ms = chance(0.03) ? PROJECT_VIEW_WAIT_MS + 200 : pick([20, 40, 80, 150, 300]);
      actions.push(`settle ${ms}`);
      await settle(ms);
    }
    await settle(Math.floor(r() * 30));
    // The second stream: held writes, a click on the drawn chat's row while they are out, the open chat's own rail row.
    const roll2 = rnd2();
    if (hist.held.length && roll2 < 0.4) {
      if (rnd2() < 0.5) {
        second.drawn += 1;
        actions.push(`Next draws the held write ${hist.held.at(-1)}`);
        await act(async () => {
          drawHeld();
        });
        frames.push(snapshot());
        judge();
      } else {
        const drawn = `${nav.pathname}${nav.params.toString() ? `?${nav.params.toString()}` : ''}`;
        second.rowAgain += 1;
        actions.push(`the row for the address drawn (${drawn}), clicked while ${hist.held.at(-1)} is out`);
        await driver('row again', () => router.push(drawn));
      }
    } else if (hist.held.length && roll2 < 0.5) {
      const to = hist.held.at(-1)!;
      actions.push(`a pasted link (push) to the held write's own address ${to}`);
      await driver('link', () => router.push(to));
    } else if (!hist.held.length && !hist.holding && roll2 < 0.08) {
      second.held += 1;
      actions.push('(the next writes of the page are held)');
      hist.holding = true;
    } else if (roll2 < 0.2) {
      const href = `${window.location.pathname}${window.location.search}`;
      const q = new URL(href, 'http://app.invalid').searchParams;
      const rail = current().mode.startsWith('project:') ? current().mode.slice('project:'.length) : null;
      const conv = q.get('conversationId');
      if (rail && conv && q.get('projectId') === rail && !q.get('messageId') && !q.get('agentId')) {
        second.ownRow += 1;
        actions.push(`click ${conv}'s own row in the rail of ${rail}`);
        await clickRealRow('own row', conv, rail);
      }
    }
    // The third stream: the open chat's own row during "New chat"'s window; a notice or Back overtaking a rail click.
    const roll3 = rnd3();
    const rail3 = current().mode.startsWith('project:') ? current().mode.slice('project:'.length) : null;
    if (roll3 < 0.05) {
      const q = new URL(`${window.location.pathname}${window.location.search}`, 'http://app.invalid').searchParams;
      const conv = q.get('conversationId');
      if (rail3 && conv && q.get('projectId') === rail3 && !q.get('messageId') && !q.get('agentId') && !hist.held.length && !hist.holding) {
        third.newChatOwnRow += 1;
        actions.push(`New chat in the rail of ${rail3}, then ${conv}'s own row clicked before Next draws the home`);
        // The rail's "New chat": the slot cleared and the home written with `replaceState` only; Next draws it later.
        await act(async () => {
          hist.holding = true;
          useChatStore.getState().clearActiveSlot();
          window.history.replaceState(null, '', `/chat/?projectId=${rail3}`);
        });
        frames.push(snapshot());
        judge();
        await clickRealRow('own row', conv, rail3);
      }
    } else if (roll3 < 0.1 && rail3 && !hist.held.length) {
      const to = chats[Math.floor(rnd3() * chats.length)];
      third.overtakenClick += 1;
      actions.push(`rail click ${to} in ${rail3}, overtaken before Next draws it`);
      await clickRealRow('click not drawn', to, rail3, true);
      const back = hist.index - 1;
      if (rnd3() < 0.6 || back < 0) {
        notices += 1;
        const named = rnd3() < 0.5;
        actions.push(`notice ${to}${named ? ` naming ${rail3}` : ''}`);
        await go('notice', `${named ? `projectId=${rail3}&` : ''}conversationId=${to}&messageId=m-${notices}`);
      } else {
        actions.push(`Back to ${hist.entries[back]}`);
        await driver('back', () => {
          dropHeld();
          hist.index = back;
          const href = hist.entries[back];
          const prev = `${window.location.pathname}${window.location.search}`;
          origReplace(null, '', href);
          noteWrite(href, prev);
          window.dispatchEvent(new PopStateEvent('popstate'));
          nav.sync(href);
        });
      }
      navStep = true;
    }
    // Next draws what it holds within a moment: before a check of where the view ends, and now and then.
    if (hist.held.length && (navStep || rnd2() < 0.2)) {
      second.drawn += 1;
      actions.push(`Next draws the held write ${hist.held.at(-1)}`);
      await act(async () => {
        drawHeld();
      });
      frames.push(snapshot());
      judge();
    }
    // Only after a step that navigated: a link to the address on screen is none (see the header).
    if (navStep && chance(0.2) && log.navs.length > navsBefore) {
      actions.push('(liveness)');
      await live();
    }
    // Keep the latencies reachable: an answer that hangs for good is put back now and then.
    if (chance(0.05)) {
      for (const k of chats) {
        world.convMs[k] = fast();
        world.checkMs[k] = fast();
      }
      for (const k of PROJECTS) if (world.access[k] === 'hang' || world.access[k] === 500) world.access[k] = pick<Access>(['ok', 403]);
    }
  }
  return { frames: judged.frames, writes: judged.writes, navs: log.navs.length, projectReads: log.projects.length, convReads: log.convs.length, ...second, ...third };
}

describe('model: nothing of a project shows unless this open was told so', () => {
  for (let i = 0; i < SEEDS; i += 1) {
    const seed = BASE + i;
    it(`seed ${seed}: ${STEPS} steps`, { timeout: TIMEOUT_MS }, async () => {
      const stats = await runSeed(seed);
      console.log(`model seed ${seed}: ${JSON.stringify(stats)}`);
      if (process.env.CHAT_OPEN_MODEL_STATS) appendFileSync(process.env.CHAT_OPEN_MODEL_STATS, `${JSON.stringify({ seed, steps: STEPS, ...stats })}\n`);
      expect(stats.frames).toBeGreaterThan(STEPS);
      if (COLLECT) {
        const mine = collected.filter((c) => c.seed === seed);
        console.log(`model seed ${seed} wrong opens:\n${mine.map((c) => `  [${c.path}] ${c.what}`).join('\n')}`);
        expect(mine).toEqual([]);
      }
    });
  }
});
