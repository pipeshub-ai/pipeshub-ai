/**
 * `buildStreamChatRequestForSlot` with the composer's "Answer only from" filters (TS-UIC-01).
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

// See reasoning-effort.test.ts: runtime.ts pulls in modules that hydrate auth from localStorage.
vi.mock('@/lib/store/auth-store', () => ({
  useAuthStore: { getState: () => ({ isHydrated: true }) },
  hydrateAuthStore: vi.fn(),
  LOGIN_NAVIGATION_EVENT: 'pipeshub:request-login-navigation',
}));

vi.mock('@/lib/api', () => ({
  apiClient: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn(), request: vi.fn() },
  default: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() },
  axiosFetcher: vi.fn(),
  publicFetcher: vi.fn(),
  configuredFetcher: vi.fn(),
  streamRequest: vi.fn(),
  createStreamController: vi.fn(),
  streamSSERequest: vi.fn(),
  processError: vi.fn(),
  ErrorType: {},
  isProcessedError: vi.fn(() => false),
  isRequestCancelledError: vi.fn(() => false),
  isSearchNoAccessibleDocumentsNotFound: vi.fn(() => false),
  SEARCH_ACCESSIBLE_RECORDS_NOT_FOUND_STATUS: 404,
  SEARCH_NO_ACCESSIBLE_DOCUMENTS_FRAGMENT: '',
  useMutation: vi.fn(),
  withToast: vi.fn(),
}));

function makeMemoryStorage(): Storage {
  const data = new Map<string, string>();
  return {
    getItem: (key: string) => (data.has(key) ? (data.get(key) as string) : null),
    setItem: (key: string, value: string) => data.set(key, String(value)),
    removeItem: (key: string) => {
      data.delete(key);
    },
    clear: () => data.clear(),
    key: (index: number) => Array.from(data.keys())[index] ?? null,
    get length() {
      return data.size;
    },
  };
}

Object.defineProperty(globalThis, 'localStorage', { value: makeMemoryStorage(), writable: true, configurable: true });
Object.defineProperty(window, 'localStorage', { value: globalThis.localStorage, writable: true, configurable: true });

const { useChatStore } = await import('../store');
const { buildStreamChatRequestForSlot } = await import('../runtime');
const { streamRegenerateForSlot } = await import('../streaming');
const { ChatApi } = await import('../api');
const { useComposerFiltersStore, NEW_CHAT_KEY, newChatKeyFor, toApiFilters, toAppliedFilters, turnComposerScope, fromAppliedFilters } =
  await import('../stores/composer-filters-store');
const { clearSessionCache } = await import('@/lib/api/session-cache');
await import('../stores/composer-filters-sync');
const { replayComposerFilters, noteQuestionsSentHere } = await import('../utils/restore-applied-filters');

const initialSettings = useChatStore.getState().settings;
const filters = () => useComposerFiltersStore.getState();
const priya = { id: 'u-priya', name: 'Priya Shah' };

function resetStore(queryMode: typeof initialSettings.queryMode = 'quick') {
  localStorage.clear();
  window.history.replaceState(null, '', '/chat');
  useChatStore.setState({ slots: {}, activeSlotId: null, settings: { ...initialSettings, queryMode } });
  useComposerFiltersStore.getState().reset();
  useChatStore.setState({ agentKnowledgeDefaults: { apps: [], kb: [] } });
}

beforeEach(() => resetStore());
afterEach(() => resetStore());

describe('buildStreamChatRequestForSlot with composer filters', () => {
  it('assistant request carries filters.people, and appliedFilters for replay', () => {
    const slotId = useChatStore.getState().createSlot('conv-1');
    filters().setPeople(slotId, [priya]);
    const request = buildStreamChatRequestForSlot(slotId, 'pricing');
    expect(request?.filters.people).toEqual([{ roles: ['author'], ids: ['u-priya'] }]);
    expect(request?.filters).not.toHaveProperty('types');
    expect(request).not.toHaveProperty('strictDates');
    expect(request?.appliedFilters).toMatchObject({
      apps: [],
      kb: [],
      people: [{ roles: ['author'], ids: ['u-priya'], labels: ['Priya Shah'] }],
    });
  });

  it('the same filters go with the next question, and a removed one does not (D5)', () => {
    const slotId = useChatStore.getState().createSlot('conv-1');
    filters().setPeople(slotId, [priya]);
    expect(buildStreamChatRequestForSlot(slotId, 'q1')?.filters.people).toHaveLength(1);
    expect(buildStreamChatRequestForSlot(slotId, 'q2')?.filters.people).toHaveLength(1);
    filters().setPeople(slotId, []);
    const third = buildStreamChatRequestForSlot(slotId, 'q3');
    expect(third?.filters.people).toBeUndefined();
    expect(third?.appliedFilters).toBeUndefined();
  });

  it('Try again resends the people the question was sent with, not what is set now', () => {
    const slotId = useChatStore.getState().createSlot('conv-1');
    filters().setPeople(slotId, [{ id: 'u-now', name: 'Someone Else' }]);
    const sentWith = {
      apps: [],
      kb: [],
      people: [{ roles: ['author'], ids: ['u-priya'], labels: ['Priya Shah'] }],
    };
    const request = buildStreamChatRequestForSlot(slotId, 'pricing', {
      role: 'user',
      content: [{ type: 'text', text: 'pricing' }],
      metadata: { custom: { resendFilters: sentWith } },
    });
    expect(request?.filters.people).toEqual([{ roles: ['author'], ids: ['u-priya'] }]);
    expect(request?.appliedFilters).toEqual(sentWith);
    expect(JSON.stringify(request)).not.toContain('u-now');
  });

  it('Try again names no source that is shown without its id, in the filters or in what is stored of them', () => {
    const slotId = useChatStore.getState().createSlot('conv-1');
    const open = { id: 'app-open', name: 'Drive', nodeType: 'app', connector: 'DRIVE' };
    const request = buildStreamChatRequestForSlot(slotId, 'pricing', {
      role: 'user',
      content: [{ type: 'text', text: 'pricing' }],
      metadata: { custom: { resendFilters: { apps: [open, { redacted: true, reason: 'no_access' }], kb: [] } } },
    });
    expect(request?.filters.apps).toEqual(['app-open']);
    expect(request?.appliedFilters).toEqual({ apps: [open], kb: [] });
  });

  it('another conversation sends none of them', () => {
    const a = useChatStore.getState().createSlot('conv-a');
    const b = useChatStore.getState().createSlot('conv-b');
    filters().setPeople(a, [priya]);
    expect(buildStreamChatRequestForSlot(b, 'q')?.filters.people).toBeUndefined();
  });

  it('agent request keeps its scope lists and adds people', () => {
    window.history.replaceState(null, '', '/chat?agentId=agent-1');
    const slotId = useChatStore.getState().createSlot('conv-1');
    useChatStore.getState().updateSlot(slotId, { threadAgentId: 'agent-1' });
    // An agent with knowledge offers the filters (one without has no internal search: see fix round 1).
    useChatStore.setState({ agentKnowledgeDefaults: { apps: ['conn-jira'], kb: [] } });
    filters().setPeople(slotId, [priya]);
    const request = buildStreamChatRequestForSlot(slotId, 'q');
    expect(request?.agentId).toBe('agent-1');
    expect(request?.filters).toMatchObject({ apps: ['conn-jira'], kb: [], people: [{ roles: ['author'], ids: ['u-priya'] }] });
    expect(request?.appliedFilters?.people?.[0].ids).toEqual(['u-priya']);
  });

  it("Try again in an agent chat resends a list the question left out as the agent's own sources of that kind", () => {
    window.history.replaceState(null, '', '/chat?agentId=agent-1');
    const slotId = useChatStore.getState().createSlot('conv-1');
    useChatStore.getState().updateSlot(slotId, { threadAgentId: 'agent-1' });
    useChatStore.setState({ agentKnowledgeDefaults: { apps: ['conn-jira'], kb: ['kb-9'] } });
    const request = buildStreamChatRequestForSlot(slotId, 'q', {
      role: 'user',
      content: [{ type: 'text', text: 'q' }],
      metadata: { custom: { resendFilters: { kb: [{ id: 'kb-1' }] } } },
    });
    expect(request?.filters).toMatchObject({ apps: ['conn-jira'], kb: ['kb-1'] });
  });

  it('web search sends no composer filters', () => {
    resetStore('web-search');
    const slotId = useChatStore.getState().createSlot('conv-1');
    filters().setPeople(slotId, [priya]);
    const request = buildStreamChatRequestForSlot(slotId, 'q');
    expect(request?.filters.people).toBeUndefined();
  });

  it('a new chat sends the filters set before its slot existed', () => {
    filters().setPeople(NEW_CHAT_KEY, [priya]);
    const slotId = useChatStore.getState().createSlot(null);
    filters().adoptNewChat(slotId);
    expect(buildStreamChatRequestForSlot(slotId, 'q')?.filters.people).toEqual([{ roles: ['author'], ids: ['u-priya'] }]);
  });
});

describe('streamRegenerateForSlot with the turn\'s composer filters', () => {
  const model = { modelKey: 'k', modelName: 'm', modelFriendlyName: 'M' };
  const people = [{ roles: ['author' as const], ids: ['u-priya'] }];

  async function regenerate(agentId: string | null, filters: Record<string, unknown> | null = { apps: [], kb: [], people }) {
    const assistant = vi.spyOn(ChatApi, 'streamRegenerate').mockResolvedValue(undefined);
    const agent = vi.spyOn(ChatApi, 'streamAgentRegenerate').mockResolvedValue(undefined);
    try {
      const slotId = useChatStore.getState().createSlot('conv-1');
      if (agentId) useChatStore.getState().updateSlot(slotId, { threadAgentId: agentId });
      await streamRegenerateForSlot(
        slotId,
        'msg-1',
        model,
        (filters ?? undefined) as never,
        { query: 'edited' },
      );
      return (agentId ? agent.mock.calls[0][4] : assistant.mock.calls[0][3]) as Record<string, unknown>;
    } finally {
      assistant.mockRestore();
      agent.mockRestore();
    }
  }

  it('an edited question in the assistant re-asks with people, and no date or type field', async () => {
    const request = await regenerate(null);
    expect(request.filters).toEqual({ apps: [], kb: [], people });
    expect(request).not.toHaveProperty('modifiedAfter');
    expect(request).not.toHaveProperty('strictDates');
  });

  it('an agent regenerate re-asks with people', async () => {
    const request = await regenerate('agent-1');
    expect(request.filters).toEqual({ apps: [], kb: [], people });
  });

  it("an agent regenerate of a question stored with no scope sends no filters, so the server runs the agent's own sources", async () => {
    // Before the agent has loaded its defaults are empty: sending them would search nothing.
    useChatStore.setState({ agentKnowledgeDefaults: { apps: [], kb: [] } });
    useChatStore.getState().setFilters({ apps: [], kb: [] });
    const request = await regenerate('agent-1', null);
    expect(request).not.toHaveProperty('filters');
  });
});

describe('fix round 1 (review S8)', () => {
  it("1: a session end drops the last user's filters: the next user sees none and sends none", () => {
    filters().setPeople(NEW_CHAT_KEY, [priya]);
    const old = useChatStore.getState().createSlot('conv-a');
    filters().setPeople(old, [priya]);

    clearSessionCache();

    expect(filters().bySlot).toEqual({});
    const slotId = useChatStore.getState().createSlot(null);
    filters().adoptNewChat(slotId);
    const request = buildStreamChatRequestForSlot(slotId, 'first question of user B');
    expect(request?.filters.people).toBeUndefined();
  });

  it("2: the assistant's new-chat filters do not reach agent B's new chat, nor come back", () => {
    filters().setNewChatContext({});
    filters().setPeople(filters().newChatKey, [priya]);
    const assistantKey = filters().newChatKey;

    filters().setNewChatContext({ agentId: 'agent-b' });
    expect(filters().newChatKey).toBe(newChatKeyFor({ agentId: 'agent-b' }));
    expect(filters().get(filters().newChatKey).people).toEqual([]);
    filters().onActiveKeyChange(assistantKey, filters().newChatKey);

    window.history.replaceState(null, '', '/chat?agentId=agent-b');
    useChatStore.setState({ agentKnowledgeDefaults: { apps: ['conn-jira'], kb: [] } });
    const slotId = useChatStore.getState().createSlot(null);
    useChatStore.getState().updateSlot(slotId, { threadAgentId: 'agent-b' });
    filters().adoptNewChat(slotId);
    expect(buildStreamChatRequestForSlot(slotId, 'q')?.filters.people).toBeUndefined();

    // Back in the assistant, its new chat starts empty too.
    filters().setNewChatContext({});
    filters().onActiveKeyChange(slotId, filters().newChatKey);
    expect(filters().get(filters().newChatKey).people).toEqual([]);
  });

  it('2: an agent without internal search hides the filters, so none are sent', () => {
    window.history.replaceState(null, '', '/chat?agentId=agent-x');
    const slotId = useChatStore.getState().createSlot('conv-x');
    useChatStore.getState().updateSlot(slotId, { threadAgentId: 'agent-x' });
    filters().setPeople(slotId, [priya]);
    const request = buildStreamChatRequestForSlot(slotId, 'q');
    expect(request?.filters.people).toBeUndefined();
    expect(request?.appliedFilters?.people).toBeUndefined();
  });

  it('4: at most 20 people per clause and labels of at most 200 characters, as the server allows', () => {
    const many = Array.from({ length: 21 }, (_, i) => ({ id: `p-${i}`, name: i === 0 ? 'x'.repeat(250) : `P ${i}` }));
    const f = { ...fromAppliedFilters(null), people: many };
    expect(toApiFilters(f).filters.people?.[0].ids).toHaveLength(20);
    const applied = toAppliedFilters(f);
    expect(applied.people?.[0].ids).toHaveLength(20);
    expect(applied.people?.[0].labels?.[0]).toHaveLength(200);
  });

  it('6: a clause with other or several roles is kept on resend and on replay, never widened', () => {
    const both = { roles: ['author', 'editor'], ids: ['p-1'], labels: ['Arjun Rao'] };
    const scope = turnComposerScope({ apps: [], kb: [], people: [both] } as never);
    expect(scope?.filters.people).toEqual([{ roles: ['author', 'editor'], ids: ['p-1'] }]);

    const slotId = useChatStore.getState().createSlot('conv-1');
    filters().replay(slotId, { apps: [], kb: [], people: [both] } as never);
    expect(buildStreamChatRequestForSlot(slotId, 'q')?.filters.people).toEqual([{ roles: ['author', 'editor'], ids: ['p-1'] }]);
  });

  it('6: a person stored without a name is never shown by id', () => {
    const f = fromAppliedFilters({ apps: [], kb: [], people: [{ roles: ['author'], ids: ['u-raw-id'] }] } as never);
    expect(f.people).toEqual([{ id: 'u-raw-id', name: '' }]);
  });

  it("6: an evicted slot's filters go with it", () => {
    const slotId = useChatStore.getState().createSlot('conv-1');
    filters().setPeople(slotId, [priya]);
    useChatStore.getState().evictSlot(slotId);
    expect(filters().bySlot[slotId]).toBeUndefined();
  });

  it('6: a refetch whose latest question is newer replays it; the same question does not undo local changes', () => {
    const slotId = useChatStore.getState().createSlot('conv-1');
    const asked = (id: string) => ({ apps: [], kb: [], people: [{ roles: ['author'], ids: [id], labels: [id] }] });
    filters().replay(slotId, asked('u-1') as never, 'm-1');
    filters().setPeople(slotId, [priya]);
    filters().replay(slotId, asked('u-1') as never, 'm-1');
    expect(filters().get(slotId).people).toEqual([priya]);
    filters().replay(slotId, asked('u-2') as never, 'm-2');
    expect(filters().get(slotId).people).toEqual([{ id: 'u-2', name: 'u-2' }]);
  });
});

describe('re-review round 1 (R1)', () => {
  it('a question sent from this device is not replayed again: a cleared Author stays cleared after a refetch', () => {
    const slotId = useChatStore.getState().createSlot('conv-1');
    const q1 = { _id: 'q1', messageType: 'user_query', appliedFilters: { apps: [], kb: [] } };
    replayComposerFilters(slotId, [q1] as never, () => true);

    // Q2 is asked here with Author X; its stored copy comes back with the answer.
    filters().setPeople(slotId, [priya]);
    const q2 = {
      _id: 'q2',
      messageType: 'user_query',
      appliedFilters: { apps: [], kb: [], people: [{ roles: ['author'], ids: ['u-priya'], labels: ['Priya Shah'] }] },
    };
    noteQuestionsSentHere(slotId, [q1, q2] as never, () => true);

    // The person clears X, then a refetch (invalidateConversation) loads the same latest question.
    filters().setPeople(slotId, []);
    replayComposerFilters(slotId, [q1, q2] as never, () => true);
    expect(filters().get(slotId).people).toEqual([]);

    // A newer question asked elsewhere still replays.
    const q3 = {
      _id: 'q3',
      messageType: 'user_query',
      appliedFilters: { apps: [], kb: [], people: [{ roles: ['author'], ids: ['u-3'], labels: ['Third'] }] },
    };
    replayComposerFilters(slotId, [q1, q2, q3] as never, () => true);
    expect(filters().get(slotId).people).toEqual([{ id: 'u-3', name: 'Third' }]);
  });
});

describe('the marking and the replay look at the same question', () => {
  it("another person's later question is not marked, so the viewer's own removed filter stays removed", () => {
    const slotId = useChatStore.getState().createSlot('conv-1');
    const own = (m: { _id?: string }) => m._id === 'x';
    const withPeople = (id: string) => ({ apps: [], kb: [], people: [{ roles: ['author'], ids: [id], labels: [id] }] });
    const x = { _id: 'x', messageType: 'user_query', appliedFilters: withPeople('u-x') };
    const y = { _id: 'y', messageType: 'user_query', appliedFilters: withPeople('u-y') };

    // The viewer asked X with a filter; a member asked Y before the answer landed; the viewer then removed the filter.
    filters().setPeople(slotId, [priya]);
    noteQuestionsSentHere(slotId, [x, y] as never, own);
    filters().setPeople(slotId, []);

    // The refetch replays the viewer's latest own question, X, which was marked: nothing comes back.
    replayComposerFilters(slotId, [x, y] as never, own);
    expect(filters().get(slotId).people).toEqual([]);
  });
});
