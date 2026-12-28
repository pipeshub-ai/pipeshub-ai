/**
 * Sending from the composer before the page's model list has loaded must
 * wait for the list, not go out with an empty model (which the server
 * rejects with a 400 and a "No AI model configured" toast).
 */
import { describe, it, expect, beforeEach, vi } from 'vitest';

// See reasoning-effort.test.ts: auth-store hydrates from localStorage at import.
vi.mock('@/lib/store/auth-store', () => ({
  useAuthStore: { getState: () => ({ isHydrated: true }) },
  hydrateAuthStore: vi.fn(),
  LOGIN_NAVIGATION_EVENT: 'pipeshub:request-login-navigation',
}));

const streamMessageForSlot = vi.fn();
vi.mock('../streaming', () => ({
  streamMessageForSlot: (...args: unknown[]) => streamMessageForSlot(...args),
  cancelStreamForSlot: vi.fn(),
}));

const fetchModelsForContext = vi.fn();
vi.mock('../utils/fetch-models-for-context', () => ({
  fetchModelsForContext: (...args: unknown[]) => fetchModelsForContext(...args),
}));

const toastWarning = vi.fn();
vi.mock('@/lib/store/toast-store', () => ({
  toast: { warning: (...args: unknown[]) => toastWarning(...args), info: vi.fn(), error: vi.fn(), success: vi.fn() },
  useToastStore: { getState: () => ({ toasts: [] }) },
}));

const { useChatStore, ASSISTANT_CTX, projectCapabilitiesKey } = await import('../store');
const { DEFAULT_AGENT_CAPABILITIES } = await import('../types');
const { buildExternalStoreConfig } = await import('../runtime');
const { temporaryChatStarted } = await import('../utils/delete-temporary-chat');
const { filtersToRestore, restoreAppliedFilters } = await import('../utils/restore-applied-filters');

const MODEL = { modelKey: 'model-1', modelName: 'gpt-5', modelFriendlyName: 'GPT-5' };
const initialSettings = useChatStore.getState().settings;

function send(slotId: string, custom?: Record<string, unknown>) {
  const config = buildExternalStoreConfig(slotId);
  return config.onNew!({ role: 'user', content: [{ type: 'text', text: 'hello' }], ...(custom && { metadata: { custom } }) } as never);
}

beforeEach(() => {
  streamMessageForSlot.mockReset();
  fetchModelsForContext.mockReset();
  toastWarning.mockReset();
  useChatStore.setState({
    slots: {},
    activeSlotId: null,
    collectionMetaCache: {},
    settings: { ...initialSettings, selectedModels: {}, defaultModels: {}, availableModels: {} },
  });
});

