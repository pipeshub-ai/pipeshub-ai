import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, cleanup } from '@testing-library/react';

const captured = vi.hoisted(() => ({
  props: null as null | Record<string, unknown>,
  agentId: null as string | null,
}));

vi.mock('@assistant-ui/react', () => ({
  useAui: () => ({ thread: () => ({ append: vi.fn() }) }),
}));

vi.mock('../../chat-input', () => ({
  ChatInput: (props: Record<string, unknown>) => {
    captured.props = props;
    return <textarea aria-label="Message composer" />;
  },
}));

vi.mock('@/chat/hooks/use-effective-agent-id', () => ({
  useEffectiveAgentId: () => captured.agentId,
}));

vi.mock('@/chat/utils/fetch-models-for-context', () => ({
  fetchModelsForContext: () => Promise.resolve(),
}));

const checks = vi.hoisted(() => ({ running: null as Promise<void> | null }));
vi.mock('@/chat/utils/check-sources', () => ({ checkSources: () => null, sourceChecksDone: () => checks.running }));

const search = vi.hoisted(() => vi.fn());
vi.mock('@/chat/api', () => ({ ChatApi: { search: (...args: unknown[]) => search(...args) } }));

import { restoreAppliedFilters } from '@/chat/utils/restore-applied-filters';
import { ChatInputWrapper } from '../chat-input-wrapper';
import { useChatStore } from '@/chat/store';
import { useToastStore } from '@/lib/store/toast-store';
import { ErrorType } from '@/lib/api/api-error';

beforeEach(() => {
  captured.props = null;
  captured.agentId = null;
});

afterEach(() => cleanup());

describe('ChatInputWrapper', () => {
  it('keeps unsent text in the main chat composer', () => {
    render(<ChatInputWrapper />);

    expect(captured.props?.persistDraft).toBe(true);
  });

  it('keeps unsent text in an agent chat composer too, and tells it which agent', () => {
    captured.agentId = 'agent-7';

    render(<ChatInputWrapper />);

    expect(captured.props?.persistDraft).toBe(true);
    expect(captured.props?.agentId).toBe('agent-7');
    expect(captured.props?.isAgentChat).toBe(true);
  });
});

describe('ChatInputWrapper search', () => {
  type Send = (message: string) => Promise<void>;
  const send = (q: string) => (captured.props?.onSend as Send)(q);

  beforeEach(() => {
    search.mockReset();
    useChatStore.getState().reset();
    useChatStore.getState().setMode('search');
  });

  it('searches as before and says the attached files were not used', async () => {
    search.mockResolvedValue({ searchId: 's1', searchResponse: { searchResults: [] } });
    useToastStore.setState({ toasts: [] });
    render(<ChatInputWrapper />);
    const sendFiles = captured.props?.onSend as (m: string, a?: unknown[]) => Promise<void | boolean>;
    const files = [{ recordId: 'rec-1' }];

    await expect(sendFiles('alpha', files)).resolves.toBeUndefined();
    expect(search).toHaveBeenCalledTimes(1);
    expect(useToastStore.getState().toasts.map((x) => x.title)).toContain(
      "Search doesn't use attachments, so your files weren't included.",
    );

    useToastStore.setState({ toasts: [] });
    await expect(sendFiles('beta')).resolves.toBeUndefined();
    expect(search).toHaveBeenCalledTimes(2);
    expect(useToastStore.getState().toasts).toEqual([]);
  });

  it('drops a search that was closed while it ran', async () => {
    let answer: (v: unknown) => void = () => {};
    search.mockReturnValue(new Promise((resolve) => { answer = resolve; }));
    render(<ChatInputWrapper />);

    const pending = send('alpha');
    expect(useChatStore.getState().searchQuery).toBe('alpha');
    useChatStore.getState().clearSearchResults();
    answer({ searchId: 's1', searchResponse: { searchResults: [{ content: 'old' }] } });
    await pending;

    const state = useChatStore.getState();
    expect(state.searchResults).toEqual([]);
    expect(state.searchQuery).toBe('');
    expect(state.isSearching).toBe(false);
  });

  it("keeps the query and the server's reason when there is nothing to search", async () => {
    search.mockRejectedValue({
      type: ErrorType.NOT_FOUND,
      message: 'No documents are available for you to search yet.',
      details: { apiStatus: 'accessible_records_not_found' },
    });
    render(<ChatInputWrapper />);

    await send('alpha');

    const state = useChatStore.getState();
    expect(state.searchQuery).toBe('alpha');
    expect(state.searchError).toBeNull();
    expect(state.searchResponseMeta?.message).toBe('No documents are available for you to search yet.');
  });

  it('keeps the query when the search fails', async () => {
    search.mockRejectedValue({ type: ErrorType.SERVER_ERROR, message: 'Search is unavailable.' });
    render(<ChatInputWrapper />);

    await send('alpha');

    const state = useChatStore.getState();
    expect(state.searchQuery).toBe('alpha');
    expect(state.searchError).toBe('Search is unavailable.');
  });

  it('hands the notice codes of a search that found nothing to the results view', async () => {
    const notices = [{ code: 'connector_syncing', connectorName: 'Jira' }];
    search.mockRejectedValue({ type: ErrorType.NOT_FOUND, message: 'none', details: { accessNotices: notices } });
    render(<ChatInputWrapper />);

    await send('alpha');

    const state = useChatStore.getState();
    expect(state.searchError).toBeNull();
    expect((state.searchResponseMeta?.searchResponse as { accessNotices?: unknown }).accessNotices).toEqual(notices);
  });

  it('words a search that could not check access itself, not with the server\'s text', async () => {
    search.mockRejectedValue({
      type: ErrorType.SERVER_ERROR,
      message: 'raw server words',
      statusCode: 503,
      details: { accessNotices: [{ code: 'check_unavailable' }] },
    });
    render(<ChatInputWrapper />);

    await send('alpha');

    expect(useChatStore.getState().searchError).toBe("We couldn't check which documents you have access to just now, so no results are shown. Please try again in a minute.");
  });
});

