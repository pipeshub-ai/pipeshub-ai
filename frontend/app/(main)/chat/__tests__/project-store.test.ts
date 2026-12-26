/**
 * Unit tests for the Projects slice of `useChatStore` and its interaction
 * with `selectPendingForSidebar` (project-scoped pending rows) and
 * `buildStreamChatRequestForSlot` (projectId forwarding for new chats).
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';

vi.mock('@/lib/store/auth-store', () => ({
  useAuthStore: { getState: () => ({ isHydrated: true }) },
  hydrateAuthStore: vi.fn(),
  LOGIN_NAVIGATION_EVENT: 'pipeshub:request-login-navigation',
}));

vi.mock('@/lib/api', () => ({
  apiClient: {
    get: vi.fn(),
    post: vi.fn(),
    put: vi.fn(),
    patch: vi.fn(),
    delete: vi.fn(),
    request: vi.fn(),
  },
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

const { useChatStore, selectPendingForSidebar } = await import('../store');
const { buildStreamChatRequestForSlot } = await import('../runtime');
const { restoreAppliedFilters } = await import('../utils/restore-applied-filters');

const initialSettings = useChatStore.getState().settings;

function resetStore() {
  useChatStore.setState({
    slots: {},
    activeSlotId: null,
    projects: [],
    isProjectsLoading: false,
    projectsError: null,
    projectsVersion: 0,
    activeProjectId: null,
    addressProjectId: null,
    conversations: [],
    agentConversations: [],
    pendingConversations: {},
    projectScope: null,
    projectKnowledgeScope: null,
    projectKnowledgeScopeRestoredFor: null,
    projectStreamTools: null,
    universalAgentToolCatalogFullNames: [],
    universalAgentStreamTools: null,
    agentKnowledgeDefaults: { apps: [], kb: [] },
    settings: {
      ...initialSettings,
      selectedModels: {},
      defaultModels: {},
      reasoningEffort: {},
      availableModels: {},
    },
  });
}

beforeEach(() => resetStore());
afterEach(() => resetStore());

function makeProject(overrides: Partial<{ _id: string; name: string }> = {}) {
  return {
    _id: 'p1',
    orgId: 'org1',
    userId: 'u1',
    name: 'Q3 Plan',
    visibility: 'private' as const,
    chatSharing: 'private' as const,
    isPinned: false,
    isArchived: false,
    lastActivityAt: Date.now(),
    createdAt: new Date().toISOString(),
    updatedAt: new Date().toISOString(),
    role: 'owner' as const,
    conversationCount: 0,
    ...overrides,
  };
}

describe('projects slice — list actions', () => {
  it('setProjects replaces the list', () => {
    const p = makeProject();
    useChatStore.getState().setProjects([p]);
    expect(useChatStore.getState().projects).toEqual([p]);
  });

  it('upsertProjectInList inserts a new project at the front', () => {
    const existing = makeProject({ _id: 'p0', name: 'Existing' });
    useChatStore.getState().setProjects([existing]);
    const created = makeProject({ _id: 'p1', name: 'New' });
    useChatStore.getState().upsertProjectInList(created);
    expect(useChatStore.getState().projects.map((p) => p._id)).toEqual(['p1', 'p0']);
  });

  it('upsertProjectInList replaces an existing project in place', () => {
    const original = makeProject({ name: 'Original' });
    useChatStore.getState().setProjects([original]);
    const renamed = { ...original, name: 'Renamed' };
    useChatStore.getState().upsertProjectInList(renamed);
    expect(useChatStore.getState().projects).toEqual([renamed]);
  });

  it('removeProjectFromList removes only the matching project', () => {
    const p1 = makeProject({ _id: 'p1' });
    const p2 = makeProject({ _id: 'p2' });
    useChatStore.getState().setProjects([p1, p2]);
    useChatStore.getState().removeProjectFromList('p1');
    expect(useChatStore.getState().projects).toEqual([p2]);
  });

  it('bumpProjectsVersion increments the counter', () => {
    useChatStore.getState().bumpProjectsVersion();
    useChatStore.getState().bumpProjectsVersion();
    expect(useChatStore.getState().projectsVersion).toBe(2);
  });

  it('setActiveProjectId stores the current project scope', () => {
    useChatStore.getState().setActiveProjectId('p1');
    expect(useChatStore.getState().activeProjectId).toBe('p1');
    useChatStore.getState().setActiveProjectId(null);
    expect(useChatStore.getState().activeProjectId).toBeNull();
  });
});

describe('moveConversationToProject', () => {
  it('sets projectId on the matching row in both conversation lists', () => {
    useChatStore.setState({
      conversations: [{ id: 'c1', title: 'Chat 1', createdAt: '', updatedAt: '', isShared: false, sharedWith: [] }],
      agentConversations: [{ id: 'c2', title: 'Chat 2', createdAt: '', updatedAt: '', isShared: false, sharedWith: [] }],
    });
    useChatStore.getState().moveConversationToProject('c1', 'p1');
    useChatStore.getState().moveConversationToProject('c2', 'p1');
    expect(useChatStore.getState().conversations[0].projectId).toBe('p1');
    expect(useChatStore.getState().agentConversations[0].projectId).toBe('p1');
  });

  it('unsets projectId when passed null', () => {
    useChatStore.setState({
      conversations: [
        { id: 'c1', title: 'Chat 1', createdAt: '', updatedAt: '', isShared: false, sharedWith: [], projectId: 'p1' },
      ],
    });
    useChatStore.getState().moveConversationToProject('c1', null);
    expect(useChatStore.getState().conversations[0].projectId).toBeUndefined();
  });

  it('an open chat asks in the project it was moved to, or in none, though the page still holds the one it left', () => {
    const offIn2 = { internalSearch: true, webSearch: false, actions: false };
    const { settings } = useChatStore.getState();
    useChatStore.setState({
      settings: { ...settings, queryMode: 'agent' },
      scopedAgentCapabilities: { 'project:p1': { internalSearch: false, webSearch: true }, 'project:p2': offIn2 },
      activeProjectId: 'p1',
      addressProjectId: 'p1',
    });
    const slotId = useChatStore.getState().createSlot('c1');
    useChatStore.getState().confirmChatProject('c1', 'p1', 1);
    useChatStore.getState().setProjectScope(makeScope({ toolCatalogFullNames: ['i1:slack.send', 'i1:slack.read'] }));
    useChatStore.getState().setProjectKnowledgeScope({ apps: [], kb: ['kb-1'] });
    useChatStore.getState().setProjectStreamTools(['i1:slack.read']);
    const ask = () => buildStreamChatRequestForSlot(slotId, 'hello')!;
    const slot = () => useChatStore.getState().slots[slotId];
    expect(ask()).toMatchObject({
      filters: { apps: [], kb: ['kb-1'] },
      agentStreamTools: ['slack.read'],
      agentCapabilities: { internalSearch: false, webSearch: true },
    });

    useChatStore.getState().moveConversationToProject('c1', 'p2');
    expect(slot()).toMatchObject({ projectId: 'p2', conversationProjectId: 'p2' });
    expect(ask()).toMatchObject({ filters: { apps: [], kb: [] }, agentCapabilities: offIn2 });
    expect(ask()).not.toHaveProperty('agentStreamTools');

    useChatStore.getState().moveConversationToProject('c1', null);
    expect(slot()).toMatchObject({ projectId: null, conversationProjectId: null });
    expect(ask()).toMatchObject({ filters: { apps: [], kb: [] }, agentCapabilities: settings.agentCapabilities });
    expect(ask()).not.toHaveProperty('agentStreamTools');
  });

  it('leaves non-matching rows untouched', () => {
    useChatStore.setState({
      conversations: [
        { id: 'c1', title: 'Chat 1', createdAt: '', updatedAt: '', isShared: false, sharedWith: [] },
        { id: 'c2', title: 'Chat 2', createdAt: '', updatedAt: '', isShared: false, sharedWith: [] },
      ],
    });
    useChatStore.getState().moveConversationToProject('c1', 'p1');
    expect(useChatStore.getState().conversations[1].projectId).toBeUndefined();
  });
});

describe('selectPendingForSidebar — project scope', () => {
  function makePending(slotId: string) {
    return { slotId, title: null, isGenerating: true, createdAt: Date.now() };
  }

  it('excludes a project-linked new chat from the global (main sidebar) scope', () => {
    const slotId = useChatStore.getState().createSlot(null);
    useChatStore.getState().updateSlot(slotId, { projectId: 'p1' });
    const pending = { [slotId]: makePending(slotId) };
    const slots = useChatStore.getState().slots;
    const result = selectPendingForSidebar(pending, slots, new Set(), 'global');
    expect(result).toEqual([]);
  });

  it('includes a project-linked new chat in that project scope only', () => {
    const slotId = useChatStore.getState().createSlot(null);
    useChatStore.getState().updateSlot(slotId, { projectId: 'p1' });
    const pending = { [slotId]: makePending(slotId) };
    const slots = useChatStore.getState().slots;

    expect(selectPendingForSidebar(pending, slots, new Set(), { projectId: 'p1' })).toHaveLength(1);
    expect(selectPendingForSidebar(pending, slots, new Set(), { projectId: 'p2' })).toEqual([]);
  });

  it('still isolates agent-scoped pending rows from project scope', () => {
    const slotId = useChatStore.getState().createSlot(null);
    useChatStore.getState().updateSlot(slotId, { threadAgentId: 'a1' });
    const pending = { [slotId]: makePending(slotId) };
    const slots = useChatStore.getState().slots;

    expect(selectPendingForSidebar(pending, slots, new Set(), { projectId: 'p1' })).toEqual([]);
    expect(selectPendingForSidebar(pending, slots, new Set(), { agentId: 'a1' })).toHaveLength(1);
  });
});

describe('buildStreamChatRequestForSlot — projectId forwarding', () => {
  it('includes projectId for a brand-new conversation in a project', () => {
    const slotId = useChatStore.getState().createSlot(null);
    useChatStore.getState().updateSlot(slotId, { projectId: 'p1' });
    const request = buildStreamChatRequestForSlot(slotId, 'hello');
    expect(request?.projectId).toBe('p1');
  });

  it('omits projectId once the slot has a real conversationId (existing session is the source of truth)', () => {
    const slotId = useChatStore.getState().createSlot('c1');
    useChatStore.getState().updateSlot(slotId, { projectId: 'p1' });
    const request = buildStreamChatRequestForSlot(slotId, 'hello');
    expect(request).not.toHaveProperty('projectId');
  });

  it('omits projectId when the slot has none', () => {
    const slotId = useChatStore.getState().createSlot(null);
    const request = buildStreamChatRequestForSlot(slotId, 'hello');
    expect(request).not.toHaveProperty('projectId');
  });
});

function makeScope(overrides: Partial<import('../store').ProjectChatScope> = {}): import('../store').ProjectChatScope {
  return {
    projectId: 'p1',
    connectors: [{ id: 'app-1', label: 'Slack', connectorKind: 'SLACK' }],
    knowledgeCollectionRows: [{ id: 'kb-1', name: 'Specs', sourceType: 'KB' }],
    knowledgeDefaults: { apps: ['app-1'], kb: ['kb-1'] },
    toolGroups: [{ label: 'Slack', fullNames: ['i1:slack.send'], toolsetSlug: 'slack', instanceId: 'i1' }],
    mcpGroups: [],
    toolCatalogFullNames: ['i1:slack.send'],
    ...overrides,
  };
}

describe('setProjectScope', () => {
  it('seeds the collection name/meta caches so pills resolve labels', () => {
    useChatStore.getState().setProjectScope(makeScope());
    const s = useChatStore.getState();
    expect(s.collectionNamesCache['app-1']).toBe('Slack');
    expect(s.collectionMetaCache['app-1']).toEqual({ name: 'Slack', nodeType: 'app', connector: 'SLACK' });
    expect(s.collectionMetaCache['kb-1']).toEqual({ name: 'Specs', nodeType: 'recordGroup', connector: 'KB' });
  });

  it('starts a different project with no per-turn narrowing', () => {
    useChatStore.getState().setProjectScope(makeScope());
    useChatStore.getState().setProjectKnowledgeScope({ apps: [], kb: ['kb-1'] });
    useChatStore.getState().setProjectStreamTools([]);
    useChatStore.getState().setProjectScope(makeScope({ projectId: 'p2' }));
    expect(useChatStore.getState().projectKnowledgeScope).toBeNull();
    expect(useChatStore.getState().projectStreamTools).toBeNull();
  });

  it('keeps per-turn narrowing on a same-project re-hydrate, pruning ids that left the allow-list', () => {
    useChatStore.getState().setProjectScope(
      makeScope({
        knowledgeDefaults: { apps: ['app-1', 'app-2'], kb: ['kb-1'] },
        toolCatalogFullNames: ['i1:slack.send', 'i1:slack.read'],
      })
    );
    useChatStore.getState().setProjectKnowledgeScope({ apps: ['app-2'], kb: ['kb-1'] });
    useChatStore.getState().setProjectStreamTools(['i1:slack.read']);
    // Settings saved: app-2 and slack.read removed from the project.
    useChatStore.getState().setProjectScope(makeScope());
    expect(useChatStore.getState().projectKnowledgeScope).toEqual({ apps: [], kb: ['kb-1'] });
    expect(useChatStore.getState().projectStreamTools).toEqual([]);
  });

  it('keeps a folder or record narrowing when the same project re-hydrates unchanged', () => {
    useChatStore.getState().setProjectScope(makeScope());
    const narrowed = { apps: [], kb: [], recordGroups: ['rg-1'], records: ['folder-1'] };
    useChatStore.getState().setProjectKnowledgeScope(narrowed);
    // A pending project chat resolved: the project is refetched and hydrated again.
    useChatStore.getState().setProjectScope(makeScope());
    expect(useChatStore.getState().projectKnowledgeScope).toEqual(narrowed);
  });

  it('drops a folder or record narrowing when the project knowledge scope changed', () => {
    useChatStore.getState().setProjectScope(makeScope());
    useChatStore.getState().setProjectKnowledgeScope({ apps: [], kb: [], records: ['folder-1'] });
    useChatStore.getState().setProjectScope(makeScope({ knowledgeDefaults: { apps: ['app-1'], kb: [] } }));
    expect(useChatStore.getState().projectKnowledgeScope).toBeNull();
  });

  it("keeps a reopened conversation's scope through the project's first hydration", () => {
    const restored = { apps: [], kb: [], records: ['folder-1'] };
    useChatStore.getState().restoreProjectKnowledgeScope('p1', restored);
    useChatStore.getState().setProjectScope(makeScope());
    expect(useChatStore.getState().projectKnowledgeScope).toEqual(restored);
    // The catalog arrives: a second hydration of the same project keeps it too.
    useChatStore.getState().setProjectScope(makeScope());
    expect(useChatStore.getState().projectKnowledgeScope).toEqual(restored);
  });

  it("keeps a reopened conversation's scope of records picked alone, with nothing under them", () => {
    const restored = { apps: [], kb: [], recordsExact: ['folder-1'] };
    useChatStore.getState().restoreProjectKnowledgeScope('p1', restored);
    useChatStore.getState().setProjectScope(makeScope());
    useChatStore.getState().setProjectScope(makeScope());
    expect(useChatStore.getState().projectKnowledgeScope).toEqual(restored);
  });

  it('treats a reopened scope equal to the whole project as no narrowing', () => {
    useChatStore.getState().restoreProjectKnowledgeScope('p1', { apps: ['app-1'], kb: ['kb-1'] });
    useChatStore.getState().setProjectScope(makeScope());
    expect(useChatStore.getState().projectKnowledgeScope).toBeNull();
  });

  it("does not carry a scope restored for another project", () => {
    useChatStore.getState().restoreProjectKnowledgeScope('p2', { apps: [], kb: [], records: ['folder-1'] });
    useChatStore.getState().setProjectScope(makeScope());
    expect(useChatStore.getState().projectKnowledgeScope).toBeNull();
  });

  it('clears everything when passed null', () => {
    useChatStore.getState().setProjectScope(makeScope());
    useChatStore.getState().setProjectKnowledgeScope({ apps: [], kb: [] });
    useChatStore.getState().setProjectScope(null);
    const s = useChatStore.getState();
    expect(s.projectScope).toBeNull();
    expect(s.projectKnowledgeScope).toBeNull();
    expect(s.projectStreamTools).toBeNull();
  });
});

describe('buildStreamChatRequestForSlot — project scope', () => {
  afterEach(() => useChatStore.getState().setProjectScope(null));

  // The server expands the project's sources, so they never count against the id limit with the composer's people.
  it('sends no source when nothing is narrowed, and still shows the whole project scope on the question', () => {
    useChatStore.getState().setProjectScope(makeScope());
    useChatStore.getState().setFilters({ apps: ['org-wide-app'], kb: [] });
    const slotId = useChatStore.getState().createSlot(null);
    const request = buildStreamChatRequestForSlot(slotId, 'hello');
    expect(request?.filters).toEqual({ apps: [], kb: [] });
    expect(request).not.toHaveProperty('noSources');
    expect(request?.appliedFilters?.apps[0]).toMatchObject({ id: 'app-1', name: 'Slack', nodeType: 'app' });
  });

  it('says so when every project source is turned off, which is not the same as nothing narrowed', () => {
    useChatStore.getState().setProjectScope(makeScope());
    useChatStore.getState().setProjectKnowledgeScope({ apps: [], kb: [] });
    const slotId = useChatStore.getState().createSlot(null);
    const request = buildStreamChatRequestForSlot(slotId, 'hello');
    expect(request?.filters).toEqual({ apps: [], kb: [] });
    expect(request?.noSources).toBe(true);
    // Kept on the question, so a retry or a regenerate asks the same way.
    expect(request?.appliedFilters).toEqual({ apps: [], kb: [], narrowed: true });
  });

  describe('what a chat goes on with after a question, read back from it', () => {
    const reopenAfter = (mentionIds: string[]) => {
      const slotId = useChatStore.getState().createSlot(null);
      const asked = buildStreamChatRequestForSlot(slotId, 'hello', undefined, undefined, { mentionIds });
      // Something else in between, as a reload leaves it.
      useChatStore.getState().setProjectKnowledgeScope({ apps: ['elsewhere'], kb: [] });
      restoreAppliedFilters(asked?.appliedFilters, false, 'p1');
      return buildStreamChatRequestForSlot(slotId, 'and then?');
    };

    it('the project’s own sources, when nothing was narrowed and the question named one', () => {
      useChatStore.getState().setProjectScope(makeScope({ projectId: 'p1' }));
      expect(reopenAfter(['kb-1'])).not.toHaveProperty('noSources');
      expect(useChatStore.getState().projectKnowledgeScope).toBeNull();
    });

    it('no source, when every one was off, whether or not the question named one', () => {
      for (const named of [[], ['kb-1']]) {
        useChatStore.getState().setProjectScope(makeScope({ projectId: 'p1' }));
        useChatStore.getState().setProjectKnowledgeScope({ apps: [], kb: [] });
        expect(reopenAfter(named)?.noSources).toBe(true);
      }
    });

    it('the sources left on, when some were off', () => {
      useChatStore.getState().setProjectScope(makeScope({ projectId: 'p1' }));
      useChatStore.getState().setProjectKnowledgeScope({ apps: ['app-1'], kb: [] });
      expect(reopenAfter(['kb-1'])?.filters).toEqual({ apps: ['app-1'], kb: [] });
    });

    it('a source left on, when the question named that same one', () => {
      useChatStore.getState().setProjectScope(makeScope({ projectId: 'p1' }));
      useChatStore.getState().setProjectKnowledgeScope({ apps: ['app-1'], kb: [] });
      const next = reopenAfter(['app-1']);
      expect(next?.filters).toEqual({ apps: ['app-1'], kb: [] });
      expect(next).not.toHaveProperty('noSources');
    });
  });

  /** The project page hands its picks over, and the chat page asks before it has read the project. */
  describe('a question asked before the project is loaded', () => {
    const ask = (projectId: string | null = 'p1', mentionIds?: string[]) => {
      const slotId = useChatStore.getState().createSlot(null);
      if (projectId) useChatStore.getState().updateSlot(slotId, { projectId });
      return buildStreamChatRequestForSlot(slotId, 'hello', undefined, undefined, mentionIds ? { mentionIds } : undefined)!;
    };

    it('one source off: asks the ones left on, and the chat goes on with them once it is', () => {
      useChatStore.getState().restoreProjectKnowledgeScope('p1', { apps: ['app-1'], kb: [] }, null);
      expect(ask()).toMatchObject({ filters: { apps: ['app-1'], kb: [] }, appliedFilters: { narrowed: true } });
      useChatStore.getState().setProjectScope(makeScope());
      expect(ask().filters).toEqual({ apps: ['app-1'], kb: [] });
    });

    it('one source off and another named: asks both', () => {
      useChatStore.getState().restoreProjectKnowledgeScope('p1', { apps: ['app-1'], kb: [] }, null);
      useChatStore.getState().setCollectionMetaCache({ 'doc-1': { name: 'Doc', nodeType: 'record', connector: 'KB' } });
      expect(ask('p1', ['doc-1']).filters).toMatchObject({ apps: ['app-1'], records: ['doc-1'] });
    });

    it('every source off: says so, which is not the same as nothing narrowed', () => {
      useChatStore.getState().restoreProjectKnowledgeScope('p1', { apps: [], kb: [] }, null);
      expect(ask()).toMatchObject({ filters: { apps: [], kb: [] }, noSources: true });
    });

    it('nothing off: sends no source, and says nothing of it', () => {
      const request = ask();
      expect(request.filters).toEqual({ apps: [], kb: [] });
      expect(request).not.toHaveProperty('noSources');
    });

    it("never uses it for another project's chat, a plain one, or an agent's", () => {
      useChatStore.getState().restoreProjectKnowledgeScope('p1', { apps: ['app-1'], kb: [] }, ['i1:slack.send']);
      for (const projectId of ['p2', null]) expect(ask(projectId).filters).toEqual({ apps: [], kb: [] });
      const slotId = useChatStore.getState().createSlot(null);
      useChatStore.getState().updateSlot(slotId, { threadAgentId: 'a1', projectId: 'p1' });
      expect(buildStreamChatRequestForSlot(slotId, 'hello')?.filters).toEqual({ apps: [], kb: [] });
    });

    it('keeps the switches saved for the project, and leaves the general ones to other chats', () => {
      const off = { internalSearch: false, webSearch: false, actions: false };
      window.localStorage.setItem('pipeshub-agent-capabilities:project:p1', JSON.stringify(off));
      const { settings } = useChatStore.getState();
      useChatStore.setState({ settings: { ...settings, queryMode: 'agent' }, scopedAgentCapabilities: {} });
      expect(ask().agentCapabilities).toEqual(off);
      expect(ask('p2').agentCapabilities).toEqual({ internalSearch: true, webSearch: true });
      window.localStorage.removeItem('pipeshub-agent-capabilities:project:p1');
    });

    it("asks with the project's switches, though not in its sources, when only the address says where the chat is", () => {
      const off = { internalSearch: false, webSearch: false, actions: false };
      const { settings } = useChatStore.getState();
      useChatStore.setState({
        settings: { ...settings, queryMode: 'agent' },
        scopedAgentCapabilities: { 'project:p1': off },
        addressProjectId: 'p1',
      });
      const slotId = useChatStore.getState().createSlot('conv-unread');
      expect(buildStreamChatRequestForSlot(slotId, 'hello')?.agentCapabilities).toEqual(off);
      // Read, and in no project: the address counts for nothing.
      useChatStore.getState().confirmChatProject('conv-unread', null, 1);
      expect(buildStreamChatRequestForSlot(slotId, 'hello')?.agentCapabilities).toEqual(settings.agentCapabilities);
    });

    it('an action off stays off, also while the list of actions is still out', () => {
      useChatStore.setState({ settings: { ...useChatStore.getState().settings, queryMode: 'agent' } });
      useChatStore.getState().restoreProjectKnowledgeScope('p1', null, ['i1:slack.read']);
      expect(ask().agentStreamTools).toEqual(['slack.read']);
      useChatStore.getState().setProjectScope(makeScope({ toolCatalogFullNames: [] }));
      expect(ask().agentStreamTools).toEqual(['slack.read']);
      useChatStore.getState().setProjectScope(makeScope({ toolCatalogFullNames: ['i1:slack.send', 'i1:slack.read'] }));
      expect(ask().agentStreamTools).toEqual(['slack.read']);
      expect(ask()).not.toHaveProperty('noSources');
    });

    it('nothing taken off in the project: never asks with the pick made for chats outside it', () => {
      useChatStore.setState({
        settings: { ...useChatStore.getState().settings, queryMode: 'agent' },
        universalAgentStreamTools: ['x:other.tool'],
      });
      expect(ask()).not.toHaveProperty('agentStreamTools');
      expect(ask(null).agentStreamTools).toEqual(['other.tool']);
    });

    it('actions taken off stay off when only the sources are read back from the question', () => {
      const { restoreProjectKnowledgeScope } = useChatStore.getState();
      restoreProjectKnowledgeScope('p1', { apps: ['app-1'], kb: [] }, []);
      restoreProjectKnowledgeScope('p1', { apps: ['app-1'], kb: [] });
      expect(useChatStore.getState().projectStreamTools).toEqual([]);
      restoreProjectKnowledgeScope('p2', null);
      expect(useChatStore.getState().projectStreamTools).toBeNull();
    });

    it('an action off stays off when the first question gives the chat its sources back', () => {
      useChatStore.setState({ settings: { ...useChatStore.getState().settings, queryMode: 'agent' } });
      useChatStore.getState().restoreProjectKnowledgeScope('p1', { apps: ['app-1'], kb: [] }, ['i1:slack.read']);
      restoreAppliedFilters(ask().appliedFilters, false, 'p1');
      expect(ask()).toMatchObject({ filters: { apps: ['app-1'], kb: [] }, agentStreamTools: ['slack.read'] });
      useChatStore.getState().setProjectScope(makeScope({ toolCatalogFullNames: ['i1:slack.send', 'i1:slack.read'] }));
      expect(ask().agentStreamTools).toEqual(['slack.read']);
    });

    it("never goes on with the actions left on in another project", () => {
      useChatStore.getState().restoreProjectKnowledgeScope('p1', { apps: ['app-1'], kb: [] }, ['i1:slack.read']);
      useChatStore.getState().restoreProjectKnowledgeScope('p2', { apps: ['app-1'], kb: [] });
      expect(useChatStore.getState().projectStreamTools).toBeNull();
      useChatStore.getState().setProjectScope(makeScope());
      useChatStore.getState().setProjectStreamTools(['i1:slack.read']);
      useChatStore.getState().restoreProjectKnowledgeScope('p2', { apps: ['app-1'], kb: [] });
      expect(useChatStore.getState().projectStreamTools).toBeNull();
    });
  });

  it('in agent mode says so when every action is taken off, which is not the same as nothing narrowed', () => {
    useChatStore.getState().setProjectScope(makeScope());
    useChatStore.getState().setProjectStreamTools([]);
    useChatStore.setState({ settings: { ...useChatStore.getState().settings, queryMode: 'agent' } });
    const slotId = useChatStore.getState().createSlot(null);
    expect(buildStreamChatRequestForSlot(slotId, 'hello')?.agentStreamTools).toEqual([]);
  });

  it('sends the per-turn narrowed project scope when set', () => {
    useChatStore.getState().setProjectScope(makeScope());
    useChatStore.getState().setProjectKnowledgeScope({ apps: [], kb: ['kb-1'] });
    const slotId = useChatStore.getState().createSlot(null);
    const request = buildStreamChatRequestForSlot(slotId, 'hello');
    expect(request?.filters).toEqual({ apps: [], kb: ['kb-1'] });
  });

  it('in agent mode omits agentStreamTools when nothing is narrowed (server falls back to the whole project set)', () => {
    useChatStore.getState().setProjectScope(makeScope());
    useChatStore.setState({
      settings: { ...useChatStore.getState().settings, queryMode: 'agent' },
      universalAgentToolCatalogFullNames: ['x:other.tool'],
      universalAgentStreamTools: ['x:other.tool'],
    });
    const slotId = useChatStore.getState().createSlot(null);
    const request = buildStreamChatRequestForSlot(slotId, 'hello');
    expect(request).not.toHaveProperty('agentStreamTools');
  });

  it('in agent mode sends the narrowed project tools as bare fullNames, ignoring the org-wide selection', () => {
    useChatStore.getState().setProjectScope(
      makeScope({ toolCatalogFullNames: ['i1:slack.send', 'i1:slack.read'] })
    );
    useChatStore.getState().setProjectStreamTools(['i1:slack.read']);
    useChatStore.setState({
      settings: { ...useChatStore.getState().settings, queryMode: 'agent' },
      universalAgentStreamTools: ['x:other.tool'],
    });
    const slotId = useChatStore.getState().createSlot(null);
    const request = buildStreamChatRequestForSlot(slotId, 'hello');
    expect(request?.agentStreamTools).toEqual(['slack.read']);
  });

  it('ignores project scope for an agent-scoped slot', () => {
    useChatStore.getState().setProjectScope(makeScope());
    useChatStore.setState({ agentKnowledgeDefaults: { apps: ['agent-app'], kb: [] } });
    const slotId = useChatStore.getState().createSlot(null);
    useChatStore.getState().updateSlot(slotId, { threadAgentId: 'a1' });
    const request = buildStreamChatRequestForSlot(slotId, 'hello');
    expect(request?.filters).toEqual({ apps: ['agent-app'], kb: [] });
  });
});

