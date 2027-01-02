import React, { useEffect } from 'react';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import { render, screen, fireEvent, cleanup, waitFor, act, within } from '@testing-library/react';
import { Dialog, Theme } from '@radix-ui/themes';

import '@/lib/__tests__/test-i18n';
import { attachedDashboardOf } from '../attached-dashboard';
import type { ConversationMessage } from '../types';

// ── Module-boundary mocks ──────────────────────────────────────────

let searchParams = new URLSearchParams();
const routerPush = vi.fn();
const routerReplace = vi.fn();
// One object, as Next's useRouter gives: effects that depend on the router must not re-run per render.
const router = { push: (...args: unknown[]) => routerPush(...args), replace: (...args: unknown[]) => routerReplace(...args) };
vi.mock('next/navigation', () => ({
  useSearchParams: () => searchParams,
  usePathname: () => '/chat/',
  useRouter: () => router,
}));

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
    // Stands in for the real list: shows the text of each message in the open thread.
    MessageList: ({ composer }: { composer?: React.ReactNode }) => {
      const messages = useChatStore((s) => (s.activeSlotId ? s.slots[s.activeSlotId]?.messages : undefined));
      return (
        <>
        <ul aria-label="Messages">
          {(messages ?? []).map((m, i) => (
            <li key={i}>
              {(m.content as readonly { type: string; text?: string }[])
                .map((p) => p.text ?? '')
                .join('')}
            </li>
          ))}
        </ul>
        {composer}
        </>
      );
    },
    ChatInputWrapper: () => <textarea aria-label="Message composer" />,
    SearchResultsView: () => <div>Search results</div>,
    ContinuePrivately: ({ onContinued, isOwner, mode, agentKey }: { onContinued: (id: string) => void; isOwner: boolean; mode?: string; agentKey?: string | null }) =>
      mode === 'own' ? (
        <button type="button" data-testid="own-fork" data-agent={agentKey ?? ''} onClick={() => onContinued('conv-copy')}>
          Fork
        </button>
      ) : (
        <button type="button" data-owner={String(isOwner)} onClick={() => onContinued('conv-copy')}>
          Continue privately
        </button>
      ),
    DemoSuggestions: ({ onPick }: { onPick: (s: { id: string; text: string }) => void }) => (
      <button type="button" onClick={() => onPick({ id: 'demo-1', text: 'What is our refund policy?' })}>
        What is our refund policy?
      </button>
    ),
  };
});

let demoDataActive = false;
// Unknown (null) reads as shown.
let demoDataStatus: { include: boolean } | null = null;
vi.mock('@/app/(main)/workspace/connectors/demo-data/use-demo-data', () => ({
  useDemoDataActive: () => demoDataActive,
  useDemoDataStatus: () => demoDataStatus,
}));
vi.mock('@/app/(main)/workspace/connectors/demo-data/components', () => ({
  DemoDataRemovalNotice: () => <div>Demo removal notice</div>,
}));

vi.mock('@/config', async (importOriginal) => ({
  chatModelOptions: (await import('@/app/(main)/chat/utils/chat-model-options')).chatModelOptions,
  chatExtension: (await importOriginal<typeof import('@/config')>()).chatExtension,
  chatSlots: (await importOriginal<typeof import('@/config')>()).chatSlots,
  useAuthStore: (await importOriginal<typeof import('@/config')>()).useAuthStore,
  AgentChatHeader: ({ displayName, readOnly }: { displayName: string | null; readOnly?: boolean }) => (
    <header aria-label="Agent header" data-read-only={String(Boolean(readOnly))}>{displayName ?? 'Agent'}</header>
  ),
  ConversationHeaderOverlay: (props: { shareGroup: React.ReactNode; temporaryToggle?: React.ReactNode }) => <>{props.shareGroup}{props.temporaryToggle}</>,
}));

const fetchConversations = vi.fn();
const fetchConversation = vi.fn();
/** The real calls that write a question's request, set by the tests that read what is sent. */
const wire = vi.hoisted(() => ({ api: null as typeof import('@/chat/api').ChatApi | null }));
const cancelStream = vi.fn();
const purgeTemporaryConversation = vi.fn();
vi.mock('@/chat/api', () => ({
  ChatApi: {
    streamMessage: (...args: Parameters<typeof import('@/chat/api').ChatApi.streamMessage>) => wire.api?.streamMessage(...args),
    streamRegenerate: (...args: Parameters<typeof import('@/chat/api').ChatApi.streamRegenerate>) => wire.api?.streamRegenerate(...args),
    cancelStream: (...args: unknown[]) => cancelStream(...args),
    purgeTemporaryConversation: (...args: unknown[]) => purgeTemporaryConversation(...args),
    fetchConversations: (...args: unknown[]) => fetchConversations(...args),
    fetchConversation: (...args: unknown[]) => fetchConversation(...args),
  },
}));

const streamSSERequest = vi.fn();
vi.mock('@/lib/api/streaming', () => ({
  FRAMES_HEADER: 'X-PipesHub-Frames',
  FRAMES_VERSION: '2',
  UploadHttpError: class extends Error {},
  streamClientHeaders: () => ({}),
  streamRequest: vi.fn(),
  createStreamController: vi.fn(),
  streamSSERequest: (...args: unknown[]) => streamSSERequest(...args),
  streamSSEGet: vi.fn(),
  streamSSEUpload: vi.fn(),
}));

const getAgent = vi.fn();
const fetchAgentConversation = vi.fn();
vi.mock('@/app/(main)/agents/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/app/(main)/agents/api')>()),
  AgentsApi: {
    getAgent: (...args: unknown[]) => getAgent(...args),
    fetchAgentConversation: (...args: unknown[]) => fetchAgentConversation(...args),
  },
}));

const listInstances = vi.fn();
vi.mock('@/app/(main)/workspace/api-toolsets/api', () => ({
  ApiToolsetsApi: { listInstances: (...args: unknown[]) => listInstances(...args) },
}));

const fetchModelsForContext = vi.fn();
vi.mock('@/chat/utils/fetch-models-for-context', () => ({
  fetchModelsForContext: (...args: unknown[]) => fetchModelsForContext(...args),
}));

vi.mock('@/app/components/file-preview', () => ({
  FilePreviewInlinePanel: ({ file, onClose }: { file: { name: string; rangeSource?: unknown }; onClose: () => void }) => (
    <aside aria-label="Preview panel" data-range-read={file.rangeSource ? 'yes' : 'no'}>
      {file.name}
      <button type="button" onClick={onClose}>Close preview</button>
    </aside>
  ),
  FilePreviewFullscreen: ({ file }: { file: { name: string } }) => <div aria-label="Fullscreen preview">{file.name}</div>,
}));

const getSharedMembers = vi.fn();
const createChatShareAdapter = vi.fn();
vi.mock('../share-adapter', () => ({
  createChatShareAdapter: (...args: unknown[]) => {
    createChatShareAdapter(...args);
    return { getSharedMembers: () => getSharedMembers() };
  },
  toChatSharedMembers: (sharedWith: unknown) => getSharedMembers(sharedWith),
}));
vi.mock('@/app/components/share', () => ({
  ShareSidebar: ({ open, initialSearch, headerContent, onShareSuccess }: { open: boolean; initialSearch?: string; headerContent?: React.ReactNode; onShareSuccess?: () => void }) =>
    open ? (
      <>
        <div role="dialog" aria-label="Share conversation" data-initial-search={initialSearch ?? ''}>{headerContent}</div>
        <button type="button" onClick={onShareSuccess}>Add people</button>
      </>
    ) : null,
  ShareHeaderGroup: ({ members, onShareClick }: { members: { name: string }[]; onShareClick: () => void }) => (
    <div>
      {members.map((m) => <span key={m.name}>{m.name}</span>)}
      <button type="button" onClick={onShareClick}>Share</button>
    </div>
  ),
}));

vi.mock('../components/search', () => ({
  ChatSearch: ({ open }: { open: boolean }) => (open ? <div role="dialog" aria-label="Search chats" /> : null),
}));

vi.mock('@/app/components/ui/lottie-loader', () => ({
  LottieLoader: ({ showLabel }: { showLabel?: boolean }) => (showLabel ? <div role="status">Loading</div> : null),
}));
vi.mock('@/app/components/workspace-menu/hooks/use-github-stars', () => ({ useGitHubStars: () => '1.2k' }));
vi.mock('@/app/components/sidebar/sidebar-expand-button', () => ({ SidebarExpandButton: () => null }));
vi.mock('@/app/components/sidebar/use-nav-hidden', () => ({ useNavHidden: () => false }));
vi.mock('@/app/components/ui/service-gate', () => ({
  ServiceGate: ({ children }: { children: React.ReactNode }) => <>{children}</>,
}));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false, useIsBelowDesktop: () => false }));

const getUsersByIds = vi.fn();
vi.mock('@/app/(main)/workspace/users/api', () => ({
  UsersApi: { getUsersByIds: (...args: unknown[]) => getUsersByIds(...args) },
}));

const getProject = vi.fn();
vi.mock('@/chat/project-api', () => ({
  // As the real call, always a promise, also where a test sets no answer.
  ProjectApi: { get: (...args: unknown[]) => Promise.resolve(getProject(...args)) },
  projectDetailKey: (id: string) => ['projects/detail', id] as const,
}));
// As the real one, for a project the test gave sources; without its reads of the tools and the sources' names.
vi.mock('@/chat/hooks/use-project-scope-hydration', async () => {
  const { useEffect } = await import('react');
  const { useChatStore } = await import('../store');
  return {
    useProjectScopeHydration: (project: { _id: string; knowledgeScope?: { apps: string[]; kb: string[] }; tools?: string[] } | null) => {
      useEffect(() => {
        if (!project?.knowledgeScope) return;
        useChatStore.getState().setProjectScope({
          projectId: project._id,
          connectors: [],
          knowledgeCollectionRows: [],
          knowledgeDefaults: project.knowledgeScope,
          toolGroups: [],
          mcpGroups: [],
          toolCatalogFullNames: project.tools ?? [],
        });
        return () => useChatStore.getState().setProjectScope(null);
      }, [project]);
    },
  };
});
vi.mock('@/chat/hooks/use-hydrate-unread-conversations', () => ({ useHydrateUnreadConversations: () => {} }));

// The setup chat has its own tests; here only where the page puts it.
let setupChatVisible = false;
vi.mock('../setup-chat/use-setup-chat', () => ({
  useSetupChat: () => ({
    visible: setupChatVisible,
    current: 'model',
    lines: [],
    mailDone: false,
    close: vi.fn(),
    skip: vi.fn(),
    refresh: vi.fn(),
  }),
}));
vi.mock('../setup-chat/setup-conversation', () => ({ SetupConversation: () => <div>Setup conversation</div> }));
vi.mock('../setup-chat/setup-step-card', () => ({ SetupStepCard: () => <div>Setup step card</div> }));

const toastError = vi.fn();
const checkSources = vi.hoisted(() => vi.fn());
vi.mock('@/chat/utils/check-sources', () => ({ checkSources, sourceChecksDone: () => null }));
vi.mock('@/lib/store/toast-store', () => ({
  toast: {
    error: (...args: unknown[]) => toastError(...args),
    info: vi.fn(),
    success: vi.fn(),
    loading: vi.fn(),
    warning: vi.fn(),
  },
  useToastStore: { getState: () => ({ toasts: [] }) },
}));