// A search run inside a project once reached the whole org. It must send the project's id and the project's own
// sources (or the narrowing picked in this chat), as a chat question in the project does.
describe('ChatInputWrapper search inside a project', () => {
  type Send = (message: string) => Promise<void>;
  const send = (q: string) => (captured.props?.onSend as Send)(q);
  const APP = '0b9f8d4e-1111-4a2b-9c3d-000000000001';
  const KB = '0b9f8d4e-2222-4a2b-9c3d-000000000002';
  const GROUP = '0b9f8d4e-3333-4a2b-9c3d-000000000003';
  const ELSEWHERE = '0b9f8d4e-4444-4a2b-9c3d-000000000004';
  const PROJECT_ID = '66f0c1a2b3c4d5e6f7a8b9c0';

  beforeEach(() => {
    search.mockReset();
    search.mockResolvedValue({ searchId: 's1', searchResponse: { searchResults: [] } });
    useChatStore.getState().reset();
    useChatStore.getState().setMode('search');
    // A source picked outside the project stays in the global filters; the project's search must not send it.
    useChatStore.setState((s) => ({ settings: { ...s.settings, filters: { apps: [ELSEWHERE], kb: [] } } }));
    useChatStore.setState({
      projectScope: {
        projectId: PROJECT_ID,
        connectors: [],
        knowledgeCollectionRows: [],
        knowledgeDefaults: { apps: [APP], kb: [KB], recordGroups: [GROUP] },
        linkedKnowledgeBaseId: 'linked-kb',
        toolGroups: [],
        mcpGroups: [],
        toolCatalogFullNames: [],
      },
      projectKnowledgeScope: null,
    });
  });

  afterEach(() => {
    useChatStore.setState({ projectScope: null, projectKnowledgeScope: null });
  });

  it("sends the project's id and no source when nothing is narrowed: the server searches the whole project", async () => {
    render(<ChatInputWrapper />);

    await send('GRANITE-5528');

    expect(search).toHaveBeenCalledTimes(1);
    const [body] = search.mock.calls[0];
    expect(body).toMatchObject({ query: 'GRANITE-5528', projectId: PROJECT_ID });
    expect(body.filters).toEqual({ apps: [], kb: [] });
  });

  it('sends the narrowing picked in this chat, not the whole project', async () => {
    useChatStore.setState({ projectKnowledgeScope: { apps: [], kb: [KB] } });
    render(<ChatInputWrapper />);

    await send('GRANITE-5528');

    const [body] = search.mock.calls[0];
    expect(body.projectId).toBe(PROJECT_ID);
    expect(body.filters).toEqual({ apps: [], kb: [KB] });
  });

  it('outside a project, sends the composer filters and no project, as before', async () => {
    useChatStore.setState({ projectScope: null });
    render(<ChatInputWrapper />);

    await send('GRANITE-5528');

    const [body] = search.mock.calls[0];
    expect(body).not.toHaveProperty('projectId');
    expect(body.filters).toEqual({ apps: [ELSEWHERE], kb: [] });
  });
});