describe('setProjectScope hydrated again after a source was placed', () => {
  beforeEach(() => useChatStore.setState({ collectionMetaCache: {}, collectionNamesCache: {} }));

  it('keeps what the place lookup learnt: the place, that it cannot be opened, and a learnt name', () => {
    const scope = makeScope({
      connectors: [{ id: 'app-1', label: 'Slack', connectorKind: 'SLACK' }],
      knowledgeCollectionRows: [
        { id: 'kb-1', name: 'q4.rep', sourceType: 'KB' },
        { id: 'kb-2', name: '', sourceType: 'KB' },
        { id: 'kb-3', name: '', sourceType: 'KB' },
      ],
      knowledgeDefaults: { apps: ['app-1'], kb: ['kb-1', 'kb-2', 'kb-3'] },
    });
    useChatStore.getState().setProjectScope(scope);
    // The lookups answer: two placed (one named only by its lookup), one refused.
    useChatStore.getState().setCollectionMetaCache({
      'kb-1': { name: 'q4.rep', nodeType: 'recordGroup', connector: 'KB', ancestorIds: [] },
      'kb-2': { name: 'team_docs', nodeType: 'recordGroup', connector: 'KB', ancestorIds: [] },
      'kb-3': { name: '', nodeType: 'recordGroup', connector: 'KB', ancestorIds: [], unavailable: true },
    });
    // The tool catalog arrives: the same project is hydrated again.
    useChatStore.getState().setProjectScope({ ...scope, toolCatalogFullNames: ['i1:slack.send', 'i1:slack.read'] });
    const meta = useChatStore.getState().collectionMetaCache;
    expect(meta['kb-1']).toEqual({ name: 'q4.rep', nodeType: 'recordGroup', connector: 'KB', ancestorIds: [] });
    expect(meta['kb-2']).toEqual({ name: 'team_docs', nodeType: 'recordGroup', connector: 'KB', ancestorIds: [] });
    expect(meta['kb-3']).toEqual({ name: '', nodeType: 'recordGroup', connector: 'KB', ancestorIds: [], unavailable: true });
  });

  it('gives a source saved without a name no name at all, never its id', () => {
    useChatStore.getState().setProjectScope(
      makeScope({ connectors: [{ id: 'app-9', label: '', connectorKind: '' }], knowledgeCollectionRows: [{ id: 'kb-9', name: '', sourceType: 'KB' }] })
    );
    const s = useChatStore.getState();
    expect(s.collectionNamesCache['app-9']).toBeUndefined();
    expect(s.collectionNamesCache['kb-9']).toBeUndefined();
    expect(s.collectionMetaCache['app-9']?.name).toBe('');
    expect(s.collectionMetaCache['kb-9']?.name).toBe('');
  });

  it('takes the name a project saved over one learnt before, and keeps the place and the type it saves', () => {
    useChatStore.getState().setProjectScope(makeScope({ projectId: 'p1', knowledgeCollectionRows: [{ id: 'kb-x', name: '', sourceType: 'KB' }] }));
    useChatStore.getState().setCollectionMetaCache({ 'kb-x': { name: 'Learnt X', nodeType: 'app', connector: 'OLD', ancestorIds: ['root'] } });
    // Another project names the same source.
    useChatStore.getState().setProjectScope(
      makeScope({ projectId: 'p2', knowledgeCollectionRows: [{ id: 'kb-x', name: 'Saved in P2', sourceType: 'KB', nodeType: 'recordGroup' }] })
    );
    const s = useChatStore.getState();
    expect(s.collectionMetaCache['kb-x']).toEqual({ name: 'Saved in P2', nodeType: 'recordGroup', connector: 'KB', ancestorIds: ['root'] });
    expect(s.collectionNamesCache['kb-x']).toBe('Saved in P2');
  });
});