import ChatPage from '../page';
import { chatExtension, chatSlots, useAuthStore } from '@/config';
import { AxiosError, AxiosHeaders } from 'axios';
import { processError } from '@/lib/api/api-error';
import { showErrorToast } from '@/lib/api/error-toast';
import { ASSISTANT_CTX, chatSwitches, projectCapabilitiesKey, useChatStore } from '../store';
import { buildExternalStoreConfig, buildStreamChatRequestForSlot } from '../runtime';
import { streamRegenerateForSlot } from '../streaming';
import { useUserStore } from '@/lib/store/user-store';
import { usePendingChatStore } from '@/lib/store/pending-chat-store';
import { useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import { useServicesHealthStore } from '@/lib/store/services-health-store';
import { useSetupRequiredStore } from '@/lib/store/setup-required-store';
import {
  clearTemporaryChatPurgePending,
  closedTemporaryChats,
  markTemporaryChatPurgePending,
  readTemporaryChatSession,
  writeTemporaryChatSession,
} from '@/chat/utils/temporary-chat-session';
import { useCommandStore } from '@/lib/store/command-store';
import { clearSessionCache } from '@/lib/api/session-cache';
import { refreshSwrKey, writeSwrKey } from '@/lib/api/swr-cache';
import { agentDetailKey } from '@/app/(main)/agents/api';
import { projectDetailKey } from '@/chat/project-api';

// ── Fixtures ───────────────────────────────────────────────────────

const PAGINATION = { page: 1, limit: 20, totalCount: 2, totalPages: 1, hasNextPage: false, hasPrevPage: false };

function apiMessage(overrides: Partial<ConversationMessage>): ConversationMessage {
  return {
    _id: 'm',
    messageType: 'user_query',
    content: '',
    contentFormat: 'MARKDOWN',
    citations: [],
    followUpQuestions: [],
    referenceData: [],
    modelInfo: { modelKey: 'k', modelName: 'gpt-x', modelProvider: 'openai', chatMode: 'standard' },
    createdAt: '2026-09-01T10:00:00.000Z',
    updatedAt: '2026-09-01T10:00:00.000Z',
    feedback: [],
    ...overrides,
  } as ConversationMessage;
}

/** A full server `access` view for the given role. */
function accessView(role: 'owner' | 'write' | 'read', overrides: Record<string, unknown> = {}) {
  return {
    role,
    isOwner: role === 'owner',
    accessLevel: role,
    canSend: role !== 'read',
    canManage: role === 'owner',
    canInvite: role === 'owner',
    ...overrides,
  };
}

/** `isOwner` gives the short `access` pair; pass `access` for a full view. */
function conversationDetail({
  isOwner = true,
  messages,
  access,
  status = 'complete',
  sharedWith = [],
  isShared = sharedWith.length > 0,
}: {
  isOwner?: boolean;
  messages?: ConversationMessage[];
  access?: Record<string, unknown>;
  status?: string;
  sharedWith?: { userId: string; accessLevel: string; _id: string }[];
  isShared?: boolean;
} = {}) {
  const msgs = messages ?? [
    apiMessage({ _id: 'u1', messageType: 'user_query', content: 'How many vacation days do I get?' }),
    apiMessage({ _id: 'b1', messageType: 'bot_response', content: 'You get 25 days a year.' }),
  ];
  return {
    conversation: {
      id: 'conv-1',
      title: 'Vacation',
      initiator: 'u',
      messages: msgs,
      status,
      modelInfo: undefined,
      isShared,
      sharedWith,
      access: access ?? { isOwner, accessLevel: isOwner ? 'owner' : 'read' },
    },
    messages: msgs,
    pagination: PAGINATION,
  };
}

const AGENT_WITH_TOOLS = {
  _key: 'agent-a',
  name: 'Agent A',
  toolsets: [{ name: 'jira', tools: [{ name: 'search', fullName: 'jira.search' }] }],
};

/** What the shared API client rejects with on an HTTP error. */
function httpFailure(status: number) {
  const failure = new AxiosError(`Request failed with status code ${status}`);
  failure.response = { status, statusText: '', data: {}, headers: new AxiosHeaders(), config: { headers: new AxiosHeaders() } } as never;
  return processError(failure as AxiosError<never>);
}

function renderPage(params = '') {
  searchParams = new URLSearchParams(params);
  return render(
    <Theme>
      <ChatPage />
    </Theme>,
  );
}

function ctrl(key: string, shiftKey = false) {
  fireEvent.keyDown(window, { key, ctrlKey: true, metaKey: true, shiftKey });
}

afterEach(() => cleanup());

beforeEach(() => {
  vi.clearAllMocks();
  // Agent and project details are cached for 60 s; each case starts from an empty cache.
  clearSessionCache();
  useChatStore.getState().reset();
  useUserStore.setState({ profile: null });
  usePendingChatStore.setState({ pending: null });
  useFeatureFlagsStore.setState({ flags: {}, continuePrivately: false } as Partial<ReturnType<typeof useFeatureFlagsStore.getState>>);
  useServicesHealthStore.setState({ apiServerReachable: true });
  demoDataActive = false;
  demoDataStatus = null;
  setupChatVisible = false;
  window.history.replaceState(null, '', '/chat/');
  fetchConversations.mockResolvedValue({ conversations: [], pagination: PAGINATION });
  fetchModelsForContext.mockResolvedValue(undefined);
  getSharedMembers.mockResolvedValue([]);
  getUsersByIds.mockResolvedValue([]);
  listInstances.mockResolvedValue([]);
});

// ── Tests ──────────────────────────────────────────────────────────

describe('Chat page — new chat', () => {
  it('links the footer to the GitHub repository and the docs introduction', () => {
    const { container } = renderPage();

    const hrefs = Array.from(container.querySelectorAll('a')).map((a) => a.getAttribute('href'));
    expect(hrefs).toContain('https://github.com/pipeshub-ai/pipeshub-ai');
    expect(hrefs).toContain('https://docs.pipeshub.com/introduction');
  });

  it("the composer's column passes touches through its own box, so on a phone the strip above the box scrolls the chat", () => {
    renderPage();
    const column = screen.getByRole('textbox', { name: 'Message composer' }).closest<HTMLElement>('.chat-composer-column');
    expect(column?.style.pointerEvents).toBe('none');
    // What is in it takes them again (jsdom applies no stylesheet: the rule itself).
    const css = readFileSync(resolve(__dirname, '../../../globals.css'), 'utf8');
    expect(css).toMatch(/\.chat-composer-column > \* \{\s*pointer-events: auto;\s*\}/);
  });

  it('greets the user by name and offers the composer', () => {
    useUserStore.setState({
      profile: {
        userId: 'u', firstName: 'Asha', lastName: 'Rao', fullName: 'Asha Rao', email: 'asha@acme.test',
        isAdmin: false, avatarUrl: null, hasLoggedIn: true,
      },
    });
    renderPage();

    expect(screen.getByText('Hey, Asha Rao 👋')).toBeTruthy();
    expect(screen.getByText('What do you want to explore today?')).toBeTruthy();
    expect(screen.getByRole('textbox', { name: 'Message composer' })).toBeTruthy();
  });

  it('the box a person types in is the same one when the chat gets its list: nothing typed is lost, nor the focus', () => {
    renderPage();
    const box = screen.getByRole<HTMLTextAreaElement>('textbox', { name: 'Message composer' });
    box.focus();
    box.value = 'please b';

    // The first question went out while they type on: the greeting gives way to the list.
    act(() => {
      const store = useChatStore.getState();
      const slotId = store.createSlot(null);
      store.updateSlot(slotId, {
        isInitialized: true,
        messages: [{ id: 'q1', role: 'user', content: [{ type: 'text', text: 'What do we eat?' }] }] as never,
      });
      store.setActiveSlot(slotId);
    });

    expect(screen.getByText('What do we eat?')).toBeTruthy();
    expect(screen.queryByText('What do you want to explore today?')).toBeNull();
    const docked = screen.getByRole<HTMLTextAreaElement>('textbox', { name: 'Message composer' });
    expect(docked).toBe(box);
    expect(docked.value).toBe('please b');
    expect(document.activeElement).toBe(docked);
  });

  it('a workspace still being set up shows the setup chat in place of the greeting, its question above the composer', () => {
    setupChatVisible = true;
    renderPage();
    expect(screen.getByText('Setup conversation')).toBeTruthy();
    expect(screen.getByText('Setup step card')).toBeTruthy();
    expect(screen.queryByText('What do you want to explore today?')).toBeNull();
    expect(screen.getByRole('textbox', { name: 'Message composer' })).toBeTruthy();
  });

  it('a project chat keeps its own new-chat view, without the setup chat', () => {
    setupChatVisible = true;
    useFeatureFlagsStore.setState({ flags: { ENABLE_PROJECTS: true } } as never);
    renderPage('projectId=p1');
    expect(screen.queryByText('Setup conversation')).toBeNull();
    expect(screen.queryByText('Setup step card')).toBeNull();
  });

  it('tells a member what they can ask on their first new chat only; an admin never gets that line', () => {
    const member = (text: string) => text.startsWith('Ask about your team\'s docs, tickets and conversations.');
    const base = { firstName: 'Sam', lastName: null, fullName: 'Sam', email: 'sam@acme.test', avatarUrl: null, hasLoggedIn: true };
    window.localStorage.removeItem('pipeshub:member-welcome:seen:member-1');
    useUserStore.setState({ profile: { ...base, userId: 'member-1', isAdmin: false } });
    renderPage();
    expect(screen.getByText(member)).toBeTruthy();
    cleanup();

    renderPage();
    expect(screen.queryByText(member)).toBeNull();
    cleanup();

    window.localStorage.removeItem('pipeshub:member-welcome:seen:admin-1');
    useUserStore.setState({ profile: { ...base, userId: 'admin-1', isAdmin: true } });
    renderPage();
    expect(screen.queryByText(member)).toBeNull();
    expect(window.localStorage.getItem('pipeshub:member-welcome:seen:admin-1')).toBeNull();
  });

  it('does not promise a member their own access in the chat of a service agent, and keeps the line for a chat where it holds', async () => {
    const member = (text: string) => text.startsWith('Ask about your team\'s docs, tickets and conversations.');
    const seen = 'pipeshub:member-welcome:seen:member-1';
    window.localStorage.removeItem(seen);
    useUserStore.setState({
      profile: {
        userId: 'member-1', firstName: 'Sam', lastName: null, fullName: 'Sam', email: 'sam@acme.test',
        isAdmin: false, avatarUrl: null, hasLoggedIn: true,
      },
    });
    getAgent.mockResolvedValue({
      agent: { _key: 'agent-s', name: 'Service bot', startMessage: 'I am a service agent.', isServiceAccount: true, toolsets: [] },
      toolFullNames: [],
    });
    renderPage('agentId=agent-s');
    // Nor while the page does not know yet what kind of agent it is.
    expect(screen.queryByText(member)).toBeNull();
    await screen.findByText('I am a service agent.');
    expect(screen.queryByText(member)).toBeNull();
    expect(window.localStorage.getItem(seen)).toBeNull();
    cleanup();

    getAgent.mockResolvedValue({
      agent: { _key: 'agent-o', name: 'Own bot', startMessage: 'I search as you.', toolsets: [] },
      toolFullNames: [],
    });
    renderPage('agentId=agent-o');
    await screen.findByText('I search as you.');
    expect(await screen.findByText(member)).toBeTruthy();
    expect(window.localStorage.getItem(seen)).toBe('1');
  });

  it('falls back to the email name, then to a neutral greeting', () => {
    useUserStore.setState({
      profile: {
        userId: 'u', firstName: null, lastName: null, fullName: null, email: 'sam.lee@acme.test',
        isAdmin: false, avatarUrl: null, hasLoggedIn: true,
      },
    });
    renderPage();
    expect(screen.getByText('Hey, sam.lee 👋')).toBeTruthy();
    cleanup();

    useUserStore.setState({ profile: null });
    renderPage();
    expect(screen.getByText('Hey, there 👋')).toBeTruthy();
  });

  it('starts a thread and asks the demo question the user picked', () => {
    demoDataActive = true;
    renderPage();

    fireEvent.click(screen.getByRole('button', { name: 'What is our refund policy?' }));

    expect(useChatStore.getState().activeSlotId).not.toBeNull();
    expect(append).toHaveBeenCalledWith({
      role: 'user',
      content: [{ type: 'text', text: 'What is our refund policy?' }],
      startRun: true,
    });
  });

  it('keeps the demo questions off the landing for someone who hid the demo data', () => {
    demoDataActive = true;
    demoDataStatus = { include: false };
    renderPage();

    expect(screen.queryByRole('button', { name: 'What is our refund policy?' })).toBeNull();
  });

  it('offers the demo removal notice on the landing even when the demo is off', () => {
    renderPage();

    expect(screen.getByText('Demo removal notice')).toBeTruthy();
  });

  it('sends the question handed over from the chat widget, scoped to its collections', async () => {
    usePendingChatStore.getState().setPending({
      message: 'Summarise the Q3 plan',
      pageContext: { collections: [{ id: 'kb-1', name: 'Plans' }] },
      referrerPage: '/knowledge-base',
    } as Parameters<ReturnType<typeof usePendingChatStore.getState>['setPending']>[0]);

    renderPage();

    await waitFor(() => expect(append).toHaveBeenCalledTimes(1));
    expect(append.mock.calls[0][0]).toMatchObject({
      role: 'user',
      content: [{ type: 'text', text: 'Summarise the Q3 plan' }],
      metadata: { custom: { collections: [{ id: 'kb-1', name: 'Plans' }] } },
      startRun: true,
    });
    const state = useChatStore.getState();
    expect(state.settings.filters.apps).toEqual(['kb-1']);
    expect(state.collectionNamesCache['kb-1']).toBe('Plans');
    expect(usePendingChatStore.getState().pending).toBeNull();
  });

  it('sends a handed-over question with the row fields the extension makes of what its send carried', async () => {
    const extra = { mentions: [{ type: 'agent', id: 'ag-1' }] };
    const handoff = vi.spyOn(chatExtension.send, 'handoffCustom').mockReturnValue({ mentions: extra.mentions });
    usePendingChatStore.getState().setPending({
      message: '<@agent:ag-1> what changed?',
      extra,
      pageContext: {},
      referrerPage: '/projects',
    });

    renderPage('projectId=p1');

    await waitFor(() => expect(append).toHaveBeenCalledTimes(1));
    expect(handoff).toHaveBeenCalledWith(extra);
    expect(append.mock.calls[0][0]).toMatchObject({
      content: [{ type: 'text', text: '<@agent:ag-1> what changed?' }],
      metadata: { custom: { mentions: extra.mentions } },
    });
    handoff.mockRestore();
  });

  it('sends a handed-over question with the sources it names, so its bubble shows them as chips', async () => {
    const report = { id: 'q3', name: 'Q3 Report', nodeType: 'record', connector: 'KB' };
    usePendingChatStore.getState().setPending({
      message: 'what changed in Q3 Report',
      mentions: [report],
      pageContext: {},
      referrerPage: '/projects',
    });

    renderPage('projectId=p1');

    await waitFor(() => expect(append).toHaveBeenCalledTimes(1));
    expect(append.mock.calls[0][0]).toMatchObject({ metadata: { custom: { mentionIds: ['q3'] } } });
    expect(useChatStore.getState().collectionMetaCache.q3).toMatchObject({ name: 'Q3 Report', nodeType: 'record' });
  });

  it('asks a question from a project page of the sources left on there, before the project has loaded here', async () => {
    // The project page opens only with Projects on; with it off this page is a plain chat, whatever the address says.
    useFeatureFlagsStore.setState({ flags: { ENABLE_PROJECTS: true } } as never);
    usePendingChatStore.getState().setPending({
      message: 'what changed?',
      projectPick: { knowledge: { apps: ['app-1'], kb: [] }, tools: null },
      pageContext: {},
      referrerPage: '/projects',
    });
    // What the request would read at the moment the question is sent.
    const atSend: unknown[] = [];
    append.mockImplementationOnce(() => {
      const s = useChatStore.getState();
      atSend.push([s.projectScope, s.projectKnowledgeScope, s.projectKnowledgeScopeRestoredFor, s.slots[s.activeSlotId!]?.projectId]);
    });

    renderPage('projectId=p1');

    await waitFor(() => expect(append).toHaveBeenCalledTimes(1));
    expect(atSend).toEqual([[null, { apps: ['app-1'], kb: [] }, 'p1', 'p1']]);
  });

  it('opens scoped to the rows handed over from All Records, replacing the selection and sending nothing', async () => {
    useChatStore.getState().setFilters({ apps: ['jira-1'], kb: [] });
    usePendingChatStore.getState().setPending({
      message: '',
      pageContext: {
        selectedNodes: [
          { id: 'folder-a', name: 'A', nodeType: 'folder', connector: 'KB' },
          { id: 'rec-b1', name: 'b1.md', nodeType: 'record', connector: 'KB' },
          { id: 'group-pt', name: 'PT', nodeType: 'recordGroup', connector: 'Jira' },
          { id: 'kb-alpha', name: 'GS-Alpha', nodeType: 'app', connector: 'KB' },
        ],
      },
      referrerPage: '/knowledge-base',
    });

    renderPage();

    await waitFor(() => expect(usePendingChatStore.getState().pending).toBeNull());
    const state = useChatStore.getState();
    expect(state.settings.filters).toEqual({
      apps: ['kb-alpha'],
      kb: [],
      recordGroups: ['group-pt'],
      records: ['folder-a', 'rec-b1'],
    });
    expect(state.collectionNamesCache).toMatchObject({ 'folder-a': 'A', 'rec-b1': 'b1.md', 'group-pt': 'PT' });
    expect(state.collectionMetaCache['rec-b1']).toMatchObject({ nodeType: 'record' });
    expect(append).not.toHaveBeenCalled();
  });
});

describe('Chat page — opening a conversation', () => {
  /** The chat's loader, by its words: the page has other status regions, which wait empty for theirs. */
  const loader = () => screen.queryByText('Loading…', { selector: '[role="status"]' });

  it('shows a loader until the history arrives, then the messages', async () => {
    let resolve: (v: ReturnType<typeof conversationDetail>) => void = () => {};
    fetchConversation.mockImplementation(() => new Promise((r) => { resolve = r; }));

    renderPage('conversationId=conv-1');

    expect(loader()).toBeTruthy();
    await waitFor(() => expect(fetchConversation).toHaveBeenCalledWith('conv-1', undefined, undefined, expect.anything()));

    await act(async () => resolve(conversationDetail()));

    expect(await screen.findByText('How many vacation days do I get?')).toBeTruthy();
    expect(screen.getByText('You get 25 days a year.')).toBeTruthy();
    expect(loader()).toBeNull();
    expect(screen.getByRole('textbox', { name: 'Message composer' })).toBeTruthy();
    // The pane header names the chat, from the loaded conversation when the sidebar has no row for it.
    expect(screen.getByText('Vacation')).toBeTruthy();
  });

  it('UX3 PS-2: a project conversation opened without ?projectId keeps its project, so a follow-up is project-scoped', async () => {
    const detail = conversationDetail();
    fetchConversation.mockResolvedValueOnce({
      ...detail,
      conversation: { ...detail.conversation, projectId: 'proj-7' },
    });
    renderPage('conversationId=conv-1');
    expect(await screen.findByText('You get 25 days a year.')).toBeTruthy();
    const slots = Object.values(useChatStore.getState().slots);
    expect(slots.find((slot) => slot.convId === 'conv-1')?.projectId).toBe('proj-7');
  });

  it('a source an older question marks as deleted no longer counts as open from an earlier check', async () => {
    const gone = { id: 'gone', name: '', nodeType: 'app', connector: 'KB', deleted: true };
    useChatStore.setState({ collectionMetaCache: { gone: { name: 'Handbook', nodeType: 'app', connector: 'KB', unavailable: false } } });
    fetchConversation.mockResolvedValueOnce(conversationDetail({
      messages: [
        apiMessage({ _id: 'u1', messageType: 'user_query', content: 'From the handbook?', appliedFilters: { apps: [gone], kb: [] } } as never),
        apiMessage({ _id: 'u2', messageType: 'user_query', content: 'And in general?' } as never),
      ],
    }));
    renderPage('conversationId=conv-1');
    expect(await screen.findByText('And in general?')).toBeTruthy();
    expect(useChatStore.getState().collectionMetaCache.gone).toMatchObject({ name: '', unavailable: true });
  });

  describe('a temporary chat opened by its address', () => {
    const openByAddress = async () => {
      purgeTemporaryConversation.mockReset().mockResolvedValue(undefined);
      const detail = conversationDetail();
      fetchConversation.mockResolvedValueOnce({
        ...detail,
        conversation: { ...detail.conversation, isTemporary: true, access: accessView('owner', { canShare: true }) },
      });
      renderPage('conversationId=conv-1');
      return screen.findByRole('button', { name: 'Close temporary chat' });
    };

    it('is marked as one, and its close button deletes it', async () => {
      fireEvent.click(await openByAddress());
      expect(purgeTemporaryConversation.mock.calls).toEqual([['conv-1']]);
      expect(useChatStore.getState().getSlotByConvId('conv-1')).toBeNull();
    });

    it('keeps the stream of an answer being regenerated: it may still wait for the name of the run to stop', async () => {
      const closeButton = await openByAddress();
      const store = useChatStore.getState();
      const abortController = new AbortController();
      act(() => store.updateSlot(store.activeSlotId as string, {
        isStreaming: true, routePending: true, runId: 'run-1', regenerateMessageId: 'a1', abortController,
      }));
      fireEvent.click(closeButton);
      expect(purgeTemporaryConversation.mock.calls).toEqual([['conv-1']]);
      expect(abortController.signal.aborted).toBe(false);
      expect(Object.values(useChatStore.getState().slots).find((slot) => slot.convId === 'conv-1')?.temporaryChatDeleted).toBe(true);
      expect(useChatStore.getState().getSlotByConvId('conv-1'), 'its address opens it anew').toBeNull();
    });

    it('is deleted by leaving it when this tab started it', async () => {
      writeTemporaryChatSession('conv-1');
      await openByAddress();
      act(() => useCommandStore.getState().dispatch('newChat'));
      expect(purgeTemporaryConversation.mock.calls).toEqual([['conv-1']]);
      expect(readTemporaryChatSession()).toBeNull();
    });

    it('is not offered to be shared', async () => {
      await openByAddress();
      expect(screen.queryByRole('button', { name: 'Share' })).toBeNull();
    });

    it('is not deleted by leaving it: it may be open in the tab that started it', async () => {
      await openByAddress();
      act(() => useCommandStore.getState().dispatch('newChat'));
      expect(purgeTemporaryConversation).not.toHaveBeenCalled();
    });
  });

  describe('a run that is still going on the server', () => {
    const running = (extra: Parameters<typeof conversationDetail>[0] = {}) =>
      conversationDetail({
        status: 'Inprogress',
        messages: [apiMessage({ _id: 'u1', messageType: 'user_query', content: 'Write the long essay', runId: 'live-run' } as never)],
        ...extra,
      });
    const openSlot = () => {
      const { slots, activeSlotId } = useChatStore.getState();
      return slots[activeSlotId as string];
    };

    it("keeps the id to cancel from the question it has not answered", async () => {
      fetchConversation.mockResolvedValueOnce(running());
      renderPage('conversationId=conv-1');
      expect(await screen.findByText('Write the long essay')).toBeTruthy();

      expect(openSlot().remoteRunInProgress).toBe(true);
      expect(openSlot().remoteRunId).toBe('live-run');
      expect(openSlot().remoteStopRequested).toBe(false);
    });

    it('offers no id to someone who does not own the chat', async () => {
      fetchConversation.mockResolvedValueOnce(running({ isOwner: false }));
      renderPage('conversationId=conv-1');
      expect(await screen.findByText('Write the long essay')).toBeTruthy();

      expect(openSlot().remoteRunInProgress).toBe(true);
      expect(openSlot().remoteRunId).toBeNull();
    });

    it('keeps a pending Stop pending when the chat loads again before the run ends', async () => {
      fetchConversation.mockResolvedValueOnce(running());
      renderPage('conversationId=conv-1');
      expect(await screen.findByText('Write the long essay')).toBeTruthy();
      act(() => useChatStore.getState().updateSlot(useChatStore.getState().activeSlotId as string, { remoteStopRequested: true }));

      fetchConversation.mockResolvedValueOnce(
        running({ messages: [apiMessage({ _id: 'u1', messageType: 'user_query', content: 'Write the long essay again', runId: 'live-run' } as never)] }),
      );
      await act(async () => useChatStore.getState().invalidateConversation('conv-1'));
      expect(await screen.findByText('Write the long essay again')).toBeTruthy();

      expect(openSlot().remoteRunId).toBe('live-run');
      expect(openSlot().remoteStopRequested).toBe(true);
    });

    it('offers no id once the chat has settled', async () => {
      fetchConversation.mockResolvedValueOnce(conversationDetail());
      renderPage('conversationId=conv-1');
      expect(await screen.findByText('You get 25 days a year.')).toBeTruthy();

      expect(openSlot().remoteRunId).toBeNull();
    });
  });

  it('loads the open conversation again when it is invalidated, as a notification about it does', async () => {
    fetchConversation.mockResolvedValueOnce(conversationDetail());
    renderPage('conversationId=conv-1');
    expect(await screen.findByText('You get 25 days a year.')).toBeTruthy();

    fetchConversation.mockResolvedValueOnce(
      conversationDetail({
        messages: [
          apiMessage({ _id: 'u1', messageType: 'user_query', content: 'How many vacation days do I get?' }),
          apiMessage({ _id: 'b1', messageType: 'bot_response', content: 'You get 25 days a year.' }),
          apiMessage({ _id: 'u2', messageType: 'user_query', content: 'And sick days?' }),
          apiMessage({ _id: 'b2', messageType: 'bot_response', content: 'Ten paid sick days.' }),
        ],
      }),
    );
    await act(async () => useChatStore.getState().invalidateConversation('conv-1'));

    expect(await screen.findByText('Ten paid sick days.')).toBeTruthy();
    expect(fetchConversation).toHaveBeenCalledTimes(2);
  });

  it('drops a history response fetched before an invalidation that arrived while it was loading', async () => {
    let resolveFirst: (v: ReturnType<typeof conversationDetail>) => void = () => {};
    fetchConversation.mockImplementationOnce(() => new Promise((r) => { resolveFirst = r; }));
    fetchConversation.mockResolvedValueOnce(
      conversationDetail({
        messages: [
          apiMessage({ _id: 'u1', messageType: 'user_query', content: 'How many vacation days do I get?' }),
          apiMessage({ _id: 'b1', messageType: 'bot_response', content: 'You get 25 days a year.' }),
          apiMessage({ _id: 'u2', messageType: 'user_query', content: 'And sick days?' }),
          apiMessage({ _id: 'b2', messageType: 'bot_response', content: 'Ten paid sick days.' }),
        ],
      }),
    );
    renderPage('conversationId=conv-1');
    await waitFor(() => expect(fetchConversation).toHaveBeenCalledTimes(1));

    await act(async () => useChatStore.getState().invalidateConversation('conv-1'));
    await act(async () => resolveFirst(conversationDetail()));

    expect(await screen.findByText('Ten paid sick days.')).toBeTruthy();
    expect(fetchConversation).toHaveBeenCalledTimes(2);
  });

  it('never initializes from a stale response after the refetch limit, and loads again shortly after', async () => {
    const pending: Array<(v: ReturnType<typeof conversationDetail>) => void> = [];
    for (let i = 0; i < 4; i++) {
      fetchConversation.mockImplementationOnce(() => new Promise((r) => { pending.push(r); }));
    }
    fetchConversation.mockResolvedValueOnce(
      conversationDetail({
        messages: [
          apiMessage({ _id: 'u1', messageType: 'user_query', content: 'How many vacation days do I get?' }),
          apiMessage({ _id: 'b1', messageType: 'bot_response', content: 'You get 25 days a year.' }),
          apiMessage({ _id: 'u2', messageType: 'user_query', content: 'And sick days?' }),
          apiMessage({ _id: 'b2', messageType: 'bot_response', content: 'Ten paid sick days.' }),
        ],
      }),
    );
    renderPage('conversationId=conv-1');

    // Every allowed request is overtaken by an invalidation before it answers.
    for (let i = 0; i < 4; i++) {
      await waitFor(() => expect(pending).toHaveLength(i + 1));
      await act(async () => useChatStore.getState().invalidateConversation('conv-1'));
      await act(async () => pending[i](conversationDetail()));
    }

    // The fourth (stale) answer is not applied: nothing is shown yet and the slot is still loading.
    expect(screen.queryByText('You get 25 days a year.')).toBeNull();
    const slot = Object.values(useChatStore.getState().slots).find((x) => x.convId === 'conv-1');
    expect(slot?.isInitialized).toBe(false);

    // The fresh load scheduled after the limit brings the current conversation.
    expect(await screen.findByText('Ten paid sick days.', {}, { timeout: 3000 })).toBeTruthy();
    expect(fetchConversation).toHaveBeenCalledTimes(5);
  });

  it('does not mark the slot loaded when an overtaken request fails after the refetch limit', async () => {
    const pending: Array<(e: Error) => void> = [];
    for (let i = 0; i < 4; i++) {
      fetchConversation.mockImplementationOnce(() => new Promise((_r, reject) => { pending.push(reject); }));
    }
    fetchConversation.mockResolvedValueOnce(conversationDetail());
    renderPage('conversationId=conv-1');

    for (let i = 0; i < 4; i++) {
      await waitFor(() => expect(pending).toHaveLength(i + 1));
      await act(async () => useChatStore.getState().invalidateConversation('conv-1'));
      await act(async () => pending[i](new Error('network')));
    }

    const slot = Object.values(useChatStore.getState().slots).find((x) => x.convId === 'conv-1');
    expect(slot?.isInitialized).toBe(false);
    expect(await screen.findByText('You get 25 days a year.', {}, { timeout: 3000 })).toBeTruthy();
    expect(fetchConversation).toHaveBeenCalledTimes(5);
  });

  describe('the reasoning effort of the last question', () => {
    const askedWith = (reasoningEffort?: string, isOwner = true) => {
      fetchConversation.mockResolvedValue(conversationDetail({
        isOwner,
        messages: [
          apiMessage({ _id: 'u1', content: 'Why?', modelInfo: { chatMode: 'standard', reasoningEffort } as ConversationMessage['modelInfo'] }),
          apiMessage({ _id: 'b1', messageType: 'bot_response', content: 'Because.' }),
        ],
      }));
    };
    const effortAfterLoad = async () => {
      renderPage('conversationId=conv-1');
      await screen.findByText('Because.');
      return useChatStore.getState().settings.reasoningEffort[ASSISTANT_CTX];
    };

    it('is chosen again after a reload', async () => {
      askedWith('high');
      expect(await effortAfterLoad()).toBe('high');
    });

    it('does not replace one chosen since the page opened', async () => {
      askedWith('high');
      act(() => useChatStore.getState().setReasoningEffortForCtx(ASSISTANT_CTX, 'low'));
      expect(await effortAfterLoad()).toBe('low');
    });

    it('stays unset for a question sent without one, and for a reader of a shared chat', async () => {
      askedWith(undefined);
      expect(await effortAfterLoad()).toBeUndefined();
      cleanup();
      act(() => useChatStore.getState().reset());
      askedWith('high', false);
      expect(await effortAfterLoad()).toBeUndefined();
    });
  });

  it('restores what the last question was scoped to, at every level of the hierarchy', async () => {
    fetchConversation.mockResolvedValue(
      conversationDetail({
        messages: [
          apiMessage({
            _id: 'u1',
            content: 'What changed?',
            appliedFilters: {
              apps: [
                { id: 'knowledgeBase_org-1', name: 'Collections', nodeType: 'app', connector: 'KB' },
                { id: 'drive-1', name: 'Drive', nodeType: 'app', connector: 'DRIVE' },
                { id: 'kb-3', name: 'Policies', nodeType: 'app', connector: 'KB' },
              ],
              kb: [{ id: 'kb-9', name: 'Handbook', nodeType: 'recordGroup', connector: 'KB' }],
              recordGroups: [{ id: 'space-1', name: 'Engineering', nodeType: 'recordGroup', connector: 'CONFLUENCE' }],
              records: [{ id: 'folder-1', name: 'Specs', nodeType: 'folder', connector: 'DRIVE' }],
            },
          }),
          apiMessage({ _id: 'b1', messageType: 'bot_response', content: 'Two policies.' }),
        ],
      }),
    );

    renderPage('conversationId=conv-1');

    await screen.findByText('Two policies.');
    const { settings, collectionNamesCache } = useChatStore.getState();
    expect(settings.filters).toEqual({
      apps: ['drive-1', 'kb-3', 'kb-9'],
      kb: [],
      recordGroups: ['space-1'],
      records: ['folder-1'],
    });
    expect(collectionNamesCache).toMatchObject({
      'drive-1': 'Drive',
      'kb-3': 'Policies',
      'kb-9': 'Handbook',
      'space-1': 'Engineering',
      'folder-1': 'Specs',
    });
    expect(collectionNamesCache).not.toHaveProperty('knowledgeBase_org-1');
    // Access may have changed since: every restored source is checked, top-level ones too.
    expect(checkSources).toHaveBeenCalledWith(settings.filters);
  });

  it('restores the filters of the latest question the extension allows, on a load and on coming back', async () => {
    const scope = (id: string, name: string) => ({ apps: [{ id, name, nodeType: 'app', connector: 'DRIVE' }], kb: [] });
    // The extension allows every question but the one scoped to `drive-2`.
    const allows = vi
      .spyOn(chatExtension.history, 'restoresFiltersOf')
      .mockImplementation((question) => (question as { appliedFilters?: { apps: { id: string }[] } }).appliedFilters?.apps[0]?.id !== 'drive-2');
    try {
      fetchConversation.mockResolvedValue(
        conversationDetail({
          messages: [
            apiMessage({ _id: 'u1', content: 'What changed?', appliedFilters: scope('drive-1', 'Drive') }),
            apiMessage({ _id: 'b1', messageType: 'bot_response', content: 'One policy.' }),
            apiMessage({ _id: 'u2', content: 'And since?', appliedFilters: scope('drive-2', 'Other drive') }),
            apiMessage({ _id: 'b2', messageType: 'bot_response', content: 'Two policies.' }),
          ],
        }),
      );
      const view = renderPage('conversationId=conv-1');
      await screen.findByText('Two policies.');
      expect(useChatStore.getState().settings.filters).toEqual({ apps: ['drive-1'], kb: [], recordGroups: [], records: [] });
      expect(useChatStore.getState().collectionNamesCache['drive-2']).toBeUndefined();
      // The page tells the extension whether the viewer owns the conversation: here they do.
      expect(allows).toHaveBeenCalledWith(expect.objectContaining({ _id: 'u1' }), { isOwner: true });

      searchParams = new URLSearchParams('');
      view.rerender(<Theme><ChatPage /></Theme>);
      expect(await screen.findByText('What do you want to explore today?')).toBeTruthy();
      act(() => useChatStore.getState().setFilters({ apps: ['elsewhere'], kb: [] }));
      searchParams = new URLSearchParams('conversationId=conv-1');
      view.rerender(<Theme><ChatPage /></Theme>);
      await screen.findByText('Two policies.');
      expect(useChatStore.getState().settings.filters).toEqual({ apps: ['drive-1'], kb: [], recordGroups: [], records: [] });
    } finally {
      allows.mockRestore();
    }
  });

  it('a chat without an agent reopens unnarrowed when its latest question carried no scope, not on an older one', async () => {
    fetchConversation.mockResolvedValue(
      conversationDetail({
        messages: [
          apiMessage({ _id: 'u1', content: 'What changed?', appliedFilters: { apps: [{ id: 'drive-1', name: 'Drive', nodeType: 'app', connector: 'DRIVE' }], kb: [] } }),
          apiMessage({ _id: 'b1', messageType: 'bot_response', content: 'One policy.' }),
          apiMessage({ _id: 'u2', content: 'And since?' }),
          apiMessage({ _id: 'b2', messageType: 'bot_response', content: 'Two policies.' }),
        ],
      }),
    );
    renderPage('conversationId=conv-1');
    await screen.findByText('Two policies.');
    expect(useChatStore.getState().settings.filters).toEqual({ apps: [], kb: [] });
  });

  describe('an agent chat reopens with the scope of its latest question', () => {
    const hosts = { apps: [], kb: [{ id: 'kb-1', name: 'Hosts', nodeType: 'app', connector: 'KB' }] };
    const open = async (latest: Partial<ConversationMessage>) => {
      getAgent.mockResolvedValue({ agent: AGENT_WITH_TOOLS, toolFullNames: [] });
      fetchAgentConversation.mockResolvedValue(
        conversationDetail({
          messages: [
            apiMessage({ _id: 'u1', content: 'Which hosts?', appliedFilters: hosts }),
            apiMessage({ _id: 'b1', messageType: 'bot_response', content: 'One host.' }),
            apiMessage({ _id: 'u2', content: 'And customers?', ...latest }),
            apiMessage({ _id: 'b2', messageType: 'bot_response', content: 'Two customers.' }),
          ],
        }),
      );
      renderPage('agentId=agent-a&conversationId=conv-1');
      await screen.findByText('Two customers.');
      await waitFor(() => expect(getAgent).toHaveBeenCalled());
      await act(async () => { await Promise.resolve(); });
    };

    it("the agent's own sources when it was sent with no scope, as an API caller sends it", async () => {
      await open({});
      expect(useChatStore.getState().agentKnowledgeScope).toBeNull();
    });

    it("the agent's own sources when it was stored with every list empty, as older API questions were", async () => {
      await open({ appliedFilters: { apps: [], kb: [], recordGroups: [], records: [], recordsExact: [] } });
      expect(useChatStore.getState().agentKnowledgeScope).toBeNull();
    });

    it("a card's reply sent with no scope keeps the scope of the question it answers", async () => {
      await open({ content: 'User selections: Hosts' });
      expect(useChatStore.getState().agentKnowledgeScope).toEqual({ apps: [], kb: ['kb-1'] });
    });

    it('its own narrowing when it had one, ids only included', async () => {
      await open({ appliedFilters: { apps: [], kb: [{ id: 'kb-2' } as never] } });
      expect(useChatStore.getState().agentKnowledgeScope).toEqual({ apps: [], kb: ['kb-2'] });
    });
  });

  it("hides the composer on a conversation someone shared with the user", async () => {
    fetchConversation.mockResolvedValue(conversationDetail({ isOwner: false }));
    renderPage('conversationId=conv-1');

    await screen.findByText('You get 25 days a year.');
    expect(screen.queryByRole('textbox', { name: 'Message composer' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Share' })).toBeNull();
  });

  it('shows no composer while an existing chat is still loading, so a recipient never sees it', async () => {
    let finishLoading!: (detail: ReturnType<typeof conversationDetail>) => void;
    fetchConversation.mockReturnValue(new Promise((resolve) => { finishLoading = resolve as typeof finishLoading; }));
    renderPage('conversationId=conv-1');

    await waitFor(() => expect(fetchConversation).toHaveBeenCalled());
    expect(screen.queryByRole('textbox', { name: 'Message composer' })).toBeNull();
    // Its empty box holds the place, so nothing moves when the chat arrives.
    expect(screen.getByTestId('composer-skeleton')).toBeTruthy();

    await act(async () => finishLoading(conversationDetail({ isOwner: false })));
    await screen.findByText('You get 25 days a year.');
    expect(screen.queryByTestId('composer-skeleton')).toBeNull();
    expect(screen.queryByRole('textbox', { name: 'Message composer' })).toBeNull();
  });

  it('shows the composer to the owner once their chat has loaded', async () => {
    let finishLoading!: (detail: ReturnType<typeof conversationDetail>) => void;
    fetchConversation.mockReturnValue(new Promise((resolve) => { finishLoading = resolve as typeof finishLoading; }));
    renderPage('conversationId=conv-1');

    await waitFor(() => expect(fetchConversation).toHaveBeenCalled());
    expect(screen.queryByRole('textbox', { name: 'Message composer' })).toBeNull();
    // Its empty box holds the place, so nothing moves when the chat arrives.
    expect(screen.getByTestId('composer-skeleton')).toBeTruthy();

    await act(async () => finishLoading(conversationDetail({ isOwner: true })));
    expect(await screen.findByRole('textbox', { name: 'Message composer' })).toBeTruthy();
    expect(screen.queryByTestId('composer-skeleton')).toBeNull();
  });

  describe('access views from the server', () => {
    it('a write-role access view still gets no composer when the user is not the owner', async () => {
      fetchConversation.mockResolvedValue(
        conversationDetail({ access: accessView('write', { isOwner: false }) }),
      );
      renderPage('conversationId=conv-1');

      await screen.findByText('You get 25 days a year.');
      expect(screen.queryByRole('textbox', { name: 'Message composer' })).toBeNull();
      expect(screen.queryByTestId('read-only-banner')).toBeNull();
      expect(screen.queryByRole('button', { name: 'Share' })).toBeNull();
    });

    it('the owner gets Share and no other access control', async () => {
      fetchConversation.mockResolvedValue(conversationDetail({ access: accessView('owner') }));
      renderPage('conversationId=conv-1');

      await screen.findByText('You get 25 days a year.');
      expect(await screen.findByRole('button', { name: 'Share' })).toBeTruthy();
      expect(screen.queryByRole('button', { name: 'Who can access this chat' })).toBeNull();
    });

    it('the owner keeps the composer and Share', async () => {
      fetchConversation.mockResolvedValue(conversationDetail({ access: accessView('owner') }));
      renderPage('conversationId=conv-1');

      await screen.findByText('You get 25 days a year.');
      expect(screen.getByRole('textbox', { name: 'Message composer' })).toBeTruthy();
      expect(await screen.findByRole('button', { name: 'Share' })).toBeTruthy();
      expect(createChatShareAdapter).toHaveBeenCalledWith('conv-1', undefined);
    });

    it('slot state the default access check ignores does not hide the composer', async () => {
      fetchConversation.mockResolvedValue(conversationDetail({ isOwner: true }));
      renderPage('conversationId=conv-1');
      await screen.findByText('You get 25 days a year.');

      act(() => {
        const { activeSlotId } = useChatStore.getState();
        useChatStore.getState().updateSlot(activeSlotId as string, { accessLost: true });
      });

      expect(screen.getByRole('textbox', { name: 'Message composer' })).toBeTruthy();
      expect(screen.queryByTestId('read-only-banner')).toBeNull();
    });
  });

  it("an extension's empty state gives way to its list in the middle of a word: the box stays, with its text and focus", async () => {
    const { chatSlots } = await import('@/config');
    let empty = true;
    const emptyState = vi.spyOn(chatSlots, 'useEmptyState').mockImplementation(() => (empty ? <p>Nobody wrote yet</p> : null));
    try {
      fetchConversation.mockResolvedValue(conversationDetail({ isOwner: true, messages: [] }));
      renderPage('conversationId=conv-1');
      await screen.findByText('Nobody wrote yet');
      const box = screen.getByRole<HTMLTextAreaElement>('textbox', { name: 'Message composer' });
      box.focus();
      box.value = 'please b';

      empty = false;
      act(() => {
        const { activeSlotId, updateSlot } = useChatStore.getState();
        updateSlot(activeSlotId as string, {
          messages: [{ id: 'n1', role: 'user', content: [{ type: 'text', text: 'I start: who comes?' }] }] as never,
        });
      });

      expect(screen.getByText('I start: who comes?')).toBeTruthy();
      expect(screen.queryByText('Nobody wrote yet')).toBeNull();
      expect(screen.getByRole('textbox', { name: 'Message composer' })).toBe(box);
      expect(box.value).toBe('please b');
      expect(document.activeElement).toBe(box);
    } finally {
      emptyState.mockRestore();
    }
  });

  it('lets the owner see who it is shared with and open sharing', async () => {
    const sharedWith = [{ userId: 'u2', accessLevel: 'read', _id: 's1' }];
    fetchConversation.mockResolvedValue(conversationDetail({ isOwner: true, sharedWith }));
    getSharedMembers.mockResolvedValue([
      { id: 'me', name: 'Asha Rao', isOwner: true, type: 'user', avatarUrl: '' },
      { id: 'u2', name: 'Ben Cho', isOwner: false, type: 'user', avatarUrl: '' },
    ]);
    renderPage('conversationId=conv-1');

    expect(await screen.findByText('Ben Cho')).toBeTruthy();
    expect(screen.queryByText('Asha Rao')).toBeNull();
    // The members come from the conversation already loaded, not a second download of it.
    expect(getSharedMembers).toHaveBeenCalledWith(sharedWith);
    expect(fetchConversation).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole('button', { name: 'Share' }));
    expect(screen.getByRole('dialog', { name: 'Share conversation' })).toBeTruthy();
  });

  describe('another chat shown while Share is open, as Back does on a phone', () => {
    const goTo = async (view: ReturnType<typeof renderPage>, id: string) => {
      searchParams = new URLSearchParams(`conversationId=${id}`);
      view.rerender(<Theme><ChatPage /></Theme>);
      await waitFor(() => {
        const { slots, activeSlotId } = useChatStore.getState();
        expect(slots[activeSlotId ?? '']?.convId).toBe(id);
      });
    };
    const openShare = async () => fireEvent.click(await screen.findByRole('button', { name: 'Share' }));
    const panel = () => screen.queryByRole('dialog', { name: 'Share conversation' });

    beforeEach(() => {
      fetchConversation.mockImplementation(async (id: string) => {
        const detail = conversationDetail({ isOwner: true });
        return { ...detail, conversation: { ...detail.conversation, id, title: id } };
      });
    });

    it('closes the panel: what is added next would go to the other chat', async () => {
      const view = renderPage('conversationId=conv-secret');
      await screen.findByRole('button', { name: 'Share' });
      await goTo(view, 'conv-party');
      await openShare();
      expect(panel()).toBeTruthy();

      await goTo(view, 'conv-secret');
      expect(panel()).toBeNull();
      // Nor does it open by itself on return.
      await goTo(view, 'conv-party');
      expect(panel()).toBeNull();
      await openShare();
      expect(panel()).toBeTruthy();
    });

    it('a share that is through only then puts nobody in the header of the other chat', async () => {
      const view = renderPage('conversationId=conv-party');
      await openShare();
      let answered!: () => void;
      getSharedMembers.mockReturnValueOnce(
        new Promise((resolve) => (answered = () => resolve([{ id: 'u2', name: 'Ben Cho', isOwner: false, type: 'user', avatarUrl: '' }]))),
      );
      fireEvent.click(screen.getByRole('button', { name: 'Add people' }));

      await goTo(view, 'conv-secret');
      await act(async () => answered());
      expect(screen.queryByText('Ben Cho')).toBeNull();
    });
  });

  describe("the project's access, in the Share panel", () => {
    const inProject = (isOwner = true) => {
      const detail = conversationDetail({ isOwner });
      return { ...detail, conversation: { ...detail.conversation, projectId: 'p1', projectVisibility: 'project' } };
    };
    const openShare = async () => {
      await screen.findByText('You get 25 days a year.');
      fireEvent.click(screen.getByRole('button', { name: 'Share' }));
    };
    beforeEach(() => useFeatureFlagsStore.setState({ flags: { ENABLE_PROJECTS: true } } as never));

    it('is there for the owner of a project chat', async () => {
      fetchConversation.mockResolvedValue(inProject());
      renderPage('conversationId=conv-1');
      await openShare();
      expect((await screen.findByRole('combobox', { name: 'People in this project' })).textContent).toBe('Can view');
    });

    it('is not there for a chat in no project', async () => {
      fetchConversation.mockResolvedValue(conversationDetail());
      renderPage('conversationId=conv-1');
      await openShare();
      await act(async () => {});
      expect(screen.getByRole('dialog', { name: 'Share conversation' }).childElementCount).toBe(0);
    });

    it('is not there for someone else, even one an edition lets share', async () => {
      const access = chatSlots.useChatAccess;
      const sharing = vi.spyOn(chatSlots, 'useChatAccess').mockImplementation((slotId) => ({ ...access(slotId), canShare: true }));
      fetchConversation.mockResolvedValue(inProject(false));
      renderPage('conversationId=conv-1');
      await openShare();
      await act(async () => {});
      expect(screen.getByRole('dialog', { name: 'Share conversation' }).childElementCount).toBe(0);
      cleanup();
      sharing.mockRestore();
    });
  });

  it('PR1-DK-1: no "Continue privately" while the server says the deployment cannot serve it', async () => {
    fetchConversation.mockResolvedValue(conversationDetail({ isOwner: false, isShared: true }));
    renderPage('conversationId=conv-1');
    await screen.findByText('You get 25 days a year.');
    expect(screen.queryByRole('button', { name: 'Continue privately' })).toBeNull();
  });

  it('UI-1: a participant who does not own a shared conversation can continue it privately', async () => {
    useFeatureFlagsStore.setState({ continuePrivately: true } as Partial<ReturnType<typeof useFeatureFlagsStore.getState>>);
    fetchConversation.mockResolvedValue(conversationDetail({ isOwner: false, isShared: true }));
    renderPage('conversationId=conv-1');

    const button = await screen.findByRole('button', { name: 'Continue privately' });
    expect(button.getAttribute('data-owner')).toBe('false');
  });

  it('UI-1: the owner of a shared conversation can too; a personal conversation offers nothing', async () => {
    useFeatureFlagsStore.setState({ continuePrivately: true } as Partial<ReturnType<typeof useFeatureFlagsStore.getState>>);
    fetchConversation.mockResolvedValue(conversationDetail({ isOwner: true, isShared: true }));
    renderPage('conversationId=conv-1');
    expect((await screen.findByRole('button', { name: 'Continue privately' })).getAttribute('data-owner')).toBe('true');
    cleanup();
    useChatStore.getState().reset();

    fetchConversation.mockResolvedValue(conversationDetail({ isOwner: true, isShared: false }));
    renderPage('conversationId=conv-1');
    await screen.findByText('You get 25 days a year.');
    expect(screen.queryByRole('button', { name: 'Continue privately' })).toBeNull();
  });

  it('QAFIX-4: the owner’s own conversation mounts the /fork confirmation, with no header button', async () => {
    useFeatureFlagsStore.setState({ continuePrivately: true } as Partial<ReturnType<typeof useFeatureFlagsStore.getState>>);
    fetchConversation.mockResolvedValue(conversationDetail({ isOwner: true, isShared: false }));
    renderPage('conversationId=conv-1');
    await screen.findByText('You get 25 days a year.');
    expect(screen.getByTestId('own-fork').getAttribute('data-agent')).toBe('');
    expect(screen.queryByRole('button', { name: 'Continue privately' })).toBeNull();
  });

  it('UI-3: continuing privately opens the copy and refreshes the conversation list', async () => {
    useFeatureFlagsStore.setState({ continuePrivately: true } as Partial<ReturnType<typeof useFeatureFlagsStore.getState>>);
    fetchConversation.mockResolvedValue(conversationDetail({ isOwner: false, isShared: true }));
    renderPage('conversationId=conv-1');
    const versionBefore = useChatStore.getState().conversationsVersion;

    fireEvent.click(await screen.findByRole('button', { name: 'Continue privately' }));

    expect(routerPush).toHaveBeenCalledWith('/chat/?conversationId=conv-copy');
    expect(useChatStore.getState().conversationsVersion).toBe(versionBefore + 1);
  });

  it('keeps who the conversation is shared with on its slot', async () => {
    const sharedWith = [{ userId: 'u2', accessLevel: 'read', _id: 's1' }];
    fetchConversation.mockResolvedValue(conversationDetail({ isOwner: true, sharedWith }));

    renderPage('conversationId=conv-1');

    await waitFor(() => {
      const state = useChatStore.getState();
      expect(state.slots[state.activeSlotId ?? '']?.sharedWith).toEqual(sharedWith);
    });
  });

  it('looks nobody up for the header of a chat shared with nobody', async () => {
    fetchConversation.mockResolvedValue(conversationDetail({ isOwner: true }));

    renderPage('conversationId=conv-1');

    expect(await screen.findByText('You get 25 days a year.')).toBeTruthy();
    expect(await screen.findByRole('button', { name: 'Share' })).toBeTruthy();
    expect(getSharedMembers).not.toHaveBeenCalled();
  });

  it('updates the header avatars after a share without fetching the conversation again', async () => {
    fetchConversation.mockResolvedValue(conversationDetail({ isOwner: true }));
    getSharedMembers.mockResolvedValue([{ id: 'u2', name: 'Ben Cho', isOwner: false, type: 'user', avatarUrl: '' }]);
    renderPage('conversationId=conv-1');
    expect(await screen.findByRole('button', { name: 'Share' })).toBeTruthy();

    // What the adapter does with the share answer.
    act(() => {
      const { activeSlotId, updateSlot } = useChatStore.getState();
      updateSlot(activeSlotId ?? '', { sharedWith: [{ userId: 'u2', accessLevel: 'read', _id: 's1' }] });
    });

    expect(await screen.findByText('Ben Cho')).toBeTruthy();
    expect(fetchConversation).toHaveBeenCalledTimes(1);
  });

  it('shows no members and makes no lookups for a viewer of a shared chat', async () => {
    const sharedWith = [{ userId: 'me', accessLevel: 'read', _id: 's1' }];
    fetchConversation.mockResolvedValue(conversationDetail({ isOwner: false, sharedWith }));

    renderPage('conversationId=conv-1');

    expect(await screen.findByText('You get 25 days a year.')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Share' })).toBeNull();
    expect(getSharedMembers).not.toHaveBeenCalled();
  });

  it("switching from an owned chat builds the new chat's members once, never the old one's", async () => {
    const sharedA = [{ userId: 'ua', accessLevel: 'read', _id: 'sa' }];
    const sharedB = [{ userId: 'ub', accessLevel: 'read', _id: 'sb' }];
    fetchConversation.mockImplementation(async (id: string) =>
      conversationDetail({ isOwner: true, sharedWith: id === 'conv-1' ? sharedA : sharedB }),
    );
    const { rerender } = renderPage('conversationId=conv-1');
    await waitFor(() => expect(getSharedMembers).toHaveBeenCalledWith(sharedA));
    getSharedMembers.mockClear();

    searchParams = new URLSearchParams('conversationId=conv-2');
    rerender(<Theme><ChatPage /></Theme>);

    await waitFor(() => expect(getSharedMembers).toHaveBeenCalledWith(sharedB));
    expect(getSharedMembers).toHaveBeenCalledTimes(1);
  });

  it('shows a single message when the server refuses to open the conversation', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    // What the shared API client does on an HTTP error: it shows its own
    // message, then rejects with the processed error.
    fetchConversation.mockImplementation(async () => {
      const failure = new AxiosError('Request failed with status code 500');
      failure.response = { status: 500, statusText: '', data: {}, headers: new AxiosHeaders(), config: { headers: new AxiosHeaders() } } as never;
      const processed = processError(failure as AxiosError<never>);
      showErrorToast(processed);
      throw processed;
    });

    renderPage('conversationId=conv-1');

    await waitFor(() => expect(fetchConversation).toHaveBeenCalled());
    await waitFor(() => expect(loader()).toBeNull());
    expect(toastError).toHaveBeenCalledTimes(1);
    expect(toastError.mock.calls[0][0]).toBe('Server error');
  });

  it('tells the user when the conversation cannot be read, instead of showing an empty chat', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    fetchConversation.mockRejectedValue(new TypeError("Cannot read properties of undefined (reading 'page')"));

    renderPage('conversationId=conv-1');

    await waitFor(() => expect(toastError).toHaveBeenCalledTimes(1));
    expect(toastError).toHaveBeenCalledWith(
      "We couldn't open this conversation. Refresh the page to try again.",
    );
    expect(loader()).toBeNull();
  });

  it('stays quiet about the conversation when the whole server is unreachable', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    useServicesHealthStore.setState({ apiServerReachable: false });
    fetchConversation.mockRejectedValue(new Error('Network Error'));

    renderPage('conversationId=conv-1');

    await waitFor(() => expect(fetchConversation).toHaveBeenCalled());
    await waitFor(() => expect(loader()).toBeNull());
    expect(toastError).not.toHaveBeenCalled();
  });

  describe('a load that fails and may pass', () => {
    const networkError = () => processError(new AxiosError('Network Error') as AxiosError<never>);
    const FAILED = "Couldn't load this chat";
    const openSlot = () => useChatStore.getState().slots[useChatStore.getState().activeSlotId as string];
    beforeEach(() => {
      vi.spyOn(console, 'error').mockImplementation(() => {});
    });

    it('the first: says so in place of the chat, without a toast, and opens it by itself', async () => {
      fetchConversation.mockRejectedValueOnce(networkError()).mockResolvedValue(conversationDetail());
      renderPage('conversationId=conv-1');

      expect(await screen.findByText(FAILED)).toBeTruthy();
      expect(screen.getByText('Check your connection and try again.')).toBeTruthy();
      expect(screen.getByRole('button', { name: 'Try again' })).toBeTruthy();
      expect(screen.queryByRole('list', { name: 'Messages' })).toBeNull();
      expect(fetchConversation).toHaveBeenCalledWith('conv-1', undefined, undefined, expect.objectContaining({ quietWhenTransient: true }));

      expect(await screen.findByText('You get 25 days a year.', {}, { timeout: 3_000 })).toBeTruthy();
      expect(screen.queryByText(FAILED)).toBeNull();
      expect(fetchConversation).toHaveBeenCalledTimes(2);
      expect(toastError).not.toHaveBeenCalled();
      expect(openSlot().failedLoad ?? null).toBeNull();
    });

    it('a busy server (429): says it is busy, not to check the connection, and opens it by itself (round 3)', async () => {
      const failure = new AxiosError('Too many requests');
      failure.response = { status: 429, statusText: '', data: {}, headers: new AxiosHeaders(), config: { headers: new AxiosHeaders() } } as never;
      fetchConversation.mockRejectedValueOnce(processError(failure as AxiosError<never>)).mockResolvedValue(conversationDetail());
      renderPage('conversationId=conv-1');

      expect(await screen.findByText(FAILED)).toBeTruthy();
      expect(screen.getByText('PipesHub is busy right now. Please try again in a few seconds.')).toBeTruthy();
      expect(screen.queryByText('Check your connection and try again.')).toBeNull();
      expect(await screen.findByText('You get 25 days a year.', {}, { timeout: 3_000 })).toBeTruthy();
    });

    it('the first of an agent chat, whose loader is the same', async () => {
      getAgent.mockResolvedValue({ agent: AGENT_WITH_TOOLS, toolFullNames: [] });
      fetchAgentConversation.mockRejectedValueOnce(networkError()).mockResolvedValue(conversationDetail());
      renderPage('agentId=agent-a&conversationId=conv-1');
      expect(await screen.findByText(FAILED)).toBeTruthy();
      expect(await screen.findByText('You get 25 days a year.', {}, { timeout: 3_000 })).toBeTruthy();
      expect(fetchAgentConversation).toHaveBeenCalledWith('agent-a', 'conv-1', expect.objectContaining({ quietWhenTransient: true }));
    });

    it('Try again tries at once, and is busy while it does', async () => {
      let answer: (v: ReturnType<typeof conversationDetail>) => void = () => {};
      fetchConversation.mockRejectedValueOnce(networkError()).mockImplementationOnce(() => new Promise((r) => { answer = r; }));
      renderPage('conversationId=conv-1');
      const button = (await screen.findByRole('button', { name: 'Try again' })) as HTMLButtonElement;
      fireEvent.click(button);
      await waitFor(() => expect(fetchConversation).toHaveBeenCalledTimes(2));
      expect((screen.getByRole('button', { name: /Try again/ }) as HTMLButtonElement).disabled).toBe(true);
      await act(async () => answer(conversationDetail()));
      expect(await screen.findByText('You get 25 days a year.')).toBeTruthy();
    });

    it('focus and online together bring one try forward, and no second while it is under way', async () => {
      let answer: (v: ReturnType<typeof conversationDetail>) => void = () => {};
      fetchConversation.mockRejectedValueOnce(networkError()).mockImplementationOnce(() => new Promise((r) => { answer = r; }));
      renderPage('conversationId=conv-1');
      await screen.findByText(FAILED);
      act(() => useChatStore.getState().updateSlot(useChatStore.getState().activeSlotId as string, { failedLoad: { count: 5, at: Date.now() - 5_000 } }));
      act(() => {
        window.dispatchEvent(new Event('online'));
        window.dispatchEvent(new Event('focus'));
      });
      await waitFor(() => expect(fetchConversation).toHaveBeenCalledTimes(2));
      act(() => { window.dispatchEvent(new Event('focus')); });
      await new Promise((r) => setTimeout(r, 50));
      expect(fetchConversation).toHaveBeenCalledTimes(2);
      // A notification about the chat meanwhile: what is under way is thrown away, and read once more after it.
      fetchConversation.mockResolvedValue(conversationDetail());
      await act(async () => useChatStore.getState().invalidateConversation('conv-1'));
      expect(fetchConversation).toHaveBeenCalledTimes(2);
      await act(async () => answer(conversationDetail()));
      expect(await screen.findByText('You get 25 days a year.')).toBeTruthy();
      expect(fetchConversation).toHaveBeenCalledTimes(3);
    });

    it('opens on coming back from another chat, not only on a window focus', async () => {
      fetchConversation.mockRejectedValueOnce(networkError()).mockImplementation(async () => conversationDetail());
      const view = renderPage('conversationId=conv-1');
      await screen.findByText(FAILED);
      searchParams = new URLSearchParams('');
      view.rerender(<Theme><ChatPage /></Theme>);
      expect(await screen.findByText('What do you want to explore today?')).toBeTruthy();
      await new Promise((r) => setTimeout(r, 1_300));
      expect(fetchConversation).toHaveBeenCalledTimes(1);

      searchParams = new URLSearchParams('conversationId=conv-1');
      view.rerender(<Theme><ChatPage /></Theme>);
      expect(await screen.findByText('You get 25 days a year.', {}, { timeout: 500 })).toBeTruthy();
      expect(fetchConversation).toHaveBeenCalledTimes(2);
    });

    it('a later one keeps the chat on screen, without a toast or a loader, and loads it again by itself', async () => {
      fetchConversation.mockResolvedValueOnce(conversationDetail());
      renderPage('conversationId=conv-1');
      expect(await screen.findByText('You get 25 days a year.')).toBeTruthy();

      let answer: (v: ReturnType<typeof conversationDetail>) => void = () => {};
      fetchConversation.mockRejectedValueOnce(networkError()).mockImplementationOnce(() => new Promise((r) => { answer = r; }));
      await act(async () => useChatStore.getState().invalidateConversation('conv-1'));
      expect(await screen.findByText('You get 25 days a year.')).toBeTruthy();
      await waitFor(() => expect(fetchConversation).toHaveBeenCalledTimes(3), { timeout: 3_000 });
      // The try under way: what is drawn stays drawn.
      expect(screen.getByText('You get 25 days a year.')).toBeTruthy();
      expect(screen.queryByText(FAILED)).toBeNull();
      expect(screen.queryByText('Loading')).toBeNull();

      await act(async () => answer(conversationDetail({ messages: [apiMessage({ _id: 'b1', messageType: 'bot_response', content: 'You get 30 days a year.' })] })));
      expect(await screen.findByText('You get 30 days a year.')).toBeTruthy();
      expect(toastError).not.toHaveBeenCalled();
    });

    it('one that answers while an answer is written here keeps its rows, and loads once that has ended', async () => {
      fetchConversation.mockResolvedValueOnce(conversationDetail());
      renderPage('conversationId=conv-1');
      await screen.findByText('You get 25 days a year.');
      let answer: (v: ReturnType<typeof conversationDetail>) => void = () => {};
      fetchConversation.mockImplementationOnce(() => new Promise((r) => { answer = r; }));
      await act(async () => useChatStore.getState().invalidateConversation('conv-1'));
      const id = useChatStore.getState().activeSlotId as string;
      const sent = [{ id: 'mine', role: 'user' as const, content: [{ type: 'text' as const, text: 'And sick days?' }] }];
      await act(async () => useChatStore.getState().updateSlot(id, { isStreaming: true, messages: sent }));
      await act(async () => answer(conversationDetail()));
      expect(await screen.findByText('And sick days?')).toBeTruthy();
      expect(openSlot().messages).toBe(sent);

      fetchConversation.mockResolvedValue(conversationDetail());
      await act(async () => useChatStore.getState().updateSlot(id, { isStreaming: false }));
      expect(await screen.findByText('You get 25 days a year.', {}, { timeout: 3_000 })).toBeTruthy();
    });

    it('one the server refused is not tried again: the page says the chat is not available, with New chat and no composer', async () => {
      fetchConversation.mockRejectedValue(httpFailure(404));
      renderPage('conversationId=conv-1');
      await waitFor(() => expect(fetchConversation).toHaveBeenCalledTimes(1));
      await new Promise((r) => setTimeout(r, 1_300));
      expect(fetchConversation).toHaveBeenCalledTimes(1);
      expect(screen.queryByText(FAILED)).toBeNull();
      expect(openSlot().failedLoad ?? null).toBeNull();
      expect(screen.getByRole('alert').textContent).toContain("This chat isn't available");
      expect(screen.queryByRole('textbox', { name: 'Message composer' })).toBeNull();
      expect(screen.queryByTestId('composer-skeleton')).toBeNull();

      const newChat = vi.fn();
      useCommandStore.getState().register('newChat', newChat);
      fireEvent.click(within(screen.getByRole('alert')).getByRole('button', { name: 'New chat' }));
      expect(newChat).toHaveBeenCalled();
    });

    it('one refused is asked for again when the chat is opened again', async () => {
      fetchConversation.mockRejectedValueOnce(httpFailure(403)).mockResolvedValue(conversationDetail());
      const view = renderPage('conversationId=conv-1');
      await screen.findByText("This chat isn't available");
      searchParams = new URLSearchParams('');
      view.rerender(<Theme><ChatPage /></Theme>);
      expect(await screen.findByText('What do you want to explore today?')).toBeTruthy();
      searchParams = new URLSearchParams('conversationId=conv-1');
      view.rerender(<Theme><ChatPage /></Theme>);
      expect(await screen.findByText('You get 25 days a year.')).toBeTruthy();
    });

    it('one refused after the chat was read keeps what is on screen', async () => {
      fetchConversation.mockResolvedValueOnce(conversationDetail()).mockRejectedValue(httpFailure(404));
      renderPage('conversationId=conv-1');
      await screen.findByText('You get 25 days a year.');
      await act(async () => useChatStore.getState().invalidateConversation('conv-1'));
      await waitFor(() => expect(fetchConversation).toHaveBeenCalledTimes(2));
      expect(screen.getByText('You get 25 days a year.')).toBeTruthy();
      expect(screen.queryByText("This chat isn't available")).toBeNull();
    });
  });

  it('reuses the already-loaded thread when the user comes back to it', async () => {
    fetchConversation.mockResolvedValue(conversationDetail());
    const view = renderPage('conversationId=conv-1');
    await screen.findByText('You get 25 days a year.');

    searchParams = new URLSearchParams('');
    view.rerender(<Theme><ChatPage /></Theme>);
    expect(await screen.findByText('What do you want to explore today?')).toBeTruthy();

    searchParams = new URLSearchParams('conversationId=conv-1');
    view.rerender(<Theme><ChatPage /></Theme>);

    expect(await screen.findByText('You get 25 days a year.')).toBeTruthy();
    expect(fetchConversation).toHaveBeenCalledTimes(1);
  });
});

describe('Chat page — keyboard shortcuts and the address bar', () => {
  it('opens and closes the chat search with Ctrl/Cmd+K', () => {
    renderPage();
    ctrl('k');
    expect(screen.getByRole('dialog', { name: 'Search chats' })).toBeTruthy();
    ctrl('k');
    expect(screen.queryByRole('dialog', { name: 'Search chats' })).toBeNull();
  });

  it('leaves the shortcuts alone while another dialog is open', () => {
    renderPage();
    const dialog = render(
      <Theme>
        <Dialog.Root open>
          <Dialog.Content aria-describedby={undefined}>
            <Dialog.Title>Send feedback</Dialog.Title>
          </Dialog.Content>
        </Dialog.Root>
      </Theme>,
    );
    ctrl('k');
    expect(screen.queryByRole('dialog', { name: 'Search chats' })).toBeNull();
    ctrl('K', true);
    ctrl('n');
    expect(routerReplace).not.toHaveBeenCalled();

    dialog.unmount();
    ctrl('k');
    expect(screen.getByRole('dialog', { name: 'Search chats' })).toBeTruthy();
  });

  describe('leaving a temporary chat', () => {
    const open = (regenerateMessageId: string | null) => {
      cancelStream.mockResolvedValue({ cancelled: true });
      purgeTemporaryConversation.mockResolvedValue(undefined);
      const store = useChatStore.getState();
      const id = store.createSlot('conv-temp');
      store.updateSlot(id, { isTemporaryChat: true, isStreaming: true, runId: 'run-1', regenerateMessageId });
      store.setActiveSlot(id);
    };
    const newChat = () => useCommandStore.getState().dispatch('newChat');

    it('stops an answer that is being regenerated, then deletes the chat', () => {
      renderPage();
      act(() => open('answer-1'));
      act(newChat);
      expect(cancelStream).toHaveBeenCalledWith('conv-temp', 'run-1', undefined);
      expect(purgeTemporaryConversation).toHaveBeenCalledWith('conv-temp');
      expect(cancelStream.mock.invocationCallOrder[0]).toBeLessThan(purgeTemporaryConversation.mock.invocationCallOrder[0]);
    });

    it('stops it too when the address moves to another chat', () => {
      fetchConversation.mockReturnValue(new Promise(() => undefined));
      act(() => open('answer-1'));
      renderPage('conversationId=conv-other');
      expect(cancelStream).toHaveBeenCalledWith('conv-temp', 'run-1', undefined);
      expect(purgeTemporaryConversation).toHaveBeenCalledWith('conv-temp');
    });

    it('leaves stopping the answer to the last question to the delete', () => {
      renderPage();
      act(() => open(null));
      act(newChat);
      expect(purgeTemporaryConversation).toHaveBeenCalledTimes(1);
      expect(cancelStream).not.toHaveBeenCalled();
    });
  });

  describe('temporary chats whose tab was closed', () => {
    const load = async (accessToken: string | null) => {
      useAuthStore.setState({ accessToken });
      markTemporaryChatPurgePending('conv-a');
      markTemporaryChatPurgePending('conv-b');
      purgeTemporaryConversation.mockReset().mockImplementation((id) => (id === 'conv-a' ? Promise.reject(new Error('offline')) : Promise.resolve()));
      renderPage();
      await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
    };
    afterEach(() => {
      useAuthStore.setState({ accessToken: null });
      ['conv-a', 'conv-b'].forEach(clearTemporaryChatPurgePending);
    });

    it('are deleted at the next load, and one whose delete fails keeps its mark', async () => {
      await load('token-1');
      expect(purgeTemporaryConversation.mock.calls).toEqual([['conv-a'], ['conv-b']]);
      expect(closedTemporaryChats()).toEqual(['conv-a']);
    });

    it('keep their marks while nobody is signed in', async () => {
      await load(null);
      expect(purgeTemporaryConversation).not.toHaveBeenCalled();
      expect(closedTemporaryChats()).toEqual(['conv-a', 'conv-b']);
    });
  });

  it('the temporary button changes nothing while an ordinary first question is on its way', () => {
    renderPage();
    const store = useChatStore.getState();
    const slotId = store.createSlot(null);
    act(() => { store.setActiveSlot(slotId); store.updateSlot(slotId, { sendPending: true }); });
    const press = () => fireEvent.click(screen.getByRole('button', { name: 'Start a temporary or incognito chat' }));
    press();
    expect(useChatStore.getState().slots[slotId].isTemporaryChat).toBeFalsy();
    expect(readTemporaryChatSession()).toBeNull();
    act(() => store.updateSlot(slotId, { sendPending: false }));
    press();
    expect(useChatStore.getState().slots[slotId].isTemporaryChat).toBe(true);
    expect(readTemporaryChatSession()).not.toBeNull();
  });

  describe('leaving a temporary chat before the server has named it', () => {
    let slotId = '';
    const open = (patch: { isStreaming?: boolean } = { isStreaming: true }) => {
      purgeTemporaryConversation.mockReset().mockResolvedValue(undefined);
      const store = useChatStore.getState();
      slotId = store.createSlot(null);
      store.updateSlot(slotId, { isTemporaryChat: true, messages: [{ id: 'q', role: 'user', content: [] }] as never, ...patch });
      store.setActiveSlot(slotId);
    };
    const close = () => fireEvent.click(screen.getByRole('button', { name: 'Close temporary chat' }));

    it.each([
      ['the close button', close],
      ['New chat', () => useCommandStore.getState().dispatch('newChat')],
    ])('%s leaves it at once and marks it for its deletion', (_name, leave) => {
      renderPage();
      act(() => open());
      act(leave);
      expect(useChatStore.getState().activeSlotId).toBeNull();
      expect(useChatStore.getState().slots[slotId].temporaryChatDeleted).toBe(true);
    });

    it('opening another chat does the same', () => {
      fetchConversation.mockReturnValue(new Promise(() => undefined));
      act(() => open());
      renderPage('conversationId=conv-other');
      expect(useChatStore.getState().slots[slotId].temporaryChatDeleted).toBe(true);
    });

    it('the close button also drops a first question that still waits for setup', () => {
      renderPage();
      act(() => open({ isStreaming: false }));
      act(() => {
        useChatStore.getState().updateSlot(slotId, { messages: [] });
        useSetupRequiredStore.getState().show(['llm'], { slotId, question: 'q' });
      });
      act(close);
      expect(useChatStore.getState().activeSlotId).toBeNull();
      expect(useSetupRequiredStore.getState().held).toBeNull();
    });

    it('the close button also leaves one whose first question failed', () => {
      renderPage();
      act(() => open({ isStreaming: false }));
      act(close);
      expect(useChatStore.getState().activeSlotId).toBeNull();
    });
  });

  it('opens the chat search when another part of the app asks for it', () => {
    renderPage();
    act(() => useCommandStore.getState().dispatch('openCommandPalette'));
    expect(screen.getByRole('dialog', { name: 'Search chats' })).toBeTruthy();
  });

  it('starts a new chat with Ctrl/Cmd+N and with Ctrl/Cmd+Shift+K', () => {
    renderPage();
    act(() => {
      const store = useChatStore.getState();
      const id = store.createSlot(null);
      store.updateSlot(id, {
        messages: [{ role: 'user', content: [{ type: 'text', text: 'Draft question' }] }],
      });
      store.setActiveSlot(id);
    });
    expect(screen.getByText('Draft question')).toBeTruthy();

    ctrl('n');
    expect(useChatStore.getState().activeSlotId).toBeNull();
    expect(routerReplace).toHaveBeenLastCalledWith('/chat/');
    expect(screen.getByText('What do you want to explore today?')).toBeTruthy();

    ctrl('K', true);
    expect(routerReplace).toHaveBeenCalledTimes(2);
  });

  it('keeps a new agent chat on the agent when starting over', () => {
    getAgent.mockResolvedValue({ agent: { name: 'Support Bot', toolsets: [] }, toolFullNames: [] });
    window.history.replaceState(null, '', '/chat/?agentId=agent-7');
    renderPage('agentId=agent-7');

    ctrl('n');

    expect(routerReplace).toHaveBeenLastCalledWith('/chat/?agentId=agent-7');
  });

  it('FIX-RAIL1: a New chat link leaves a first turn still answering running, and coming back shows it whole', async () => {
    let slotId = '';
    act(() => {
      const store = useChatStore.getState();
      slotId = store.createSlot(null);
      store.updateSlot(slotId, {
        isStreaming: true,
        messages: [{ role: 'user', content: [{ type: 'text', text: 'Still answering' }] }],
      });
      store.setActiveSlot(slotId);
      store.connectNewConversation(slotId, 'conv-live', 'Live chat');
    });
    const view = renderPage('conversationId=conv-live');
    expect(screen.getByText('Still answering')).toBeTruthy();

    // The new interface's New chat is a plain link to /chat/: no newChat command runs.
    searchParams = new URLSearchParams('');
    view.rerender(<Theme><ChatPage /></Theme>);

    expect(await screen.findByText('What do you want to explore today?')).toBeTruthy();
    expect(useChatStore.getState().activeSlotId).toBeNull();
    expect(useChatStore.getState().slots[slotId]).toMatchObject({ isStreaming: true, convId: 'conv-live' });
    expect(useChatStore.getState().conversations.map((c) => c.id)).toContain('conv-live');

    searchParams = new URLSearchParams('conversationId=conv-live');
    view.rerender(<Theme><ChatPage /></Theme>);
    expect(await screen.findByText('Still answering')).toBeTruthy();
    expect(useChatStore.getState().activeSlotId).toBe(slotId);
  });

  it('puts the new conversation id in the address bar once the server assigns it', async () => {
    renderPage();
    await act(() => new Promise<void>((r) => requestAnimationFrame(() => r())));

    let slotId = '';
    act(() => {
      const store = useChatStore.getState();
      slotId = store.createSlot(null);
      store.setActiveSlot(slotId);
    });
    act(() => useChatStore.getState().resolveSlotConvId(slotId, 'conv-new'));

    expect(window.location.pathname + window.location.search).toBe('/chat/?conversationId=conv-new');
  });
});

describe('Chat page — agent chats', () => {
  const CREATOR_ID = '507f1f77bcf86cd799439011';

  it("shows the agent's name, never who built it, and warns about tools that no longer exist", async () => {
    getAgent.mockResolvedValue({
      agent: {
        _key: 'agent-7',
        name: 'Support Bot',
        createdBy: CREATOR_ID,
        toolsets: [{ name: 'jira', tools: [{ name: 'jira.search', fullName: 'jira.search', deprecated: true }] }],
      },
      toolFullNames: ['jira.search'],
    });
    getUsersByIds.mockResolvedValue([{ userId: CREATOR_ID, name: 'Priya Shah', email: 'priya@acme.test' }]);

    renderPage('agentId=agent-7');

    expect(await screen.findByText('Support Bot')).toBeTruthy();
    // Who built an agent is on its own pages: nothing in its chats says so, and nothing looks it up.
    await waitFor(() => expect(toastError).toHaveBeenCalled());
    expect(screen.queryByText('Priya Shah')).toBeNull();
    expect(getUsersByIds).not.toHaveBeenCalled();
    expect(toastError).toHaveBeenCalledWith(
      'This agent has tools that are no longer available. Open the Agent Builder to remove them.',
      expect.objectContaining({ action: expect.objectContaining({ label: 'Open Agent Builder' }) }),
    );
    const { action } = toastError.mock.calls[0][1] as { action: { onClick: () => void } };
    action.onClick();
    expect(routerPush).toHaveBeenCalledWith('/agents/edit?agentKey=agent-7');
    expect(getAgent).toHaveBeenCalledTimes(1);
    expect(getAgent).toHaveBeenCalledWith('agent-7', { quiet: true });
    // The composer (`ChatInputWrapper`) loads the agent's models; the page no longer forces a second fetch.
    expect(fetchModelsForContext).not.toHaveBeenCalled();
  });

  it("greets with the agent's own starting message, line breaks kept", async () => {
    const startMessage = 'Hi, I know our leave policy.\nAsk me about days off.';
    getAgent.mockResolvedValue({ agent: { _key: 'agent-7', name: 'Leave helper', startMessage, toolsets: [] }, toolFullNames: [] });
    renderPage('agentId=agent-7');

    const greeting = await screen.findByText(/I know our leave policy/);
    expect(greeting.textContent).toBe(startMessage);
    expect(greeting.style.whiteSpace).toBe('pre-wrap');
    expect(screen.queryByText('What do you want to explore today?')).toBeNull();
  });

  it('reuses the loaded agent when the user comes back within 60 s', async () => {
    getAgent.mockResolvedValue({ agent: { _key: 'agent-7', name: 'Support Bot', toolsets: [] }, toolFullNames: [] });
    renderPage('agentId=agent-7');
    expect(await screen.findByText('Support Bot')).toBeTruthy();

    cleanup();
    useChatStore.getState().reset();
    renderPage('agentId=agent-7');

    expect(await screen.findByText('Support Bot')).toBeTruthy();
    expect(getAgent).toHaveBeenCalledTimes(1);
  });

  it('keeps the agent filled in when the agent sidebar mounts after the page', async () => {
    getAgent.mockResolvedValue({
      agent: { _key: 'agent-7', name: 'Support Bot', toolsets: [], knowledge: [] },
      toolFullNames: ['jira.search'],
    });
    renderPage('agentId=agent-7');
    expect(await screen.findByText('Support Bot')).toBeTruthy();

    act(() => useChatStore.getState().setAgentSidebarAgentId('agent-7'));

    expect(useChatStore.getState().agentContextDisplayName).toBe('Support Bot');
    expect(useChatStore.getState().agentToolCatalogFullNames).toEqual(['jira.search']);
    expect(useChatStore.getState().agentContextAccess).not.toBeNull();
    expect(getAgent).toHaveBeenCalledTimes(1);
  });

  it('fills a cached agent in once per open, with one API actions lookup, when the sidebar mounts alongside', async () => {
    useFeatureFlagsStore.setState({ flags: { ENABLE_API_TOOLSETS: true } } as Partial<ReturnType<typeof useFeatureFlagsStore.getState>>);
    getAgent.mockResolvedValue({
      agent: { _key: 'agent-7', name: 'Support Bot', toolsets: [], apiToolsetTools: [{ instanceId: 'i1', operationId: 'op' }] },
      toolFullNames: [],
    });
    // Stands in for the agent sidebar, which claims the agent from its own effect in the same commit.
    function AgentSidebarStandIn() {
      useEffect(() => {
        useChatStore.getState().setAgentSidebarAgentId('agent-7');
        return () => useChatStore.getState().setAgentSidebarAgentId(null);
      }, []);
      return null;
    }
    const openWithSidebar = () => {
      searchParams = new URLSearchParams('agentId=agent-7');
      return render(<Theme><AgentSidebarStandIn /><ChatPage /></Theme>);
    };

    openWithSidebar();
    expect(await screen.findByText('Support Bot')).toBeTruthy();
    await waitFor(() => expect(listInstances).toHaveBeenCalledTimes(1));
    cleanup();
    expect(useChatStore.getState().agentContextDisplayName).toBeNull();

    openWithSidebar();
    expect(await screen.findByText('Support Bot')).toBeTruthy();
    await act(async () => { await Promise.resolve(); });

    expect(listInstances).toHaveBeenCalledTimes(2);
    expect(getAgent).toHaveBeenCalledTimes(1);
  });

  it("drops the agent's fields when the user leaves the chat page", async () => {
    getAgent.mockResolvedValue({ agent: AGENT_WITH_TOOLS, toolFullNames: ['jira.search'] });
    renderPage('agentId=agent-a');
    await waitFor(() => expect(useChatStore.getState().agentChatToolGroups).toHaveLength(1));
    act(() => useChatStore.getState().setAgentKnowledgeScope({ apps: ['app-1'], kb: [] }));

    cleanup();

    const state = useChatStore.getState();
    expect(state.agentToolCatalogFullNames).toEqual([]);
    expect(state.agentChatToolGroups).toEqual([]);
    expect(state.agentKnowledgeScope).toBeNull();
    expect(state.agentDeprecatedToolNames).toEqual([]);
    expect(state.agentContextDisplayName).toBeNull();
    expect(state.agentContextAccess).toBeNull();
  });

  it('after the user fixes and saves the agent, coming back shows the saved agent and no stale warning', async () => {
    const withRemovedTool = {
      _key: 'agent-7',
      name: 'Support Bot',
      toolsets: [{ name: 'jira', tools: [{ name: 'jira.search', fullName: 'jira.search', deprecated: true }] }],
    };
    getAgent.mockResolvedValue({ agent: withRemovedTool, toolFullNames: ['jira.search'] });
    renderPage('agentId=agent-7');
    await waitFor(() => expect(toastError).toHaveBeenCalledTimes(1));
    cleanup();

    // The builder saves the agent without the removed tool.
    const saved = { ...withRemovedTool, name: 'Support Bot v2', toolsets: [] };
    act(() => refreshSwrKey(agentDetailKey('agent-7')));
    toastError.mockClear();
    getAgent.mockResolvedValue({ agent: saved, toolFullNames: [] });
    renderPage('agentId=agent-7');

    expect(await screen.findByText('Support Bot v2')).toBeTruthy();
    expect(screen.queryByText('Support Bot')).toBeNull();
    expect(toastError).not.toHaveBeenCalled();
    expect(useChatStore.getState().agentToolCatalogFullNames).toEqual([]);
  });

  it('a deleted agent whose chat is open is shown as gone, with no request and no error toast', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    getAgent.mockResolvedValue({ agent: { _key: 'agent-7', name: 'Support Bot', toolsets: [] }, toolFullNames: [] });
    renderPage('agentId=agent-7');
    expect(await screen.findByText('Support Bot')).toBeTruthy();

    // What AgentsApi.deleteAgent writes.
    act(() => writeSwrKey(agentDetailKey('agent-7'), { agent: null, toolFullNames: [] }));

    await waitFor(() => expect(useChatStore.getState().agentContextDisplayName).toBeNull());
    await act(async () => { await new Promise((r) => setTimeout(r, 20)); });
    expect(getAgent).toHaveBeenCalledTimes(1);
    expect(toastError).not.toHaveBeenCalled();
    expect(useChatStore.getState().agentContextAccess).toBeNull();
  });

  it("clears the previous agent's tools, knowledge and access while the next agent loads", async () => {
    getAgent.mockResolvedValueOnce({ agent: AGENT_WITH_TOOLS, toolFullNames: ['jira.search'] });
    const { rerender } = renderPage('agentId=agent-a');
    await waitFor(() => expect(useChatStore.getState().agentChatToolGroups).toHaveLength(1));
    expect(useChatStore.getState().agentContextAccess).not.toBeNull();

    getAgent.mockReturnValue(new Promise(() => {}));
    searchParams = new URLSearchParams('agentId=agent-b');
    rerender(<Theme><ChatPage /></Theme>);

    await waitFor(() => expect(useChatStore.getState().agentChatToolGroups).toEqual([]));
    const state = useChatStore.getState();
    expect(state.agentToolCatalogFullNames).toEqual([]);
    expect(state.agentKnowledgeDefaults).toEqual({ apps: [], kb: [] });
    expect(state.agentContextAccess).toBeNull();
    expect(state.agentContextDisplayName).toBeNull();
  });

  it('resets every agent field when the user leaves the agent for the main chat', async () => {
    getAgent.mockResolvedValue({ agent: AGENT_WITH_TOOLS, toolFullNames: ['jira.search'] });
    const { rerender } = renderPage('agentId=agent-a');
    await waitFor(() => expect(useChatStore.getState().agentChatToolGroups).toHaveLength(1));
    // What the user may have picked meanwhile.
    act(() => {
      useChatStore.getState().setAgentKnowledgeScope({ apps: ['app-1'], kb: [] });
      useChatStore.getState().setAgentStreamTools(['jira.search']);
    });

    searchParams = new URLSearchParams();
    rerender(<Theme><ChatPage /></Theme>);

    await waitFor(() => expect(useChatStore.getState().agentChatToolGroups).toEqual([]));
    const state = useChatStore.getState();
    expect(state.agentKnowledgeScope).toBeNull();
    expect(state.agentStreamTools).toBeNull();
    expect(state.agentToolCatalogFullNames).toEqual([]);
    expect(state.agentContextAccess).toBeNull();
    expect(state.agentContextDisplayName).toBeNull();
  });

  it('shows the new agent, never the previous one, when switching to an agent already loaded', async () => {
    getAgent.mockImplementation(async (id: string) => ({
      agent: { _key: id, name: id === 'agent-a' ? 'Agent A' : 'Agent B', toolsets: [] },
      toolFullNames: [],
    }));
    const { rerender } = renderPage('agentId=agent-b');
    expect(await screen.findByText('Agent B')).toBeTruthy();
    searchParams = new URLSearchParams('agentId=agent-a');
    rerender(<Theme><ChatPage /></Theme>);
    expect(await screen.findByText('Agent A')).toBeTruthy();

    searchParams = new URLSearchParams('agentId=agent-b');
    rerender(<Theme><ChatPage /></Theme>);

    expect(await screen.findByText('Agent B')).toBeTruthy();
    expect(screen.queryByText('Agent A')).toBeNull();
    expect(getAgent).toHaveBeenCalledTimes(2);
  });

  it('keeps the loaded agent when a later refresh fails with a server error, and drops it on a 403', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      getAgent.mockResolvedValue({ agent: { _key: 'agent-7', name: 'Support Bot', toolsets: [] }, toolFullNames: [] });
      renderPage('agentId=agent-7');
      expect(await screen.findByText('Support Bot')).toBeTruthy();
      cleanup();
      await act(async () => { await vi.advanceTimersByTimeAsync(61_000); });

      getAgent.mockRejectedValueOnce(httpFailure(500));
      renderPage('agentId=agent-7');
      await waitFor(() => expect(getAgent).toHaveBeenCalledTimes(2));
      await act(async () => { await vi.advanceTimersByTimeAsync(50); });
      expect(useChatStore.getState().agentContextDisplayName).toBe('Support Bot');
      cleanup();
      await act(async () => { await vi.advanceTimersByTimeAsync(61_000); });

      getAgent.mockRejectedValueOnce(httpFailure(403));
      renderPage('agentId=agent-7');
      await waitFor(() => expect(getAgent).toHaveBeenCalledTimes(3));
      await waitFor(() => expect(useChatStore.getState().agentContextDisplayName).toBeNull());
    } finally {
      vi.useRealTimers();
    }
  });

  it('opens an agent conversation through the agent API and offers sharing to its owner', async () => {
    getAgent.mockResolvedValue({ agent: { name: 'Support Bot', toolsets: [] }, toolFullNames: [] });
    fetchAgentConversation.mockResolvedValue(conversationDetail({ isOwner: true }));

    renderPage('agentId=agent-7&conversationId=conv-1');

    expect(await screen.findByText('You get 25 days a year.')).toBeTruthy();
    expect(fetchAgentConversation).toHaveBeenCalledWith('agent-7', 'conv-1', expect.anything());
    expect(fetchConversation).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: 'Share' })).toBeTruthy();
  });

  it('opens a shared agent conversation read-only: no Share button and no composer', async () => {
    getAgent.mockResolvedValue({ agent: { name: 'Support Bot', toolsets: [] }, toolFullNames: [] });
    fetchAgentConversation.mockResolvedValue(conversationDetail({ isOwner: false }));

    renderPage('agentId=agent-7&conversationId=conv-1');

    expect(await screen.findByText('You get 25 days a year.')).toBeTruthy();
    expect(fetchAgentConversation).toHaveBeenCalledWith('agent-7', 'conv-1', expect.anything());
    expect(screen.queryByRole('textbox', { name: 'Message composer' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Share' })).toBeNull();
    expect(getSharedMembers).not.toHaveBeenCalled();
  });

  it('does not raise an error toast when the agent of an opened chat cannot be loaded', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    getAgent.mockRejectedValue(httpFailure(404));
    fetchAgentConversation.mockResolvedValue(conversationDetail({ isOwner: false }));

    renderPage('agentId=agent-7&conversationId=conv-1');

    expect(await screen.findByText('You get 25 days a year.')).toBeTruthy();
    await waitFor(() => expect(getAgent).toHaveBeenCalledWith('agent-7', { quiet: true }));
    expect(toastError).not.toHaveBeenCalled();
  });

  it('still lets a new agent chat report an agent that cannot be loaded, once', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    // A gone agent (404) shows a not-found state instead of a toast; a failed load is reported.
    getAgent.mockRejectedValue(httpFailure(500));

    renderPage('agentId=agent-7');

    await waitFor(() => expect(toastError).toHaveBeenCalledTimes(1));
    // The sidebar resetting the agent fields re-runs the hydration, not the report.
    act(() => useChatStore.getState().setAgentSidebarAgentId('agent-7'));
    await act(async () => { await new Promise((r) => setTimeout(r, 20)); });
    expect(toastError).toHaveBeenCalledTimes(1);
  });

  it('a link to an agent that is gone shows a not-found state with a way back, not "Loading"', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    getAgent.mockRejectedValue({ type: 'NOT_FOUND', message: 'Agent not found', statusCode: 404 });

    renderPage('agentId=agent-gone');

    expect(await screen.findByText("This agent doesn't exist or you no longer have access")).toBeTruthy();
    expect(screen.queryByText('Loading…')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Back to chats' }));
    expect(routerReplace).toHaveBeenLastCalledWith('/chat/');
  });

  it('a server error is not reported as a missing agent', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    getAgent.mockRejectedValue({ type: 'SERVER_ERROR', message: 'Boom', statusCode: 500 });

    renderPage('agentId=agent-7');

    await waitFor(() => expect(getAgent).toHaveBeenCalled());
    expect(screen.queryByText("This agent doesn't exist or you no longer have access")).toBeNull();
  });

  it('marks the agent header read-only on a chat someone shared with the user', async () => {
    getAgent.mockRejectedValue(new Error('Request failed with status code 404'));
    fetchAgentConversation.mockResolvedValue(conversationDetail({ isOwner: false }));

    renderPage('agentId=agent-7&conversationId=conv-1');

    expect(await screen.findByText('You get 25 days a year.')).toBeTruthy();
    // Ownership is known only once the conversation has loaded; the header is up before that.
    await waitFor(() => {
      expect(screen.getByLabelText('Agent header').getAttribute('data-read-only')).toBe('true');
    });
  });

  describe('New chat from a read-only shared agent chat', () => {
    const CHAT = 'agentId=agent-7&conversationId=conv-1';

    async function openSharedChat() {
      fetchAgentConversation.mockResolvedValue(conversationDetail({ isOwner: false, access: accessView('read') }));
      window.history.replaceState(null, '', `/chat/?${CHAT}`);
      renderPage(CHAT);
      expect(await screen.findByText('You get 25 days a year.')).toBeTruthy();
      await waitFor(() => expect(getAgent).toHaveBeenCalledWith('agent-7', { quiet: true }));
      return screen.findByTestId('shared-read-only-note');
    }

    it('opens a plain new chat when the reader cannot open the agent, from the note and from ⌘N', async () => {
      vi.spyOn(console, 'error').mockImplementation(() => {});
      // The server answers 404 for an agent that is not the reader's to open.
      getAgent.mockRejectedValue(httpFailure(404));
      const note = await openSharedChat();
      await waitFor(() => expect(useChatStore.getState().agentContextDisplayName).toBeNull());

      fireEvent.click(within(note).getByRole('button', { name: 'New chat' }));
      expect(routerReplace).toHaveBeenLastCalledWith('/chat/');
      expect(window.location.search).toBe('');

      // The same page reached by the shortcut: the address still names the refused agent.
      window.history.replaceState(null, '', `/chat/?${CHAT}`);
      ctrl('n');
      expect(routerReplace).toHaveBeenLastCalledWith('/chat/');
    });

    it('treats a 403 for the agent the same way', async () => {
      vi.spyOn(console, 'error').mockImplementation(() => {});
      getAgent.mockRejectedValue(httpFailure(403));
      const note = await openSharedChat();
      await waitFor(() => expect(useChatStore.getState().agentContextDisplayName).toBeNull());

      fireEvent.click(within(note).getByRole('button', { name: 'New chat' }));
      expect(routerReplace).toHaveBeenLastCalledWith('/chat/');
    });

    it("keeps the agent's new chat when the reader can open the agent", async () => {
      getAgent.mockResolvedValue({ agent: { name: 'Support Bot', toolsets: [] }, toolFullNames: [] });
      const note = await openSharedChat();
      expect(await screen.findByText('Support Bot')).toBeTruthy();

      fireEvent.click(within(note).getByRole('button', { name: 'New chat' }));
      expect(routerReplace).toHaveBeenLastCalledWith('/chat/?agentId=agent-7');
    });

    it("keeps the agent's new chat when reading the agent failed for a server error", async () => {
      vi.spyOn(console, 'error').mockImplementation(() => {});
      getAgent.mockRejectedValue(httpFailure(500));
      const note = await openSharedChat();
      await waitFor(() => expect(useChatStore.getState().agentContextDisplayName).toBeNull());

      fireEvent.click(within(note).getByRole('button', { name: 'New chat' }));
      expect(routerReplace).toHaveBeenLastCalledWith('/chat/?agentId=agent-7');
    });
  });

  it('keeps the agent name and menu on a shared agent chat whose agent the user can open', async () => {
    getAgent.mockResolvedValue({ agent: { name: 'Support Bot', toolsets: [] }, toolFullNames: [] });
    fetchAgentConversation.mockResolvedValue(conversationDetail({ isOwner: false }));

    renderPage('agentId=agent-7&conversationId=conv-1');

    expect(await screen.findByText('Support Bot')).toBeTruthy();
  });

  it('leaves the agent header editable on the owner’s own agent chat', async () => {
    getAgent.mockResolvedValue({ agent: { name: 'Support Bot', toolsets: [] }, toolFullNames: [] });
    fetchAgentConversation.mockResolvedValue(conversationDetail({ isOwner: true }));

    renderPage('agentId=agent-7&conversationId=conv-1');

    expect(await screen.findByText('You get 25 days a year.')).toBeTruthy();
    expect(screen.getByLabelText('Agent header').getAttribute('data-read-only')).toBe('false');
  });

  it('QAFIX-4: /fork on the owner\'s own agent conversation forks through the agent and opens the copy under it', async () => {
    useFeatureFlagsStore.setState({ continuePrivately: true } as Partial<ReturnType<typeof useFeatureFlagsStore.getState>>);
    getAgent.mockResolvedValue({ agent: { name: 'Support Bot', toolsets: [] }, toolFullNames: [] });
    fetchAgentConversation.mockResolvedValue(conversationDetail({ isOwner: true }));
    renderPage('agentId=agent-7&conversationId=conv-1');
    await screen.findByText('You get 25 days a year.');

    const fork = screen.getByTestId('own-fork');
    expect(fork.getAttribute('data-agent')).toBe('agent-7');
    fireEvent.click(fork);
    expect(routerPush).toHaveBeenCalledWith('/chat/?agentId=agent-7&conversationId=conv-copy');
  });

  it('still opens the chat when the agent cannot be loaded', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    getAgent.mockRejectedValue(new Error('Request failed with status code 404'));

    renderPage('agentId=agent-7');

    await waitFor(() => expect(getAgent).toHaveBeenCalled());
    expect(screen.getByRole('textbox', { name: 'Message composer' })).toBeTruthy();
    expect(useChatStore.getState().agentContextDisplayName).toBeNull();
  });
});

