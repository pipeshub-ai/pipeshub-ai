import { beforeEach, describe, expect, it, vi } from 'vitest';

const api = vi.hoisted(() => ({
  fetchAllAgentsArchivedConversations: vi.fn(),
  getAgents: vi.fn(),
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

  it('still shows the error when the archived groups themselves fail', async () => {
    api.fetchAllAgentsArchivedConversations.mockRejectedValue(new Error('Service unavailable'));
    api.getAgents.mockResolvedValue({ agents: [] });

    await useArchivedChatsStore.getState().loadAgentArchivedConversations();

    const state = useArchivedChatsStore.getState();
    expect(state.agentGroupsError).toBe('Service unavailable');
    expect(state.agentGroups).toEqual([]);
  });
});
