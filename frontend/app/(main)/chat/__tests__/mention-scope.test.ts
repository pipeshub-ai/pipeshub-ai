/**
 * The sources a question names with `@` scope that question only: the request carries them alongside what the chat
 * selected, and the chat's own selection is left as it was.
 */
import { describe, it, expect, beforeEach, vi } from 'vitest';
import type { ThreadMessageLike } from '@assistant-ui/react';
import type { AppliedFilters } from '../types';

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

const { projectCapabilitiesKey, useChatStore } = await import('../store');
const { chatExtension } = await import('@/config');
const { picksAreClosed } = await import('../utils/open-scope');
const { buildStreamChatRequestForSlot } = await import('../runtime');
const { filtersToRestore, restoreAppliedFilters } = await import('../utils/restore-applied-filters');
const { queueSend, queueOf } = await import('../utils/queued-send');
const { sendNextQueued } = await import('../utils/send-when-free');
const { retryTurnMessage } = await import('../components/message-area/message-pairs');

const initialSettings = useChatStore.getState().settings;

const question = (mentionIds?: string[]): ThreadMessageLike => ({
  role: 'user',
  content: [{ type: 'text', text: 'what changed in Q3 Report' }],
  metadata: { custom: mentionIds ? { mentionIds } : {} },
});

beforeEach(() => {
  useChatStore.setState({
    slots: {},
    activeSlotId: null,
    projectScope: null,
    projectKnowledgeScope: null,
    agentKnowledgeScope: null,
    agentKnowledgeDefaults: { apps: [], kb: [] },
    collectionNamesCache: { r1: 'Q3 Report', a1: 'Drive' },
    collectionMetaCache: {
      r1: { name: 'Q3 Report', nodeType: 'record', connector: 'KB' },
      a1: { name: 'Drive', nodeType: 'app', connector: 'DRIVE' },
    },
    settings: { ...initialSettings, queryMode: 'chat', filters: { apps: ['a1'], kb: [] } },
  });
});

describe('a question that names a source', () => {
  it('asks it alongside the chat’s selection, marked as named, and leaves the selection as it was', () => {
    const slotId = useChatStore.getState().createSlot(null);
    const request = buildStreamChatRequestForSlot(slotId, 'what changed', question(['r1']));
    expect(request?.filters).toMatchObject({ apps: ['a1'], records: ['r1'] });
    expect(request?.appliedFilters?.records).toEqual([expect.objectContaining({ id: 'r1', name: 'Q3 Report', mentioned: true })]);
    expect(useChatStore.getState().settings.filters).toEqual({ apps: ['a1'], kb: [] });
  });

  it('the next question, naming nothing, goes with the chat’s selection only', () => {
    const slotId = useChatStore.getState().createSlot(null);
    buildStreamChatRequestForSlot(slotId, 'what changed', question(['r1']));
    const next = buildStreamChatRequestForSlot(slotId, 'and then?', question());
    expect(next?.filters.records ?? []).toEqual([]);
    expect(next?.filters.apps).toEqual(['a1']);
  });

  it('in an agent chat nobody narrowed, asks the named source alone', () => {
    useChatStore.setState({ agentKnowledgeDefaults: { apps: ['agent-app'], kb: [] } });
    const slotId = useChatStore.getState().createSlot(null);
    useChatStore.getState().updateSlot(slotId, { threadAgentId: 'ag-1' });
    const request = buildStreamChatRequestForSlot(slotId, 'what changed', question(['r1']));
    expect(request?.filters).toMatchObject({ apps: [], kb: [], records: ['r1'] });
    expect(useChatStore.getState().agentKnowledgeScope).toBeNull();
  });

  it('a queued question keeps what it named, and goes with it', () => {
    const slotId = useChatStore.getState().createSlot(null);
    queueSend(slotId, { query: 'later', mentionIds: ['r1'] });
    const [queued] = queueOf(useChatStore.getState().slots[slotId]);
    expect(queued.mentionIds).toEqual(['r1']);
    const request = buildStreamChatRequestForSlot(slotId, 'later', undefined, undefined, { mentionIds: queued.mentionIds });
    expect(request?.filters.records).toEqual(['r1']);
  });
});