describe('Chat page — projects and previews', () => {
  it("shows the project's name on a project's new chat and links to its settings", async () => {
    useFeatureFlagsStore.setState({ flags: { ENABLE_PROJECTS: true } } as Partial<ReturnType<typeof useFeatureFlagsStore.getState>>);
    getProject.mockResolvedValue({ id: 'p-1', name: 'Launch plan', color: '#f00' });

    renderPage('projectId=p-1');

    fireEvent.click(await screen.findByText('Launch plan'));
    expect(routerPush).toHaveBeenCalledWith('/projects/?projectId=p-1');
    expect(useChatStore.getState().activeProjectId).toBe('p-1');
  });

  it('says so when the project cannot be loaded', async () => {
    useFeatureFlagsStore.setState({ flags: { ENABLE_PROJECTS: true } } as Partial<ReturnType<typeof useFeatureFlagsStore.getState>>);
    getProject.mockRejectedValue(new Error('boom'));

    renderPage('projectId=p-1');

    await waitFor(() => expect(toastError).toHaveBeenCalledWith('Failed to load this project'));
  });

  it('treats a project deleted or left in this tab as gone: back to a plain chat, no toast, no request', async () => {
    useFeatureFlagsStore.setState({ flags: { ENABLE_PROJECTS: true } } as Partial<ReturnType<typeof useFeatureFlagsStore.getState>>);
    getProject.mockResolvedValue({ id: 'p-1', name: 'Launch plan', color: '#f00' });
    renderPage('projectId=p-1');
    expect(await screen.findByText('Launch plan')).toBeTruthy();
    cleanup();

    // What ProjectApi.remove and ProjectApi.leave write, within the window of that load.
    writeSwrKey(projectDetailKey('p-1'), null);
    renderPage('projectId=p-1');

    await waitFor(() => expect(routerReplace).toHaveBeenCalledWith('/chat/'));
    expect(toastError).not.toHaveBeenCalled();
    expect(getProject).toHaveBeenCalledTimes(1);
  });

  it.each([403, 404])('a project the person cannot open (%i): back to a plain chat, with no error toast', async (status) => {
    useFeatureFlagsStore.setState({ flags: { ENABLE_PROJECTS: true } } as Partial<ReturnType<typeof useFeatureFlagsStore.getState>>);
    getProject.mockRejectedValue(httpFailure(status));

    renderPage('projectId=p-1');

    await waitFor(() => expect(routerReplace).toHaveBeenCalledWith('/chat/'));
    await act(async () => { await new Promise((r) => setTimeout(r, 30)); });
    expect(toastError).not.toHaveBeenCalled();
  });

  it('reports each project that fails to load, not only the first', async () => {
    useFeatureFlagsStore.setState({ flags: { ENABLE_PROJECTS: true } } as Partial<ReturnType<typeof useFeatureFlagsStore.getState>>);
    getProject.mockRejectedValue(new Error('boom'));
    const { rerender } = renderPage('projectId=p-1');
    await waitFor(() => expect(toastError).toHaveBeenCalledTimes(1));

    searchParams = new URLSearchParams('projectId=p-2');
    rerender(<Theme><ChatPage /></Theme>);

    await waitFor(() => expect(toastError).toHaveBeenCalledTimes(2));
  });

  it('ignores the project in the address bar when projects are turned off', () => {
    renderPage('projectId=p-1');
    expect(getProject).not.toHaveBeenCalled();
    expect(screen.getByText('What do you want to explore today?')).toBeTruthy();
  });

  it('opens a cited file beside the chat and closes it again', async () => {
    renderPage();
    act(() =>
      useChatStore.setState({
        previewFile: { id: 'f1', name: 'handbook.pdf', url: '', type: 'application/pdf', size: 1 },
        previewMode: 'sidebar',
      } as Partial<ReturnType<typeof useChatStore.getState>>),
    );

    expect(screen.getByRole('complementary', { name: 'Preview panel' }).textContent).toContain('handbook.pdf');
    expect(screen.getByRole('separator', { name: 'Resize chat and preview panels' })).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: 'Close preview' }));
    // It slides out before it goes.
    expect(screen.getByRole('complementary', { name: 'Preview panel' }).textContent).toContain('handbook.pdf');
    await waitFor(() => expect(screen.queryByRole('complementary', { name: 'Preview panel' })).toBeNull());
  });

  it.each(['sidebar', 'fullscreen'] as const)('Escape closes the %s preview, unless something on top used the key', async (previewMode) => {
    renderPage();
    act(() =>
      useChatStore.setState({
        previewFile: { id: 'f1', name: 'handbook.pdf', url: '', type: 'application/pdf', size: 1 },
        previewMode,
      } as Partial<ReturnType<typeof useChatStore.getState>>),
    );
    const settle = () => act(() => new Promise<void>((resolve) => { setTimeout(resolve, 5); }));

    const onTop = (e: KeyboardEvent) => e.preventDefault();
    window.addEventListener('keydown', onTop);
    fireEvent.keyDown(document.body, { key: 'Escape' });
    await settle();
    window.removeEventListener('keydown', onTop);
    expect(useChatStore.getState().previewFile).not.toBeNull();

    fireEvent.keyDown(document.body, { key: 'Escape' });
    await settle();
    expect(useChatStore.getState().previewFile).toBeNull();
  });

  it('a Close in fullscreen right after leaving the docked pane does not mount the docked viewer again', () => {
    renderPage();
    const rangeSource = { length: 1, destroy: vi.fn() };
    act(() =>
      useChatStore.setState({
        previewFile: { id: 'f1', name: 'big.pdf', url: '', type: 'application/pdf', size: 1, rangeSource },
        previewMode: 'sidebar',
      } as Partial<ReturnType<typeof useChatStore.getState>>),
    );
    act(() => useChatStore.getState().setPreviewMode('fullscreen'));

    // Inside the docked pane's slide-out: the Close has destroyed the range source the docked viewer would read.
    act(() => useChatStore.getState().clearPreview());

    expect(screen.queryByLabelText('Fullscreen preview')).toBeNull();
    expect(screen.queryByRole('complementary', { name: 'Preview panel' })).toBeNull();
  });

  it('moving a range-read file to fullscreen leaves one viewer: the docked panel goes in the same render', () => {
    renderPage();
    const rangeSource = { length: 1, destroy: vi.fn() };
    act(() =>
      useChatStore.setState({
        previewFile: { id: 'f1', name: 'big.pdf', url: '', type: 'application/pdf', size: 1, rangeSource },
        previewMode: 'sidebar',
      } as Partial<ReturnType<typeof useChatStore.getState>>),
    );
    expect(screen.getByRole('complementary', { name: 'Preview panel' }).getAttribute('data-range-read')).toBe('yes');

    act(() => useChatStore.getState().setPreviewMode('fullscreen'));

    // No waiting for the slide-out: two viewers would share the file's one byte-range connection.
    expect(screen.getByLabelText('Fullscreen preview').textContent).toBe('big.pdf');
    expect(screen.queryByRole('complementary', { name: 'Preview panel' })).toBeNull();
  });

  it('shows the fullscreen preview when asked for it', () => {
    renderPage();
    act(() =>
      useChatStore.setState({
        previewFile: { id: 'f1', name: 'handbook.pdf', url: '', type: 'application/pdf', size: 1 },
        previewMode: 'fullscreen',
      } as Partial<ReturnType<typeof useChatStore.getState>>),
    );
    expect(screen.getByLabelText('Fullscreen preview').textContent).toBe('handbook.pdf');
  });
});