describe('sending before the model list has loaded', () => {
  it('waits for the model list and sends with the default model', async () => {
    fetchModelsForContext.mockImplementation(async (ctxKey: string) => {
      useChatStore.getState().setDefaultModelForCtx(ctxKey, MODEL);
      return [];
    });
    const slotId = useChatStore.getState().createSlot(null);
    useChatStore.setState({ activeSlotId: slotId });

    await send(slotId);

    expect(fetchModelsForContext).toHaveBeenCalledWith(ASSISTANT_CTX);
    expect(toastWarning).not.toHaveBeenCalled();
    expect(streamMessageForSlot).toHaveBeenCalledTimes(1);
    expect(streamMessageForSlot.mock.calls[0][2]).toMatchObject(MODEL);
  });

  it.each([
    [undefined, 'hello'],
    // Tried again from its answer, where the question still is.
    [{ resendFilters: { apps: [{ id: 'lost', name: '', nodeType: 'app', connector: 'KB' }], kb: [] } }, undefined],
  ])('gives the words back when the only picked source closes during the wait (%o)', async (custom, back) => {
    const slotId = useChatStore.getState().createSlot(null);
    useChatStore.setState({ activeSlotId: slotId });
    useChatStore.getState().setFilters({ apps: ['lost'], kb: [] });
    fetchModelsForContext.mockImplementation(async (ctxKey: string) => {
      useChatStore.getState().setDefaultModelForCtx(ctxKey, MODEL);
      useChatStore.setState({ collectionMetaCache: { lost: { name: '', nodeType: 'app', connector: 'KB', unavailable: true } } });
      return [];
    });

    await send(slotId, custom);

    expect(streamMessageForSlot).not.toHaveBeenCalled();
    expect(useChatStore.getState().slots[slotId].composerRestore ?? undefined).toBe(back);
  });

  describe('refused after the wait', () => {
    const file = { recordId: 'rec-1', recordName: 'a.pdf', mimeType: 'application/pdf', extension: 'pdf', virtualRecordId: 'v-1' };
    const failed = [
      { role: 'user', content: [{ type: 'text', text: 'hello' }] },
      { role: 'assistant', id: 'error-1', content: [{ type: 'text', text: '' }], metadata: { custom: { failed: true } } },
    ];
    /** A chat limited to one source; the wait for the model list ends with it `closed` or open. */
    const chatWith = (closed: boolean) => {
      const slotId = useChatStore.getState().createSlot(null);
      useChatStore.setState({ activeSlotId: slotId });
      useChatStore.getState().updateSlot(slotId, { messages: failed as never });
      useChatStore.getState().setFilters({ apps: ['lost'], kb: [] });
      fetchModelsForContext.mockImplementation(async (ctxKey: string) => {
        useChatStore.getState().setDefaultModelForCtx(ctxKey, MODEL);
        if (closed) useChatStore.setState({ collectionMetaCache: { lost: { name: '', nodeType: 'app', connector: 'KB', unavailable: true } } });
        return [];
      });
      return slotId;
    };
    const slotOf = (slotId: string) => useChatStore.getState().slots[slotId];

    it('keeps a question with files above the box, files and named sources included', async () => {
      const slotId = chatWith(true);
      await send(slotId, { attachments: [file] });

      expect(streamMessageForSlot).not.toHaveBeenCalled();
      expect(slotOf(slotId).composerRestore ?? null).toBeNull();
      expect(slotOf(slotId).queue).toMatchObject([
        { query: 'hello', attachments: [file], failed: expect.stringContaining("can't open any of the sources") },
      ]);
    });

    it('leaves the failed turn a retry came from until the question goes', async () => {
      const refused = chatWith(true);
      await send(refused, { failedReply: 'error-1' });
      expect(slotOf(refused).messages).toEqual(failed);
      expect(slotOf(refused).composerRestore ?? null).toBeNull();

      useChatStore.setState((s) => ({ collectionMetaCache: {}, settings: { ...s.settings, defaultModels: {} } }));
      const sent = chatWith(false);
      await send(sent, { failedReply: 'error-1' });
      expect(streamMessageForSlot).toHaveBeenCalledTimes(1);
      expect(slotOf(sent).messages).toEqual([]);
    });

    it('sends a question tried again twice during the wait once', async () => {
      const slotId = chatWith(false);
      streamMessageForSlot.mockImplementation((id: string) => useChatStore.getState().updateSlot(id, { isStreaming: true }));
      await Promise.all([send(slotId, { failedReply: 'error-1' }), send(slotId, { failedReply: 'error-1' })]);
      expect(streamMessageForSlot).toHaveBeenCalledTimes(1);
    });
  });

  it('does not refetch when a model is already known', async () => {
    const slotId = useChatStore.getState().createSlot(null);
    useChatStore.getState().setDefaultModelForCtx(ASSISTANT_CTX, MODEL);
    useChatStore.setState({ activeSlotId: slotId });

    await send(slotId);

    expect(fetchModelsForContext).not.toHaveBeenCalled();
    expect(streamMessageForSlot.mock.calls[0][2]).toMatchObject(MODEL);
  });

  it('sends anyway when the workspace has no model, so the server picks one or says what to set up', async () => {
    fetchModelsForContext.mockResolvedValue([]);
    const slotId = useChatStore.getState().createSlot(null);
    useChatStore.setState({ activeSlotId: slotId });

    await send(slotId);

    expect(toastWarning).not.toHaveBeenCalled();
    expect(streamMessageForSlot.mock.calls[0][2]).toMatchObject({ modelKey: '', modelName: '' });
  });

  it('sends nothing when a temporary chat is closed while the send waits for the list', async () => {
    let loaded = (): void => undefined;
    fetchModelsForContext.mockReturnValue(new Promise<void>((resolve) => (loaded = resolve)));
    const slotId = useChatStore.getState().createSlot(null);
    useChatStore.getState().updateSlot(slotId, { isTemporaryChat: true });
    useChatStore.setState({ activeSlotId: slotId });

    const sending = send(slotId);
    await vi.waitFor(() => expect(fetchModelsForContext).toHaveBeenCalled());
    expect(temporaryChatStarted(useChatStore.getState().slots[slotId])).toBe(true);
    useChatStore.getState().updateSlot(slotId, { temporaryChatDeleted: true });
    loaded();
    await sending;

    expect(streamMessageForSlot).not.toHaveBeenCalled();
    expect(useChatStore.getState().slots[slotId].sendPending).toBe(false);
  });

  it('keeps an ordinary question ordinary while the send waits', async () => {
    let loaded = (): void => undefined;
    fetchModelsForContext.mockReturnValue(new Promise<void>((resolve) => (loaded = resolve)));
    const slotId = useChatStore.getState().createSlot(null);
    useChatStore.setState({ activeSlotId: slotId });

    const sending = send(slotId);
    await vi.waitFor(() => expect(fetchModelsForContext).toHaveBeenCalled());
    useChatStore.getState().setTemporaryChat(slotId, true);
    loaded();
    await sending;

    expect(streamMessageForSlot.mock.calls[0][2]).not.toHaveProperty('temporary');
  });

  it.each([
    ['the project', { projectScope: null }],
    ['the chat', { activeSlotId: null }],
  ])('keeps the actions and sources picked in a project when %s is left while the send waits', async (_, left) => {
    let loaded = (): void => undefined;
    fetchModelsForContext.mockReturnValue(new Promise<void>((resolve) => (loaded = resolve)));
    const slotId = useChatStore.getState().createSlot(null);
    useChatStore.getState().updateSlot(slotId, { projectId: 'p1' });
    useChatStore.setState((state) => ({
      activeSlotId: slotId,
      settings: { ...state.settings, queryMode: 'agent' },
      universalAgentToolCatalogFullNames: ['jira.create_issue'],
      projectScope: { projectId: 'p1', toolCatalogFullNames: ['jira.create_issue'], knowledgeDefaults: { apps: ['a', 'b'], kb: [] } } as never,
      projectKnowledgeScope: { apps: ['a'], kb: [] },
      projectStreamTools: [],
    }));
    try {
      const sending = send(slotId);
      await vi.waitFor(() => expect(fetchModelsForContext).toHaveBeenCalled());
      useChatStore.getState().setProjectScope(null);
      useChatStore.setState(left);
      loaded();
      await sending;

      const request = streamMessageForSlot.mock.calls[0][2];
      expect(request).toMatchObject({ projectId: 'p1', filters: { apps: ['a'] } });
      expect(request.agentStreamTools).toEqual([]);
    } finally {
      useChatStore.getState().setProjectScope(null);
      useChatStore.setState({ universalAgentToolCatalogFullNames: [] });
    }
  });

  it.each([
    ['the picked sources', {}, { apps: [{ id: 'a', name: 'A', nodeType: 'app', connector: '' }], kb: [] }, { filters: { apps: ['a'] } }],
    [
      'that a project chat was limited to sources it could not list',
      { projectId: 'p1' },
      { apps: [], kb: [], narrowed: true },
      { filters: { apps: [], kb: [] }, noSources: true, appliedFilters: { narrowed: true } },
    ],
  ])('keeps %s when the chat is left while the send waits', async (_, chat, asked, sent) => {
    let loaded = (): void => undefined;
    fetchModelsForContext.mockReturnValue(new Promise<void>((resolve) => (loaded = resolve)));
    const slotId = useChatStore.getState().createSlot(null);
    useChatStore.getState().updateSlot(slotId, chat);
    useChatStore.setState({ activeSlotId: slotId });
    restoreAppliedFilters(filtersToRestore([asked], false), false);

    const sending = send(slotId);
    await vi.waitFor(() => expect(fetchModelsForContext).toHaveBeenCalled());
    useChatStore.setState((state) => ({ activeSlotId: null, settings: { ...state.settings, filters: { apps: [], kb: [] } } }));
    loaded();
    await sending;

    expect(streamMessageForSlot.mock.calls[0][2]).toMatchObject(sent);
  });

  it('gives the words back to the chat they came from when its only source closes and it is left while the send waits', async () => {
    let loaded = (): void => undefined;
    fetchModelsForContext.mockReturnValue(new Promise<void>((resolve) => (loaded = resolve)));
    const asked = useChatStore.getState().createSlot(null);
    const opened = useChatStore.getState().createSlot(null);
    useChatStore.setState({ activeSlotId: asked });
    useChatStore.getState().setFilters({ apps: ['lost'], kb: [] });

    const sending = send(asked);
    await vi.waitFor(() => expect(fetchModelsForContext).toHaveBeenCalled());
    useChatStore.setState((state) => ({
      activeSlotId: opened,
      settings: { ...state.settings, filters: { apps: [], kb: [] } },
      collectionMetaCache: { lost: { name: '', nodeType: 'app', connector: 'KB', unavailable: true } },
    }));
    loaded();
    await sending;

    expect(streamMessageForSlot).not.toHaveBeenCalled();
    const { slots } = useChatStore.getState();
    expect([slots[asked].composerRestore, slots[opened].composerRestore ?? undefined]).toEqual(['hello', undefined]);
  });

  it.each([
    ['another chat is opened', { activeSlotId: null, addressProjectId: 'p2' }, undefined, false],
    ['only the address changes', { addressProjectId: 'p2', projectScope: { projectId: 'p2' } }, undefined, false],
    // Known by then: the chat's own project decides, whatever the address said.
    ["the chat's own project is read", {}, 'p2', true],
  ])('asks an unread chat with the switches of the project the address named when it was sent, when %s', async (_, left, own, webSearch) => {
    let loaded = (): void => undefined;
    fetchModelsForContext.mockReturnValue(new Promise<void>((resolve) => (loaded = resolve)));
    const before = useChatStore.getState().scopedAgentCapabilities;
    const slotId = useChatStore.getState().createSlot('conv-1');
    const switches = (on: boolean) => ({ ...DEFAULT_AGENT_CAPABILITIES, internalSearch: true, webSearch: on });
    useChatStore.setState((state) => ({
      activeSlotId: slotId,
      addressProjectId: 'p1',
      settings: { ...state.settings, queryMode: 'agent' },
      scopedAgentCapabilities: { [projectCapabilitiesKey('p1')]: switches(false), [projectCapabilitiesKey('p2')]: switches(true) },
    }));
    try {
      const sending = send(slotId);
      await vi.waitFor(() => expect(fetchModelsForContext).toHaveBeenCalled());
      useChatStore.setState(left as never);
      if (own) useChatStore.getState().updateSlot(slotId, { projectId: own, conversationProjectId: own });
      loaded();
      await sending;

      expect(streamMessageForSlot.mock.calls[0][2].agentCapabilities).toMatchObject({ webSearch });
    } finally {
      useChatStore.setState({ addressProjectId: null, projectScope: null, scopedAgentCapabilities: before });
    }
  });

  it.each([
    ['a project question', '', { projectId: 'p1' }, undefined, '?agentId=agent-1'],
    ['a first agent question', '?agentId=agent-1', {}, 'agent-1', ''],
  ])('sends %s to whom it was asked when the address changes while the send waits', async (_, before, chat, agentId, after) => {
    let loaded = (): void => undefined;
    fetchModelsForContext.mockReturnValue(new Promise<void>((resolve) => (loaded = resolve)));
    window.history.replaceState(null, '', `/chat${before}`);
    const slotId = useChatStore.getState().createSlot(null);
    useChatStore.getState().updateSlot(slotId, chat);
    useChatStore.setState({ activeSlotId: slotId, agentKnowledgeScope: { apps: ['picked'], kb: [] } });
    try {
      const sending = send(slotId);
      await vi.waitFor(() => expect(fetchModelsForContext).toHaveBeenCalled());
      window.history.replaceState(null, '', `/chat${after}`);
      useChatStore.setState({ agentKnowledgeScope: null });
      loaded();
      await sending;

      const request = streamMessageForSlot.mock.calls[0][2];
      expect(request.agentId).toBe(agentId);
      if (agentId) expect(request.filters.apps).toEqual(['picked']);
      else expect(request.projectId).toBe('p1');
    } finally {
      window.history.replaceState(null, '', '/');
      useChatStore.setState({ agentKnowledgeScope: null });
    }
  });
});