describe('a source both picked for the chat and named with @', () => {
  const reopenAfter = (applied: AppliedFilters | undefined) => {
    useChatStore.getState().setFilters({ apps: ['elsewhere'], kb: [] });
    restoreAppliedFilters(applied, false);
    return buildStreamChatRequestForSlot(useChatStore.getState().createSlot(null), 'and then?');
  };

  it('is still picked after the chat is opened again, and the next question goes with it', () => {
    const slotId = useChatStore.getState().createSlot(null);
    const asked = buildStreamChatRequestForSlot(slotId, 'q', question(['a1', 'r1']));
    expect(asked?.appliedFilters?.apps).toEqual([expect.objectContaining({ id: 'a1', mentioned: true, picked: true })]);
    // Only named: for that question alone.
    expect(asked?.appliedFilters?.records?.[0]).toMatchObject({ mentioned: true, picked: false });
    const next = reopenAfter(asked?.appliedFilters);
    expect(next?.filters.apps).toEqual(['a1']);
    expect(next?.filters.records ?? []).toEqual([]);
  });

  it('is not kept for the chat when it was picked for that message alone', () => {
    const picked = vi.spyOn(chatExtension.send, 'pickedForMessage').mockReturnValue(new Set(['a1']));
    const slotId = useChatStore.getState().createSlot(null);
    const asked = buildStreamChatRequestForSlot(slotId, 'q', question(['a1']));
    expect(picked).toHaveBeenCalledWith(slotId);
    expect(asked?.filters.apps).toEqual(['a1']);
    expect(asked?.appliedFilters?.apps[0]).toMatchObject({ mentioned: true, picked: false });
    expect(reopenAfter(asked?.appliedFilters)?.filters.apps).toEqual([]);
    picked.mockRestore();
  });

  it('stays so when the question is sent again', () => {
    const slotId = useChatStore.getState().createSlot(null);
    const asked = buildStreamChatRequestForSlot(slotId, 'q', question(['a1']));
    const again = buildStreamChatRequestForSlot(
      slotId,
      'q',
      retryTurnMessage({ question: 'q', appliedFilters: asked?.appliedFilters }) as ThreadMessageLike,
    );
    expect(reopenAfter(again?.appliedFilters)?.filters.apps).toEqual(['a1']);
  });

  it("an agent's own source nobody narrowed to is not a pick", () => {
    useChatStore.setState({ agentKnowledgeDefaults: { apps: ['a1'], kb: [] } });
    const slotId = useChatStore.getState().createSlot('conv-1');
    useChatStore.getState().updateSlot(slotId, { threadAgentId: 'ops-quokka' });
    const asked = buildStreamChatRequestForSlot(slotId, 'q', question(['a1']));
    expect(asked?.appliedFilters?.apps[0]).toMatchObject({ mentioned: true, picked: false });
    useChatStore.getState().setAgentKnowledgeScope({ apps: ['a1'], kb: [] });
    const narrowed = buildStreamChatRequestForSlot(slotId, 'q', question(['a1']));
    expect(narrowed?.appliedFilters?.apps[0]).toMatchObject({ mentioned: true, picked: true });
  });
});