describe('Chat page — a project chat opens in its project', () => {
  const PROJECT = { _id: 'p-1', id: 'p-1', name: 'Launch plan', color: '#f00', isArchived: false };

  /** The chat's history as the server sends it, in `projectId` (or in none). */
  function chatIn(projectId: string | null, base = conversationDetail()) {
    return { ...base, conversation: { ...base.conversation, ...(projectId ? { projectId } : {}) } };
  }

  /** Opens the page at `/chat/?<params>`, the address bar included (the rewrite keeps what else it carries). */
  function openAt(params: string) {
    window.history.replaceState(null, '', `/chat/?${params}`);
    return renderPage(params);
  }

  /** What the app shows once the address it was moved to is followed. */
  function follow(rerender: (ui: React.ReactElement) => void, href: string) {
    searchParams = new URL(href, 'http://app.invalid').searchParams;
    rerender(<Theme><ChatPage /></Theme>);
  }

  beforeEach(() => {
    useFeatureFlagsStore.setState({ flags: { ENABLE_PROJECTS: true } } as Partial<ReturnType<typeof useFeatureFlagsStore.getState>>);
  });

  it('opens a project chat reached by a bare link in its project, replacing the address', async () => {
    fetchConversation.mockResolvedValue(chatIn('p-1'));
    getProject.mockResolvedValue(PROJECT);
    const entries = window.history.length;

    const { rerender } = openAt('conversationId=conv-1');

    expect(await screen.findByText('You get 25 days a year.')).toBeTruthy();
    await waitFor(() => expect(routerReplace).toHaveBeenCalledWith('/chat/?projectId=p-1&conversationId=conv-1'));
    expect(getProject).toHaveBeenCalledWith('p-1', expect.anything());
    expect(window.location.pathname + window.location.search).toBe('/chat/?projectId=p-1&conversationId=conv-1');
    // Replaced, never pushed: Back does not come back to the bare link.
    expect(routerPush).not.toHaveBeenCalled();
    expect(window.history.length).toBe(entries);

    follow(rerender, '/chat/?projectId=p-1&conversationId=conv-1');
    // The project's view: the page and its sidebar read the project from the address.
    await waitFor(() => expect(useChatStore.getState().activeProjectId).toBe('p-1'));
    expect(screen.getByText('You get 25 days a year.')).toBeTruthy();
    // The project's detail is read once: the view that follows uses the same read.
    expect(getProject).toHaveBeenCalledTimes(1);
    expect(routerReplace).toHaveBeenCalledTimes(1);
  });

  it('keeps every source off when an older latest question only names one, on a load and on coming back', async () => {
    const named = { apps: [{ id: 'kb-1', name: 'Specs', nodeType: 'app', connector: 'KB', mentioned: true }], kb: [] };
    fetchConversation.mockResolvedValue(
      chatIn(
        'p-1',
        conversationDetail({
          messages: [
            apiMessage({ _id: 'u1', content: 'What changed?', appliedFilters: { apps: [], kb: [] } }),
            apiMessage({ _id: 'b1', messageType: 'bot_response', content: 'One policy.' }),
            apiMessage({ _id: 'u2', content: 'And in @Specs?', appliedFilters: named }),
            apiMessage({ _id: 'b2', messageType: 'bot_response', content: 'Two policies.' }),
          ],
        }),
      ),
    );
    getProject.mockResolvedValue(PROJECT);
    const allOff = { apps: [], kb: [] };

    const { rerender } = openAt('projectId=p-1&conversationId=conv-1');
    await screen.findByText('Two policies.');
    await waitFor(() => expect(useChatStore.getState().projectKnowledgeScope).toEqual(allOff));

    follow(rerender, '/chat/?projectId=p-1');
    await waitFor(() => expect(screen.queryByText('Two policies.')).toBeNull());
    act(() => useChatStore.getState().setProjectKnowledgeScope(null));
    follow(rerender, '/chat/?projectId=p-1&conversationId=conv-1');
    await screen.findByText('Two policies.');
    await waitFor(() => expect(useChatStore.getState().projectKnowledgeScope).toEqual(allOff));
  });

  it('stays in the plain view for someone the project refuses, showing nothing of it', async () => {
    fetchConversation.mockResolvedValue(chatIn('p-1'));
    getProject.mockRejectedValue(httpFailure(403));

    openAt('conversationId=conv-1');

    expect(await screen.findByText('You get 25 days a year.')).toBeTruthy();
    await waitFor(() => expect(getProject).toHaveBeenCalledWith('p-1', expect.anything()));
    await act(async () => { await new Promise((r) => setTimeout(r, 20)); });
    expect(routerReplace).not.toHaveBeenCalled();
    expect(window.location.search).toBe('?conversationId=conv-1');
    expect(useChatStore.getState().activeProjectId).toBeNull();
    expect(toastError).not.toHaveBeenCalled();
    expect(getProject).toHaveBeenCalledTimes(1);
  });

  it('stays in the plain view when the project is gone (404)', async () => {
    fetchConversation.mockResolvedValue(chatIn('p-1'));
    getProject.mockRejectedValue(httpFailure(404));

    openAt('conversationId=conv-1');

    expect(await screen.findByText('You get 25 days a year.')).toBeTruthy();
    await waitFor(() => expect(getProject).toHaveBeenCalledTimes(1));
    await act(async () => { await new Promise((r) => setTimeout(r, 20)); });
    expect(routerReplace).not.toHaveBeenCalled();
    expect(window.location.search).toBe('?conversationId=conv-1');
    expect(screen.queryByText('Launch plan')).toBeNull();
    expect(toastError).not.toHaveBeenCalled();
  });

  it('opens a chat in an archived project in that project, as its members open it from the Projects page', async () => {
    fetchConversation.mockResolvedValue(chatIn('p-1'));
    getProject.mockResolvedValue({ ...PROJECT, isArchived: true });

    openAt('conversationId=conv-1');

    expect(await screen.findByText('You get 25 days a year.')).toBeTruthy();
    await waitFor(() => expect(routerReplace).toHaveBeenCalledWith('/chat/?projectId=p-1&conversationId=conv-1'));
    expect(toastError).not.toHaveBeenCalled();
  });

  it('with Projects turned off, asks for no project and never rewrites the address', async () => {
    useFeatureFlagsStore.setState({ flags: { ENABLE_PROJECTS: false } } as Partial<ReturnType<typeof useFeatureFlagsStore.getState>>);
    fetchConversation.mockResolvedValue(chatIn('p-1'));
    getProject.mockResolvedValue(PROJECT);

    openAt('conversationId=conv-1');

    expect(await screen.findByText('You get 25 days a year.')).toBeTruthy();
    await act(async () => { await new Promise((r) => setTimeout(r, 30)); });
    expect(routerReplace).not.toHaveBeenCalled();
    expect(window.location.search).toBe('?conversationId=conv-1');
    expect(useChatStore.getState().activeProjectId).toBeNull();
  });

  it('a 500 on the project a link names keeps the address and grants nothing: not read as no access', async () => {
    fetchConversation.mockResolvedValue(chatIn('p-1'));
    getProject.mockRejectedValue(httpFailure(500));

    openAt('projectId=p-1&conversationId=conv-1&messageId=m-7');

    expect(await screen.findByText('You get 25 days a year.')).toBeTruthy();
    await waitFor(() => expect(toastError).toHaveBeenCalledWith('Failed to load this project'));
    await act(async () => { await new Promise((r) => setTimeout(r, 30)); });
    expect(routerReplace).not.toHaveBeenCalled();
    expect(window.location.search).toBe('?projectId=p-1&conversationId=conv-1&messageId=m-7');
    // The plain view: no project scope, no project header.
    expect(useChatStore.getState().activeProjectId).toBeNull();
    expect(screen.queryByText('Launch plan')).toBeNull();
  });

  it('a link naming the chat’s project: neither the chat nor the project until its history and the project both say so, then the project', async () => {
    let answerProject: (p: unknown) => void = () => {};
    fetchConversation.mockResolvedValue(chatIn('p-1'));
    getProject.mockImplementation(() => new Promise((r) => { answerProject = r; }));
    const seen: (string | null)[] = [];
    const unsubscribe = useChatStore.subscribe((s, prev) => {
      if (s.activeProjectId !== prev.activeProjectId) seen.push(s.activeProjectId);
    });

    openAt('projectId=p-1&conversationId=conv-1');

    await waitFor(() => expect(Object.values(useChatStore.getState().slots).some((s) => s.convId === 'conv-1' && s.isInitialized)).toBe(true));
    await act(async () => { await new Promise((r) => setTimeout(r, 30)); });
    expect(screen.queryByText('You get 25 days a year.')).toBeNull();
    expect(useChatStore.getState().activeProjectId).toBeNull();
    expect(screen.queryByText('Launch plan')).toBeNull();

    await act(async () => { answerProject(PROJECT); });
    await waitFor(() => expect(useChatStore.getState().activeProjectId).toBe('p-1'));
    expect(await screen.findByText('You get 25 days a year.')).toBeTruthy();
    expect(seen).toEqual(['p-1']);
    expect(routerReplace).not.toHaveBeenCalled();
    unsubscribe();
  });

  it('leaves a chat in no project alone, and asks for no project', async () => {
    fetchConversation.mockResolvedValue(chatIn(null));

    openAt('conversationId=conv-1');

    expect(await screen.findByText('You get 25 days a year.')).toBeTruthy();
    await act(async () => { await new Promise((r) => setTimeout(r, 20)); });
    expect(getProject).not.toHaveBeenCalled();
    expect(routerReplace).not.toHaveBeenCalled();
    expect(window.location.search).toBe('?conversationId=conv-1');
  });

  it('drops the project of an old link whose chat is in none any more', async () => {
    fetchConversation.mockResolvedValue(chatIn(null));
    getProject.mockResolvedValue(PROJECT);

    openAt('projectId=p-1&conversationId=conv-1');

    expect(await screen.findByText('You get 25 days a year.')).toBeTruthy();
    await waitFor(() => expect(routerReplace).toHaveBeenCalledWith('/chat/?conversationId=conv-1'));
    expect(window.location.search).toBe('?conversationId=conv-1');
  });

  it('follows a move made in this tab: out of the project drops it, into another keeps the chat there', async () => {
    fetchConversation.mockResolvedValue(chatIn('p-1'));
    getProject.mockImplementation(async (id: string) => ({ ...PROJECT, _id: id, id, name: id === 'p-2' ? 'Ops' : 'Launch plan' }));

    const { rerender } = openAt('projectId=p-1&conversationId=conv-1');
    expect(await screen.findByText('You get 25 days a year.')).toBeTruthy();
    await waitFor(() => expect(getProject).toHaveBeenCalledWith('p-1', expect.anything()));
    expect(routerReplace).not.toHaveBeenCalled();

    // Moved out of its project from the row's menu while open. Whoever reads the chat from then on is told so.
    fetchConversation.mockResolvedValue(chatIn(null));
    act(() => useChatStore.getState().moveConversationToProject('conv-1', null));
    await waitFor(() => expect(routerReplace).toHaveBeenCalledWith('/chat/?conversationId=conv-1'));
    follow(rerender, '/chat/?conversationId=conv-1');

    // Moved into another project, then opened from that project's rail: it stays there.
    fetchConversation.mockResolvedValue(chatIn('p-2'));
    act(() => useChatStore.getState().moveConversationToProject('conv-1', 'p-2'));
    await waitFor(() => expect(routerReplace).toHaveBeenLastCalledWith('/chat/?projectId=p-2&conversationId=conv-1'));
    window.history.replaceState(null, '', '/chat/?projectId=p-2&conversationId=conv-1');
    follow(rerender, '/chat/?projectId=p-2&conversationId=conv-1');
    await waitFor(() => expect(useChatStore.getState().activeProjectId).toBe('p-2'));
    const calls = routerReplace.mock.calls.length;
    await act(async () => { await new Promise((r) => setTimeout(r, 20)); });
    expect(routerReplace).toHaveBeenCalledTimes(calls);
    // The history (a read that names no page) is loaded once.
    expect(fetchConversation.mock.calls.filter(([, page]) => page === undefined)).toHaveLength(1);
  });

  describe.each([
    ['p-1', 'p-2'],
    ['p-2', 'p-1'],
  ])('a chat moved from %s to %s while open', (from, to) => {
    const MODEL = { modelKey: 'k', modelName: 'gpt-x', modelFriendlyName: 'GPT-X' };
    const SAVED: Record<string, { internalSearch: boolean; webSearch: boolean; actions: boolean }> = {
      'p-1': { internalSearch: true, webSearch: true, actions: true },
      'p-2': { internalSearch: false, webSearch: false, actions: false },
    };

    /** Opens the chat in `from`, with sources and actions picked there, and moves it to `to`; returns its slot. */
    async function moved(): Promise<string> {
      const { settings } = useChatStore.getState();
      useChatStore.setState({
        settings: { ...settings, queryMode: 'agent', agentCapabilities: { internalSearch: false, webSearch: true, actions: true } },
        scopedAgentCapabilities: { [projectCapabilitiesKey('p-1')]: SAVED['p-1'], [projectCapabilitiesKey('p-2')]: SAVED['p-2'] },
      });
      wire.api = (await vi.importActual<typeof import('@/chat/api')>('@/chat/api')).ChatApi;
      // The run never answers: what was asked is all that is read.
      streamSSERequest.mockReturnValue(new Promise(() => {}));
      fetchConversation.mockResolvedValue(chatIn(from));
      getProject.mockImplementation(async (id: string) => ({
        ...PROJECT,
        _id: id,
        id,
        knowledgeScope: { apps: [`mail-${id}`, `wiki-${id}`], kb: [] },
        tools: [`tool.${id}`],
      }));
      const loaded = () => useChatStore.getState().projectScope?.projectId;

      const { rerender } = openAt(`projectId=${from}&conversationId=conv-1`);
      await waitFor(() => expect(loaded()).toBe(from));
      act(() => {
        useChatStore.getState().setProjectKnowledgeScope({ apps: [`mail-${from}`], kb: [] });
        useChatStore.getState().setProjectStreamTools([`tool.${from}`]);
      });

      fetchConversation.mockResolvedValue(chatIn(to));
      act(() => useChatStore.getState().moveConversationToProject('conv-1', to));
      const href = `/chat/?projectId=${to}&conversationId=conv-1`;
      await waitFor(() => expect(routerReplace).toHaveBeenLastCalledWith(href));
      window.history.replaceState(null, '', href);
      follow(rerender, href);
      await waitFor(() => expect(loaded()).toBe(to));
      return useChatStore.getState().activeSlotId as string;
    }

    /** The body of the one request sent, checked against the switches the message box shows. */
    async function sent(slotId: string): Promise<Record<string, unknown>> {
      await waitFor(() => expect(streamSSERequest).toHaveBeenCalledTimes(1));
      const body = streamSSERequest.mock.calls[0][1] as Record<string, unknown>;
      const state = useChatStore.getState();
      expect(body.agentCapabilities).toEqual(SAVED[to]);
      expect(body.agentCapabilities).toEqual(chatSwitches(state, state.slots[slotId]));
      // Nothing picked in the project it left goes along.
      expect(JSON.stringify(body)).not.toContain(from);
      expect(body).not.toHaveProperty('tools');
      return body;
    }

    it('sends the next question with the switches, the actions and the sources of the project it is in', async () => {
      const slotId = await moved();
      const message = { role: 'user', content: [{ type: 'text', text: 'And then?' }] };
      const { onNew } = buildExternalStoreConfig(slotId);
      act(() => {
        void onNew(message as unknown as Parameters<typeof onNew>[0]);
      });

      const body = await sent(slotId);
      expect(body).toMatchObject({
        query: 'And then?',
        appliedFilters: { apps: [{ id: `mail-${to}` }, { id: `wiki-${to}` }], kb: [] },
      });
    });

    it.each([
      ['Regenerate', undefined],
      ['an edited question', { query: 'How many this year?' }],
    ])('sends %s with the switches of the project it is in, and the sources the question was asked with', async (_name, edit) => {
      const slotId = await moved();
      act(() => {
        void streamRegenerateForSlot(slotId, 'b1', MODEL, { apps: ['asked-in'], kb: [] }, edit);
      });

      const body = await sent(slotId);
      expect(body.query).toBe(edit?.query);
      expect(body).toHaveProperty('filters.apps', ['asked-in']);
    });
  });

  it('a chat whose history could not be read asks with the switches saved for the project the address names', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    const off = { internalSearch: true, webSearch: false, actions: false };
    const { settings } = useChatStore.getState();
    useChatStore.setState({
      settings: { ...settings, queryMode: 'agent' },
      scopedAgentCapabilities: { [projectCapabilitiesKey('p-1')]: off },
    });
    fetchConversation.mockRejectedValue(new TypeError("Cannot read properties of undefined (reading 'page')"));
    getProject.mockResolvedValue(PROJECT);

    openAt('projectId=p-1&conversationId=conv-1');

    await waitFor(() => expect(toastError).toHaveBeenCalled());
    const slotId = useChatStore.getState().activeSlotId as string;
    await waitFor(() => expect(useChatStore.getState().slots[slotId].isInitialized).toBe(true));
    // The project's view stays closed, and nothing says the chat is in the project.
    expect(useChatStore.getState().activeProjectId).toBeNull();
    expect(useChatStore.getState().slots[slotId].projectId).toBeNull();
    expect(buildStreamChatRequestForSlot(slotId, 'And then?')?.agentCapabilities).toEqual(off);
  });

  it('a chat read again after it left its project elsewhere is in none', async () => {
    fetchConversation.mockResolvedValue(chatIn('p-1'));
    getProject.mockResolvedValue(PROJECT);
    const slot = () => useChatStore.getState().getSlotByConvId('conv-1')?.slot;
    openAt('projectId=p-1&conversationId=conv-1');
    await waitFor(() => expect(slot()?.projectId).toBe('p-1'));

    fetchConversation.mockResolvedValue(chatIn(null));
    act(() => useChatStore.getState().invalidateConversation('conv-1'));
    await waitFor(() => expect(slot()?.conversationProjectId).toBeNull());
    expect(slot()?.projectId).toBeNull();
  });

  it('keeps the + on Your chats’ choice of a private chat, though the page still draws the chat it left once more', async () => {
    fetchConversation.mockResolvedValue(chatIn('p-1'));
    getProject.mockResolvedValue({ ...PROJECT, _id: 'p-1', id: 'p-1' });
    const { rerender } = openAt('projectId=p-1&conversationId=conv-1');
    await waitFor(() => expect(useChatStore.getState().activeProjectId).toBe('p-1'));

    // What the + does; the router hands the page the new address a render later.
    act(() => {
      useChatStore.getState().clearActiveSlot();
      window.history.replaceState(null, '', '/chat/?projectId=p-1&onlyMe=1');
      useChatStore.setState({ onlyMeChatIn: 'p-1' });
    });
    follow(rerender, '/chat/?projectId=p-1&onlyMe=1');
    expect(useChatStore.getState().onlyMeChatIn).toBe('p-1');
    expect(useChatStore.getState().activeSlotId).toBeNull();

    // New chat above it asks for no such thing.
    act(() => useChatStore.getState().clearActiveSlot());
    follow(rerender, '/chat/?projectId=p-1');
    expect(useChatStore.getState().onlyMeChatIn).toBeNull();
  });

  it('a reload of that new chat is still a chat only its author can see', async () => {
    getProject.mockResolvedValue({ ...PROJECT, _id: 'p-1', id: 'p-1' });
    openAt('projectId=p-1&onlyMe=1');
    await waitFor(() => expect(useChatStore.getState().activeProjectId).toBe('p-1'));
    expect(useChatStore.getState().onlyMeChatIn).toBe('p-1');
  });

  it('corrects a wrong project in the address to the chat’s own', async () => {
    fetchConversation.mockResolvedValue(chatIn('p-1'));
    getProject.mockImplementation(async (id: string) => ({ ...PROJECT, _id: id, id, name: id === 'p-9' ? 'Old home' : 'Launch plan' }));

    openAt('projectId=p-9&conversationId=conv-1');

    await waitFor(() => expect(routerReplace).toHaveBeenCalledWith('/chat/?projectId=p-1&conversationId=conv-1'));
    expect(window.location.search).toBe('?projectId=p-1&conversationId=conv-1');
  });

  it('drops a wrong project from the address when the chat’s own refuses the viewer', async () => {
    fetchConversation.mockResolvedValue(chatIn('p-1'));
    getProject.mockImplementation(async (id: string) => {
      if (id === 'p-1') throw httpFailure(403);
      return { ...PROJECT, _id: id, id, name: 'Old home' };
    });

    openAt('projectId=p-9&conversationId=conv-1');

    await waitFor(() => expect(routerReplace).toHaveBeenCalledWith('/chat/?conversationId=conv-1'));
    expect(routerReplace).not.toHaveBeenCalledWith(expect.stringContaining('projectId=p-1'));
  });

  it('never puts an agent chat in a project', async () => {
    getAgent.mockResolvedValue({ agent: AGENT_WITH_TOOLS, toolFullNames: [] });
    fetchAgentConversation.mockResolvedValue(chatIn('p-1'));
    getProject.mockResolvedValue(PROJECT);

    openAt('agentId=agent-a&conversationId=conv-1');

    expect(await screen.findByText('You get 25 days a year.')).toBeTruthy();
    await act(async () => { await new Promise((r) => setTimeout(r, 20)); });
    // Another reader of the chat (a header) may look its stray project up; the page never moves it there.
    expect(routerReplace).not.toHaveBeenCalled();
    expect(window.location.search).toBe('?agentId=agent-a&conversationId=conv-1');
    expect(useChatStore.getState().activeProjectId).toBeNull();
  });

  it('never puts an agent chat reached by a bare link in a project', async () => {
    const base = conversationDetail();
    fetchConversation.mockResolvedValue({
      ...base,
      conversation: { ...base.conversation, sessionType: 'agent', agentKey: 'agent-a', projectId: 'p-1' },
    });
    getProject.mockResolvedValue(PROJECT);

    openAt('conversationId=conv-1');

    expect(await screen.findByText('You get 25 days a year.')).toBeTruthy();
    await act(async () => { await new Promise((r) => setTimeout(r, 20)); });
    expect(routerReplace).not.toHaveBeenCalled();
    expect(window.location.search).toBe('?conversationId=conv-1');
    expect(useChatStore.getState().activeProjectId).toBeNull();
  });

  it('does not carry the project of the chat being left to the next one opened', async () => {
    const other = { ...conversationDetail(), conversation: { ...conversationDetail().conversation, id: 'conv-2' } };
    fetchConversation.mockImplementation(async (id: string) => (id === 'conv-1' ? chatIn('p-1') : chatIn(null, other)));
    getProject.mockResolvedValue(PROJECT);
    const { rerender } = openAt('projectId=p-1&conversationId=conv-1');
    expect(await screen.findByText('You get 25 days a year.')).toBeTruthy();
    await waitFor(() => expect(getProject).toHaveBeenCalledTimes(1));

    window.history.replaceState(null, '', '/chat/?conversationId=conv-2');
    follow(rerender, '/chat/?conversationId=conv-2');

    await waitFor(() => expect(fetchConversation).toHaveBeenCalledWith('conv-2', undefined, undefined, expect.anything()));
    await act(async () => { await new Promise((r) => setTimeout(r, 30)); });
    expect(routerReplace).not.toHaveBeenCalled();
    expect(window.location.search).toBe('?conversationId=conv-2');
  });

  it('keeps the message and the other params when it adds the project', async () => {
    fetchConversation.mockResolvedValue(chatIn('p-1'));
    getProject.mockResolvedValue(PROJECT);

    openAt('conversationId=conv-1&messageId=m-7&orgId=o-1');

    await waitFor(() =>
      expect(routerReplace).toHaveBeenCalledWith('/chat/?projectId=p-1&conversationId=conv-1&messageId=m-7&orgId=o-1'),
    );
  });

  it('a link naming a project the viewer can’t open falls back to the plain view quietly, keeping the message', async () => {
    fetchConversation.mockResolvedValue(chatIn('p-1'));
    getProject.mockRejectedValue(httpFailure(403));

    openAt('projectId=p-1&conversationId=conv-1&messageId=m-7');

    await waitFor(() => expect(routerReplace).toHaveBeenCalledWith('/chat/?conversationId=conv-1&messageId=m-7'));
    expect(await screen.findByText('You get 25 days a year.')).toBeTruthy();
    expect(toastError).not.toHaveBeenCalled();
    expect(routerReplace).not.toHaveBeenCalledWith(expect.stringContaining('projectId'));
  });

  it("an old share notice's link (the toast's Open chat, the Inbox row) lands in the project", async () => {
    fetchConversation.mockResolvedValue(chatIn('p-1'));
    getProject.mockResolvedValue(PROJECT);

    // What `sharedChatLink` built before it named the project.
    openAt('conversationId=conv-1&orgId=o-1');

    await waitFor(() => expect(routerReplace).toHaveBeenCalledWith('/chat/?projectId=p-1&conversationId=conv-1&orgId=o-1'));
  });
});

