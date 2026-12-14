import { beforeEach, describe, expect, it, vi } from 'vitest';
import '@/lib/__tests__/test-i18n';
import { refusal } from '../../__tests__/refusal';

const api = vi.hoisted(() => ({
  fetchAllAgentsArchivedConversations: vi.fn(),
  getAgents: vi.fn(),
  fetchArchivedConversations: vi.fn(),
}));
vi.mock('../api', () => ({ ArchivedChatsApi: api }));

import { useArchivedChatsStore } from '../store';

const groupsResponse = {
  groups: [
    {
      agentKey: 'agent-1',
      conversations: [],
      pagination: { page: 1, limit: 5, totalCount: 0, hasNextPage: false },
    },
  ],
  agentPagination: { page: 1, totalCount: 1, hasNextPage: false },
};

describe('archived chats store: agent groups', () => {
  beforeEach(() => {
    useArchivedChatsStore.setState(useArchivedChatsStore.getInitialState(), true);
    vi.clearAllMocks();
    api.fetchAllAgentsArchivedConversations.mockResolvedValue(groupsResponse);
  });

  it('names each group from the agent list, asked without the global toast', async () => {
    api.getAgents.mockResolvedValue({ agents: [{ _key: 'agent-1', name: 'Support bot' }] });

    await useArchivedChatsStore.getState().loadAgentArchivedConversations();

    const state = useArchivedChatsStore.getState();
    expect(state.agentGroups.map((g) => [g.agentKey, g.agentName])).toEqual([['agent-1', 'Support bot']]);
    expect(api.getAgents).toHaveBeenCalledWith({ limit: 200 }, { suppressErrorToast: true });
  });

  it('still lists the archived agent chats, without names, when the agent list fails', async () => {
    api.getAgents.mockRejectedValue(new Error('Service unavailable'));

    await useArchivedChatsStore.getState().loadAgentArchivedConversations();

    const state = useArchivedChatsStore.getState();
    expect(state.agentGroupsError).toBeNull();
    expect(state.isLoadingAgentGroups).toBe(false);
    expect(state.agentGroups.map((g) => [g.agentKey, g.agentName])).toEqual([['agent-1', null]]);
    expect(state.agentNameMap).toEqual({});
  });

  it('still shows the error, and why, when the archived groups themselves fail', async () => {
    api.fetchAllAgentsArchivedConversations.mockRejectedValue(refusal(503, 'Service unavailable'));
    api.getAgents.mockResolvedValue({ agents: [] });

    await useArchivedChatsStore.getState().loadAgentArchivedConversations();

    const state = useArchivedChatsStore.getState();
    expect(state.agentGroupsError).toBe("Couldn't load archived chats. Service unavailable. Reference: req-e9e");
    expect(state.agentGroups).toEqual([]);
  });
});

describe('archived chats store: opening a chat', () => {
  beforeEach(() => {
    useArchivedChatsStore.setState(useArchivedChatsStore.getInitialState(), true);
    vi.clearAllMocks();
  });

  it("says what failed and why, in the reader's language, not the server's bare words", async () => {
    api.fetchArchivedConversations.mockRejectedValue(refusal(403, 'This chat was shared with someone else'));

    await useArchivedChatsStore.getState().loadConversation('c-1', 'Plan');

    expect(useArchivedChatsStore.getState().conversationError).toBe(
      "Couldn't load this chat. This chat was shared with someone else. Reference: req-e9e",
    );
  });

  it('never shows technical text', async () => {
    api.fetchArchivedConversations.mockRejectedValue(refusal(500, 'MongoServerError: E11000 duplicate key'));

    await useArchivedChatsStore.getState().loadConversation('c-1', 'Plan');

    expect(useArchivedChatsStore.getState().conversationError).toBe("Couldn't load this chat.");
  });
});