describe("ChatInputWrapper with a picked source the person can't open any more", () => {
  type Send = (message: string) => Promise<void | boolean>;
  const closed = { name: '', nodeType: 'app', connector: 'KB', unavailable: true };
  const pick = (apps: string[]) => useChatStore.getState().setFilters({ apps, kb: [] });

  beforeEach(() => {
    search.mockReset().mockResolvedValue({ searchId: 's1', searchResponse: { searchResults: [] } });
    useToastStore.setState({ toasts: [] });
    useChatStore.getState().reset();
    useChatStore.setState({ collectionMetaCache: { lost: closed } });
  });

  it.each(['chat', 'search'] as const)('keeps the question in the box and says why when nothing else is picked (%s)', async (mode) => {
    useChatStore.getState().setMode(mode);
    pick(['lost']);
    render(<ChatInputWrapper />);

    await expect((captured.props?.onSend as Send)('alpha')).resolves.toBe(false);
    expect(search).not.toHaveBeenCalled();
    expect(useChatStore.getState().activeSlotId).toBeNull();
    expect(useToastStore.getState().toasts).toHaveLength(1);
  });

  it('searches in the others', async () => {
    useChatStore.getState().setMode('search');
    pick(['lost', 'open']);
    render(<ChatInputWrapper />);

    await (captured.props?.onSend as Send)('alpha');
    expect(search.mock.calls[0][0].filters).toMatchObject({ apps: ['open'] });
  });

  describe('after a reload of a chat limited to a source that was deleted since', () => {
    const node = (id: string) => ({ id, name: id, nodeType: 'app', connector: 'KB' });
    const reload = (...others: string[]) => {
      useChatStore.setState({ collectionMetaCache: {} });
      restoreAppliedFilters({ apps: [{ ...node('gone'), deleted: true }, ...others.map(node)], kb: [] }, false);
    };

    it.each(['chat', 'search'] as const)('sends nothing and says why (%s)', async (mode) => {
      useChatStore.getState().setMode(mode);
      reload();
      render(<ChatInputWrapper />);

      await expect((captured.props?.onSend as Send)('alpha')).resolves.toBe(false);
      expect(search).not.toHaveBeenCalled();
      expect(useChatStore.getState().activeSlotId).toBeNull();
      expect(useToastStore.getState().toasts).toHaveLength(1);
    });

    it('searches in the open one only', async () => {
      useChatStore.getState().setMode('search');
      reload('open');
      render(<ChatInputWrapper />);

      await (captured.props?.onSend as Send)('alpha');
      expect(search.mock.calls[0][0].filters.apps).toEqual(['open']);
    });
  });

  it.each([
    ['another chat', () => useChatStore.setState({ activeSlotId: useChatStore.getState().createSlot('conv-2') })],
    ["an agent's new chat", () => window.history.replaceState(null, '', '/chat/?agentId=agent-9')],
  ])('asks nothing in %s opened while it waited, and says so', async (_label, open) => {
    useChatStore.getState().setMode('search');
    pick(['open']);
    checks.running = Promise.resolve().then(open);
    render(<ChatInputWrapper />);

    try {
      await expect((captured.props?.onSend as Send)('alpha')).resolves.toBe(false);
      expect(search).not.toHaveBeenCalled();
      expect(useToastStore.getState().toasts).toHaveLength(1);
    } finally {
      window.history.replaceState(null, '', '/');
      checks.running = null;
    }
  });

  it('waits for a check still running before it decides', async () => {
    useChatStore.setState({ collectionMetaCache: {} });
    useChatStore.getState().setMode('search');
    pick(['late']);
    checks.running = new Promise<void>((resolve) => {
      setTimeout(() => {
        useChatStore.getState().setCollectionMetaCache({ late: closed });
        resolve();
      }, 5);
    });
    render(<ChatInputWrapper />);

    try {
      await expect((captured.props?.onSend as Send)('alpha')).resolves.toBe(false);
      expect(search).not.toHaveBeenCalled();
    } finally {
      checks.running = null;
    }
  });
});