describe('Chat page — search mode', () => {
  it('keeps the results view for a search that failed or found nothing', async () => {
    renderPage();
    await screen.findByText('What do you want to explore today?');

    act(() => {
      const store = useChatStore.getState();
      store.setMode('search');
      store.setSearchResults([], null, 'zzqxw qqq');
      store.setSearchError('Search is unavailable.');
    });

    expect(screen.getByText('Search results')).toBeTruthy();
  });
});

describe('Chat page — "Edit in chat"', () => {
  const attached = () => {
    const state = useChatStore.getState();
    return attachedDashboardOf(state, state.activeSlotId);
  };
  const flags = (on: boolean | null) =>
    useFeatureFlagsStore.setState({ flags: on === null ? null : { ENABLE_DASHBOARDS: on } } as Partial<ReturnType<typeof useFeatureFlagsStore.getState>>);

  it('opens a new chat about the dashboard of the address, once it is known that there are dashboards', () => {
    flags(null);
    const { unmount } = renderPage('dashboardId=d-1');
    expect(attached()).toBeNull();
    act(() => flags(true));
    expect(attached()).toBe('d-1');
    unmount();
    expect(attached()).toBeNull();
  });

  it.each([
    ['dashboards are off', 'dashboardId=d-1', false],
    ['the chat is an agent’s', 'dashboardId=d-1&agentId=agent-a', true],
    ['the chat exists', 'dashboardId=d-1&conversationId=conv-1', true],
    ['the address names none', 'dashboardId=%20', true],
  ])('is about none when %s', (_when, params, on) => {
    flags(on);
    fetchConversation.mockReturnValue(new Promise(() => {}));
    renderPage(params);
    expect(attached()).toBeNull();
  });

  // `null`: the person took it away here, and comes back from its page.
  it.each([null, 'd-0'])('a draft that is about %s goes by the address again', (before) => {
    flags(true);
    const slotId = useChatStore.getState().createSlot(null);
    act(() => {
      useChatStore.getState().updateSlot(slotId, { dashboardId: before });
      useChatStore.setState({ activeSlotId: slotId });
    });
    renderPage('dashboardId=d-1');
    expect(useChatStore.getState().activeSlotId).toBe(slotId);
    expect(attached()).toBe('d-1');
  });
});
