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

const { useChatStore } = await import('../store');
const { buildStreamChatRequestForSlot } = await import('../runtime');
const { restoreAppliedFilters } = await import('../utils/restore-applied-filters');
const { queueSend, queueOf } = await import('../utils/queued-send');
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
    expect(asked?.appliedFilters?.records?.[0]).not.toHaveProperty('picked');
    const next = reopenAfter(asked?.appliedFilters);
    expect(next?.filters.apps).toEqual(['a1']);
    expect(next?.filters.records ?? []).toEqual([]);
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
    expect(asked?.appliedFilters?.apps[0]).not.toHaveProperty('picked');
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