const { loadHistoricalMessages } = await import('../runtime');
const { removeSelected } = await import('../utils/tree-selection');

/**
 * A project source the person can't open reaches the page as a stand-in. The composer lists it and lets it be taken
 * off, but it is no record id: a request that carried one was refused whole.
 */
describe("a project with a source the person can't open", () => {
  const HIDDEN = 'hidden-0123456789abcdef0123456789abcdef';
  const node = (id: string, name: string, connector: string) => ({ id, name, nodeType: 'app', connector });
  const standIn = (id: string) => ({ id, name: '', nodeType: 'hidden', connector: '', unavailable: true as const });
  const BOTH = { apps: ['app-1'], kb: ['kb-1'] };
  /** The project as `buildProjectChatScope` gives it: a stand-in is one of its `records`. */
  const open = (hidden: string[], sources = BOTH) =>
    useChatStore.getState().setProjectScope(
      makeScope({
        connectors: [
          ...sources.apps.map((id) => ({ id, label: 'Slack', connectorKind: 'SLACK' })),
          ...hidden.map((id) => ({ id, label: '', connectorKind: '', nodeType: 'hidden', unavailable: true })),
        ],
        knowledgeCollectionRows: sources.kb.map((id) => ({ id, name: 'Specs', sourceType: 'KB' })),
        knowledgeDefaults: { ...sources, ...(hidden.length ? { records: hidden } : {}) },
      })
    );
  /** Takes a chip off, as the composer does. */
  const takeOff = (...ids: string[]) => {
    for (const id of ids) {
      const s = useChatStore.getState();
      s.setProjectKnowledgeScope(removeSelected(s.projectKnowledgeScope ?? s.projectScope!.knowledgeDefaults, id));
    }
  };
  const ask = (mentionIds?: string[]) => {
    const slotId = useChatStore.getState().createSlot(null);
    return buildStreamChatRequestForSlot(slotId, 'hello', undefined, undefined, mentionIds ? { mentionIds } : undefined)!;
  };

  for (const hidden of [[], [HIDDEN]]) {
    describe(hidden.length ? 'with one' : 'without one, as before', () => {
      it('none off: sends no source, which the server reads as the whole project', () => {
        open(hidden);
        const request = ask();
        expect(request.filters).toEqual({ apps: [], kb: [] });
        expect(request).not.toHaveProperty('noSources');
        expect(request.appliedFilters?.apps.map((n) => n.id)).toEqual(['app-1']);
        expect(JSON.stringify(request)).not.toContain('hidden-');
      });

      it('one off: asks the ones left on, and the question lists the same', () => {
        open(hidden);
        takeOff('kb-1');
        const request = ask();
        expect(request.filters).toEqual({ apps: ['app-1'], kb: [] });
        expect(request).not.toHaveProperty('noSources');
        expect(JSON.stringify(request)).not.toContain('hidden-');
      });

      it('all that can be searched off: says so, whether or not the other one is still on', () => {
        open(hidden);
        takeOff('app-1', 'kb-1');
        const request = ask();
        expect(request.filters).toEqual({ apps: [], kb: [] });
        expect(request.noSources).toBe(true);
        expect(JSON.stringify(request)).not.toContain('hidden-');
      });

      it('one off and another named with @: asks what is on and the named one', () => {
        open(hidden);
        takeOff('kb-1');
        useChatStore.getState().setCollectionMetaCache({ 'doc-1': { name: 'Doc', nodeType: 'record', connector: 'KB' } });
        expect(ask(['doc-1']).filters).toEqual({ apps: ['app-1'], kb: [], recordGroups: [], records: ['doc-1'] });
      });

      it('an old chat goes on with what was left on', () => {
        open(hidden);
        takeOff('kb-1');
        const asked = ask();
        useChatStore.getState().setProjectScope(null);
        restoreAppliedFilters(asked.appliedFilters, false, 'p1');
        open(hidden);
        expect(ask().filters).toEqual({ apps: ['app-1'], kb: [] });
      });

    });
  }

  it('an old chat asked of the whole project stays on the whole project', () => {
    open([]);
    const asked = ask().appliedFilters;
    useChatStore.getState().setProjectScope(null);
    restoreAppliedFilters(asked, false, 'p1');
    open([]);
    expect(useChatStore.getState().projectKnowledgeScope).toBeNull();
  });

  it('an old chat asked of the sources that can be opened stays on them, also once the other one opens', () => {
    useChatStore.getState().restoreProjectKnowledgeScope('p1', { apps: ['app-1'], kb: [] });
    open([HIDDEN], { apps: ['app-1'], kb: [] });
    expect(ask().filters).toEqual({ apps: ['app-1'], kb: [] });
    open([]);
    expect(ask().filters).toEqual({ apps: ['app-1'], kb: [] });
  });

  it('taking off only the one that cannot be opened asks the others', () => {
    open([HIDDEN]);
    takeOff(HIDDEN);
    expect(ask().filters).toEqual({ apps: ['app-1'], kb: ['kb-1'] });
  });

  it('one taken off that cannot be opened stays off in an old chat, also when it opens later', () => {
    open([HIDDEN]);
    takeOff(HIDDEN);
    const asked = ask();
    useChatStore.getState().setProjectScope(null);
    restoreAppliedFilters(asked.appliedFilters, false, 'p1');
    open([HIDDEN]);
    open([], { apps: ['app-1'], kb: ['kb-1', 'kb-opened'] });
    expect(ask().filters).toEqual({ apps: ['app-1'], kb: ['kb-1'] });
  });

  it('every source off stays off in an old chat, also when none of them can be opened', () => {
    useChatStore.getState().restoreProjectKnowledgeScope('p1', { apps: [], kb: [] });
    open([HIDDEN], { apps: [], kb: [] });
    expect(ask().noSources).toBe(true);
  });

  it('what was taken off stays off when the access of a source changes, or cannot be checked for a moment', () => {
    open([HIDDEN]);
    takeOff('kb-1');
    open(['hidden-aaaa', 'hidden-bbbb', HIDDEN], { apps: [], kb: [] });
    expect(ask().filters).toEqual({ apps: ['app-1'], kb: [] });
    open([HIDDEN]);
    expect(ask().filters).toEqual({ apps: ['app-1'], kb: [] });
    expect(useChatStore.getState().projectKnowledgeScope?.records).toEqual([HIDDEN]);
  });

  it('what was left on stays on when the project is read again while its access cannot be checked', () => {
    open([]);
    takeOff('kb-1');
    for (let read = 0; read < 3; read += 1) open(['hidden-aaaa', 'hidden-bbbb'], { apps: [], kb: [] });
    open([]);
    expect(ask().filters).toEqual({ apps: ['app-1'], kb: [] });
  });

  it('a source the project dropped leaves the selection, also beside one that cannot be opened', () => {
    open([HIDDEN], { apps: ['app-1', 'app-2'], kb: ['kb-1'] });
    takeOff('kb-1');
    open([HIDDEN]);
    expect(ask().filters).toEqual({ apps: ['app-1'], kb: [] });
  });

  it('a folder taken off stays off when a source opens, instead of the whole project coming back', () => {
    useChatStore.getState().setProjectScope(makeScope({ knowledgeDefaults: { ...BOTH, records: ['folder-1', 'folder-2', HIDDEN] } }));
    takeOff('folder-2');
    useChatStore.getState().setProjectScope(makeScope({ knowledgeDefaults: { ...BOTH, records: ['folder-1', 'folder-2', 'folder-3'] } }));
    expect(ask().filters).toEqual({ apps: ['app-1'], kb: ['kb-1'], records: ['folder-1'] });
  });

  it('a stored question that holds a stand-in is read without it, so no chip, retry or regenerate has it', () => {
    const { messages } = loadHistoricalMessages([
      {
        _id: 'q1',
        messageType: 'user_query',
        content: 'hello',
        appliedFilters: { apps: [node('app-1', 'Slack', 'SLACK')], kb: [], records: [standIn(HIDDEN)] },
      },
    ] as unknown as Parameters<typeof loadHistoricalMessages>[0]);
    expect(JSON.stringify(messages)).toContain('app-1');
    expect(JSON.stringify(messages)).not.toContain('hidden-');
  });
});