describe('Try again on a failed question', () => {
  const sent = {
    apps: [{ id: 'a2', name: 'Wiki', nodeType: 'app', connector: 'KB' }],
    kb: [],
    records: [{ id: 'fol-1', name: 'Plans', nodeType: 'folder', connector: 'KB', mentioned: true }],
    recordGroups: [{ id: 'g-1', name: 'Eng space', nodeType: 'recordGroup', connector: 'CONFLUENCE' }],
    recordsExact: [{ id: 'r-9', name: 'Spec.pdf', nodeType: 'record', connector: 'KB' }],
  };

  it('sends it with the scope it was sent with: folders, records and groups included, whatever is selected now', () => {
    const slotId = useChatStore.getState().createSlot(null);
    const request = buildStreamChatRequestForSlot(slotId, 'Q', retryTurnMessage({ question: 'Q', appliedFilters: sent }) as ThreadMessageLike);
    expect(request?.filters).toEqual({ apps: ['a2'], kb: [], records: ['fol-1'], recordGroups: ['g-1'], recordsExact: ['r-9'] });
    expect(request?.appliedFilters).toEqual(sent);
  });

  it("an agent's question keeps it too, not the agent's own sources", () => {
    useChatStore.setState({ agentKnowledgeDefaults: { apps: ['agent-app'], kb: [] } });
    const slotId = useChatStore.getState().createSlot('conv-1');
    useChatStore.getState().updateSlot(slotId, { threadAgentId: 'ops-quokka' });
    const request = buildStreamChatRequestForSlot(slotId, 'Q', retryTurnMessage({ question: 'Q', appliedFilters: sent }) as ThreadMessageLike);
    expect(request?.filters.records).toEqual(['fol-1']);
    expect(request?.filters.apps).toEqual(['a2']);
  });

  it('a question sent with no scope goes with what is selected now, as before', () => {
    const slotId = useChatStore.getState().createSlot(null);
    const request = buildStreamChatRequestForSlot(slotId, 'Q', retryTurnMessage({ question: 'Q' }) as ThreadMessageLike);
    expect(request?.filters).toMatchObject({ apps: ['a1'] });
  });
});

describe("a plain chat whose picked source the person can't open any more", () => {
  const lose = (id: string) =>
    useChatStore.getState().setCollectionMetaCache({ [id]: { name: '', nodeType: 'app', connector: 'KB', unavailable: true } });
  const pick = (apps: string[]) =>
    useChatStore.setState({ settings: { ...useChatStore.getState().settings, filters: { apps, kb: [] } } });

  it('sends the others and stores none of the closed one with the question', () => {
    pick(['a1', 'lost']);
    lose('lost');
    const request = buildStreamChatRequestForSlot(useChatStore.getState().createSlot(null), 'Q');
    expect(request?.filters.apps).toEqual(['a1']);
    expect(JSON.stringify(request)).not.toContain('lost');
  });

  it('sends nothing with no other picked, unless the question names a source', () => {
    lose('a1');
    const slotId = useChatStore.getState().createSlot(null);
    expect(buildStreamChatRequestForSlot(slotId, 'Q')).toBeNull();
    const named = buildStreamChatRequestForSlot(slotId, 'Q', question(['r1']));
    expect(named?.filters).toMatchObject({ apps: [], records: ['r1'] });
    expect(JSON.stringify(named)).not.toContain('a1');
  });

  it('a closed pick the question names is still picked after a reload, so the next question is not asked in everything', () => {
    pick(['a1', 'lost']);
    lose('a1');
    lose('lost');
    const slotId = useChatStore.getState().createSlot(null);
    const asked = buildStreamChatRequestForSlot(slotId, 'Q', question(['a1']));
    expect(asked?.filters.apps).toEqual(['a1']);
    expect(asked?.appliedFilters?.apps).toEqual([expect.objectContaining({ id: 'a1', mentioned: true, picked: true })]);
    pick([]);
    restoreAppliedFilters(asked?.appliedFilters, false);
    expect(useChatStore.getState().settings.filters.apps).toEqual(['a1']);
    expect(buildStreamChatRequestForSlot(slotId, 'and then?')).toBeNull();
  });

  it('goes out in agent mode with internal search off, says so to the server and does not carry the closed one', () => {
    lose('a1');
    const { settings } = useChatStore.getState();
    useChatStore.setState({
      settings: { ...settings, queryMode: 'agent', agentCapabilities: { ...settings.agentCapabilities, internalSearch: false } },
    });
    const request = buildStreamChatRequestForSlot(useChatStore.getState().createSlot(null), 'Q');
    expect(request).toMatchObject({ chatMode: 'agent', filters: { apps: [], kb: [] }, agentCapabilities: { internalSearch: false } });
    expect(JSON.stringify(request)).not.toContain('a1');
  });

  it('is held up while the switches it is sent with search, whatever the general one says', () => {
    lose('a1');
    const { settings } = useChatStore.getState();
    const slotId = useChatStore.getState().createSlot('conv-1');
    // Where the chat is could not be read yet: it is sent with the switches of the project the address names.
    useChatStore.setState({
      addressProjectId: 'p1',
      scopedAgentCapabilities: { [projectCapabilitiesKey('p1')]: { ...settings.agentCapabilities, internalSearch: true } },
      settings: { ...settings, queryMode: 'agent', agentCapabilities: { ...settings.agentCapabilities, internalSearch: false } },
    });
    expect(picksAreClosed(useChatStore.getState(), slotId)).toBe(true);
    expect(buildStreamChatRequestForSlot(slotId, 'Q')).toBeNull();
    useChatStore.setState({ addressProjectId: null });
    expect(picksAreClosed(useChatStore.getState(), slotId)).toBe(false);
    expect(buildStreamChatRequestForSlot(slotId, 'Q')).toMatchObject({ agentCapabilities: { internalSearch: false } });
  });

  it('after a reload a deleted source counts as closed: alone nothing is sent, beside an open one only that one goes', () => {
    const node = (id: string) => ({ id, name: id, nodeType: 'app', connector: 'KB' });
    const gone = { ...node('gone'), deleted: true };
    const slotId = useChatStore.getState().createSlot(null);
    restoreAppliedFilters({ apps: [gone], kb: [] }, false);
    expect(buildStreamChatRequestForSlot(slotId, 'Q')).toBeNull();
    restoreAppliedFilters({ apps: [gone, node('open')], kb: [] }, false);
    const request = buildStreamChatRequestForSlot(slotId, 'Q');
    expect(request?.filters.apps).toEqual(['open']);
    expect(JSON.stringify(request)).not.toContain('gone');
  });

  it('declining a tool goes through, in the sources as picked and never in everything; allowing it waits for others', () => {
    lose('a1');
    const slotId = useChatStore.getState().createSlot(null);
    const deny = buildStreamChatRequestForSlot(slotId, 'Tool approval: deny', undefined, { approvalId: 'ap-1', decision: 'deny' });
    expect(deny).toMatchObject({ toolApproval: { decision: 'deny' }, filters: { apps: ['a1'] } });
    expect(buildStreamChatRequestForSlot(slotId, 'Tool approval: allow', undefined, { approvalId: 'ap-1', decision: 'allow' })).toBeNull();
  });

  it('a web search looks in no source, so it goes; a turn that runs in Agent mode all the same does not', () => {
    lose('a1');
    useChatStore.setState({ settings: { ...useChatStore.getState().settings, queryMode: 'web-search' } });
    const slotId = useChatStore.getState().createSlot(null);
    expect(buildStreamChatRequestForSlot(slotId, 'Q')).not.toBeNull();
    expect(buildStreamChatRequestForSlot(slotId, 'Q', undefined, undefined, { agentMode: true })).toBeNull();
  });

  describe('and a question that goes all the same leaves the chat limited, in the chat reopened too', () => {
    const settings = (patch: object) => useChatStore.setState({ settings: { ...useChatStore.getState().settings, ...patch } });
    const agentOff = () =>
      settings({ queryMode: 'agent', agentCapabilities: { ...useChatStore.getState().settings.agentCapabilities, internalSearch: false } });
    const before: AppliedFilters = { apps: [{ id: 'a1', name: 'A1', nodeType: 'app', connector: 'KB' }], kb: [] };

    it.each([
      ['agent mode with internal search off', agentOff, undefined],
      ['web search', () => settings({ queryMode: 'web-search' }), undefined],
      ['a source named with @', () => undefined, ['r1']],
    ] as const)('%s', (_way, choose, mentions) => {
      const mode = useChatStore.getState().settings;
      lose('a1');
      const slotId = useChatStore.getState().createSlot(null);
      choose();
      const asked = buildStreamChatRequestForSlot(slotId, 'Q', mentions ? question([...mentions]) : undefined);
      expect(asked?.appliedFilters?.narrowed).toBe(true);
      expect(JSON.stringify(asked)).not.toContain('a1');

      const next = (questions: (AppliedFilters | undefined)[]) => {
        useChatStore.setState({ settings: { ...mode, filters: { apps: [], kb: [] } } });
        restoreAppliedFilters(filtersToRestore(questions, false), false);
        return buildStreamChatRequestForSlot(slotId, 'and then?');
      };
      expect(next([before, asked?.appliedFilters])).toBeNull();
      // Not on the picks of the question before it: one of them may have been taken off since.
      expect(useChatStore.getState().settings.filters.apps).toHaveLength(1);
      expect(useChatStore.getState().settings.filters.apps).not.toContain('a1');
      expect(next([asked?.appliedFilters])).toBeNull();
      expect(next([undefined, asked?.appliedFilters])).toBeNull();
      // The picks were taken off since.
      expect(next([before, asked?.appliedFilters, undefined])?.filters).toEqual({ apps: [], kb: [] });
      // Also once the source can be opened again: it is picked anew.
      useChatStore.setState((s) => ({ collectionMetaCache: { ...s.collectionMetaCache, a1: { ...s.collectionMetaCache.a1!, unavailable: false } } }));
      expect(next([before, asked?.appliedFilters])).toBeNull();
      const picked = buildStreamChatRequestForSlot(slotId, 'and then?', question(['a1']));
      expect(picked?.filters.apps).toEqual(['a1']);
    });

    it('declining a tool in the chat reopened looks in no source, and names none', () => {
      restoreAppliedFilters(filtersToRestore([{ apps: [], kb: [], narrowed: true }], false), false);
      const [standIn] = useChatStore.getState().settings.filters.apps;
      const slotId = useChatStore.getState().createSlot(null);
      const deny = buildStreamChatRequestForSlot(slotId, 'Tool approval: deny', undefined, { approvalId: 'ap-1', decision: 'deny' });
      expect(deny).toMatchObject({ filters: { apps: [], kb: [] }, appliedFilters: { apps: [], kb: [], narrowed: true }, noSources: true });
      expect(JSON.stringify(deny)).not.toContain(standIn);
    });

    it('asked again, it goes in what is picked now, and not at all when that is closed too', () => {
      const stored: AppliedFilters = { apps: [], kb: [], narrowed: true };
      const slotId = useChatStore.getState().createSlot(null);
      const again = () => buildStreamChatRequestForSlot(slotId, 'Q', undefined, undefined, { resend: stored });
      expect(again()).toMatchObject({ filters: { apps: ['a1'] }, appliedFilters: { apps: [{ id: 'a1' }] } });
      expect(again()?.appliedFilters).not.toHaveProperty('narrowed');
      lose('a1');
      expect(again()).toBeNull();
    });

    it.each([true, false])('a chat that left its project names no source of its last question there (narrowed %s): it stays on none', (narrowed) => {
      pick([]);
      restoreAppliedFilters(filtersToRestore([{ ...before, narrowed: true }, { apps: [], kb: [], narrowed }], false), false);
      expect(buildStreamChatRequestForSlot(useChatStore.getState().createSlot(null), 'Q')).toBeNull();
    });
  });

  /** Opened by its bare address, or by someone removed from the project since: the page has the chat, not the project. */
  describe('a project’s chat without its project, whose last question there listed no source', () => {
    const NONE = { apps: [], kb: [] };
    const openChat = (narrowed: boolean) => {
      useChatStore.setState((s) => ({ settings: { ...s.settings, filters: { apps: [], kb: [] } } }));
      restoreAppliedFilters(filtersToRestore([{ ...NONE, narrowed }], false), false);
      const slotId = useChatStore.getState().createSlot('conv-1');
      useChatStore.getState().updateSlot(slotId, { projectId: 'p1' });
      return slotId;
    };

    it.each([true, false])('asks in no source, and says that the chat is limited (narrowed %s)', (narrowed) => {
      const slotId = openChat(narrowed);
      const [standIn] = useChatStore.getState().settings.filters.apps;
      const request = buildStreamChatRequestForSlot(slotId, 'and then?');
      expect(request).toMatchObject({ filters: NONE, noSources: true, appliedFilters: { ...NONE, narrowed: true } });
      expect(JSON.stringify(request)).not.toContain(standIn);
      // The next one too, once the chat has left the project on the server.
      expect(buildStreamChatRequestForSlot(slotId, 'and now?')).toMatchObject({ noSources: true, appliedFilters: { narrowed: true } });
    });

    it('a web search and a source named with @ keep the chat limited for the next question', () => {
      const slotId = openChat(true);
      const named = buildStreamChatRequestForSlot(slotId, 'Q', question(['r1']));
      expect(named).toMatchObject({ filters: { records: ['r1'] }, appliedFilters: { narrowed: true } });
      expect(named).not.toHaveProperty('noSources');
      useChatStore.setState((s) => ({ settings: { ...s.settings, queryMode: 'web-search' } }));
      expect(buildStreamChatRequestForSlot(slotId, 'Q')?.appliedFilters).toEqual({ ...NONE, narrowed: true });
    });

    it('goes on in a source that is picked now, and in everything only when nothing was limited', () => {
      const slotId = openChat(true);
      useChatStore.getState().setFilters({ apps: ['a1'], kb: [] });
      const picked = buildStreamChatRequestForSlot(slotId, 'Q');
      expect(picked?.filters.apps).toEqual(['a1']);
      expect(picked).not.toHaveProperty('noSources');
      useChatStore.getState().setFilters({ apps: [], kb: [] });
      expect(buildStreamChatRequestForSlot(slotId, 'Q')).not.toHaveProperty('noSources');
    });

    it.each([
      ['every source off', NONE],
      ['only sources shown without their id', { apps: [{ redacted: true, name: 'Restricted source' }], kb: [] } as unknown as AppliedFilters],
    ])('Try again of a question with %s asks in no source either', (_label, appliedFilters) => {
      const slotId = openChat(true);
      const again = retryTurnMessage({ question: 'Q', appliedFilters, exactScope: true }) as ThreadMessageLike;
      expect(buildStreamChatRequestForSlot(slotId, 'Q', again)).toMatchObject({
        filters: NONE,
        noSources: true,
        appliedFilters: { ...NONE, narrowed: true },
      });
    });
  });

  it('Try again sends what is left of the question’s own scope', () => {
    lose('a1');
    const node = (id: string) => ({ id, name: id, nodeType: 'app', connector: 'KB' });
    const again = retryTurnMessage({ question: 'Q', appliedFilters: { apps: [node('a1'), node('a2')], kb: [] } }) as ThreadMessageLike;
    const request = buildStreamChatRequestForSlot(useChatStore.getState().createSlot(null), 'Q', again);
    expect(request?.filters.apps).toEqual(['a2']);
    expect(request?.appliedFilters?.apps).toEqual([node('a2')]);
  });

  it('an agent’s chat keeps its own sources, which the server decides on', () => {
    lose('a1');
    useChatStore.setState({ agentKnowledgeDefaults: { apps: ['a1'], kb: [] } });
    const slotId = useChatStore.getState().createSlot('conv-1');
    useChatStore.getState().updateSlot(slotId, { threadAgentId: 'ops-quokka' });
    expect(buildStreamChatRequestForSlot(slotId, 'Q')?.filters.apps).toEqual(['a1']);
  });

  it('a queued question waits first in line with the reason, and is not tried over and over', () => {
    const slotId = useChatStore.getState().createSlot(null);
    queueSend(slotId, { query: 'later' });
    lose('a1');
    expect(sendNextQueued(slotId)).toBe(false);
    const [first] = queueOf(useChatStore.getState().slots[slotId]);
    expect(first).toMatchObject({ query: 'later', failed: expect.any(String) });
  });
});
