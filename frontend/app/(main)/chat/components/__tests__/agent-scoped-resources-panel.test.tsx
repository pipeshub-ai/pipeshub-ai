import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { en } from '@/lib/__tests__/test-i18n';
import { useChatStore } from '@/chat/store';
import { buildAgentChatMcpGroups } from '@/app/(main)/agents/api';
import type { AgentDetail } from '@/app/(main)/agents/types';

const api = vi.hoisted(() => ({ getNodeChildren: vi.fn(), searchNodes: vi.fn() }));

vi.mock('@/app/(main)/knowledge-base/api', () => ({
  KnowledgeHubApi: {
    getNodeChildren: (...args: unknown[]) => api.getNodeChildren(...args),
    searchNodes: (...args: unknown[]) => api.searchNodes(...args),
  },
}));
vi.mock('@/app/components/theme-provider', () => ({ useThemeAppearance: () => ({ appearance: 'light' }) }));

import { AgentScopedResourcesPanel } from '../chat-panel/expansion-panels/agent-scoped-resources-panel';

const drive = { id: 'drive-1', label: 'Engineering Drive', kind: 'Drive' };

beforeEach(() => {
  api.getNodeChildren.mockResolvedValue({ items: [], pagination: { nextCursor: null } });
  useChatStore.setState({
    collectionMetaCache: {},
    collectionNamesCache: {},
    agentSidebarAgentId: 'agent-1',
    agentKnowledgeScope: null,
    agentChatConnectors: [
      { id: 'jira-1', label: 'Jira', connectorKind: 'Jira' },
      { id: 'group-x', label: 'Specs space', connectorKind: 'Drive', nodeType: 'recordGroup', source: drive },
      { id: 'folder-y', label: 'Roadmaps', connectorKind: 'Drive', nodeType: 'folder', source: drive },
    ],
    agentKnowledgeCollectionRows: [],
    agentKnowledgeDefaults: { apps: ['jira-1'], kb: [], recordGroups: ['group-x'], records: ['folder-y'] },
    agentChatToolGroups: [],
    agentChatMcpGroups: [],
  });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

function renderPanel() {
  return render(
    <Theme>
      <AgentScopedResourcesPanel />
    </Theme>
  );
}

describe('Agent chat sources panel', () => {
  it('lists the nodes a connector is limited to under that connector, by name', () => {
    renderPanel();

    expect(screen.getByText('· 2 selected')).toBeTruthy();
    const group = screen.getByText('Engineering Drive').parentElement!.parentElement!;
    expect(within(group).getByText('Specs space')).toBeTruthy();
    expect(within(group).getByText('Roadmaps')).toBeTruthy();
    // A connector used as a whole is a row of its own, not under a heading.
    expect(screen.getByText('Jira')).toBeTruthy();
    expect(within(group).queryByText('Jira')).toBeNull();

    // The heading folds its nodes away like a connector row, with no checkbox of its own.
    expect(within(group).getAllByRole('checkbox')).toHaveLength(2);
    fireEvent.click(screen.getByRole('button', { name: 'Hide what is in Engineering Drive' }));
    expect(screen.getByText('Specs space').closest('[style*="display: none"]')).toBeTruthy();
  });

  it('counts what a connector is limited to, not what the search left of it', () => {
    renderPanel();

    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'roadmaps' } });

    expect(screen.queryByText('Specs space')).toBeNull();
    expect(screen.getByText('Roadmaps')).toBeTruthy();
    expect(screen.getByText('· 2 selected')).toBeTruthy();
  });

  it('keeps a connector\'s nodes when the search matches the connector name', () => {
    renderPanel();

    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'engineering' } });

    expect(screen.getByText('Specs space')).toBeTruthy();
    expect(screen.getByText('Roadmaps')).toBeTruthy();
    expect(screen.queryByText('Jira')).toBeNull();
  });

  it('searches under the agent\'s own sources, not everywhere', async () => {
    api.searchNodes.mockResolvedValue({ items: [], pagination: { nextCursor: null } });
    renderPanel();

    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'budget' } });

    await waitFor(() => expect(api.searchNodes).toHaveBeenCalledTimes(3));
    const parents = api.searchNodes.mock.calls.map(([params]) => (params as { parent: { id: string } }).parent.id);
    expect(parents.sort()).toEqual(['folder-y', 'group-x', 'jira-1']);
    for (const [params] of api.searchNodes.mock.calls) {
      expect((params as { origins?: string }).origins).toBeUndefined();
    }
    await waitFor(() => expect(screen.getByText('No connectors found')).toBeTruthy());
    expect(within(document.body).queryByText('Specs space')).toBeNull();
  });
});

describe('Project chat sources panel: sources with no name, or that cannot be opened', () => {
  const IDS = ['app-pend-1', 'app-revoked-2', 'kb-pend-3', 'kb-revoked-4', 'kb-ok-5'];
  /** What a person or a screen reader is given: the text, and every aria-label, title and alt. */
  const shown = () =>
    [
      document.body.textContent ?? '',
      ...[...document.querySelectorAll('[aria-label],[title],[alt]')].flatMap((el) => ['aria-label', 'title', 'alt'].map((a) => el.getAttribute(a) ?? '')),
    ].join('\n');
  const count = (text: string, part: string) => text.split(part).length - 1;

  beforeEach(() => {
    api.getNodeChildren.mockImplementation(() => new Promise(() => {}));
    api.searchNodes.mockImplementation(() => new Promise(() => {}));
    useChatStore.setState({
      projectScope: {
        projectId: 'p1',
        connectors: [
          { id: 'app-pend-1', label: '', connectorKind: '' },
          // Saved with a name, refused for this person since.
          { id: 'app-revoked-2', label: 'Old app name', connectorKind: 'JIRA' },
        ],
        knowledgeCollectionRows: [
          { id: 'kb-pend-3', name: '', sourceType: 'KB' },
          { id: 'kb-revoked-4', name: 'Secret plan', sourceType: 'KB' },
          { id: 'kb-ok-5', name: 'Real OK name', sourceType: 'KB' },
        ],
        knowledgeDefaults: { apps: ['app-pend-1', 'app-revoked-2'], kb: ['kb-pend-3', 'kb-revoked-4', 'kb-ok-5'] },
        linkedKnowledgeBaseId: null,
        toolGroups: [],
        mcpGroups: [],
        toolCatalogFullNames: [],
      },
      projectKnowledgeScope: null,
      collectionMetaCache: {
        'app-pend-1': { name: '', nodeType: 'app', connector: '' },
        'app-revoked-2': { name: 'Old app name', nodeType: 'app', connector: 'JIRA', ancestorIds: [], unavailable: true },
        'kb-pend-3': { name: '', nodeType: 'recordGroup', connector: 'KB' },
        'kb-revoked-4': { name: 'Secret plan', nodeType: 'recordGroup', connector: 'KB', ancestorIds: [], unavailable: true },
        'kb-ok-5': { name: 'Real OK name', nodeType: 'recordGroup', connector: 'KB', ancestorIds: ['root'] },
      },
      collectionNamesCache: { 'app-revoked-2': 'Old app name', 'kb-revoked-4': 'Secret plan', 'kb-ok-5': 'Real OK name' },
    } as never);
  });

  const renderProjectPanel = () =>
    render(
      <Theme>
        <AgentScopedResourcesPanel scope="project" />
      </Theme>
    );

  it('says each is loading or cannot be opened, never an id or a name known before', () => {
    renderProjectPanel();
    const connectors = shown();
    expect(count(document.body.textContent ?? '', 'Loading…')).toBe(1);
    expect(count(document.body.textContent ?? '', "A source you can't open")).toBe(1);
    fireEvent.click(screen.getByRole('tab', { name: /collections/i }));
    const collections = shown();
    expect(count(document.body.textContent ?? '', 'Loading…')).toBe(1);
    expect(count(document.body.textContent ?? '', "A source you can't open")).toBe(1);
    expect(collections).toContain('Real OK name');
    for (const old of ['Old app name', 'Secret plan']) expect(connectors + collections, old).not.toContain(old);
    for (const id of IDS) expect(connectors + collections, id).not.toContain(id);
  });

  it('says that no source is searched for a selection of closed sources only, not for the project\'s own', () => {
    const hidden = { apps: [], kb: [], records: ['hidden-1'] };
    useChatStore.setState((s) => ({
      projectScope: { ...s.projectScope!, connectors: [], knowledgeCollectionRows: [], knowledgeDefaults: hidden },
      projectKnowledgeScope: null,
    }));
    renderProjectPanel();
    // Nothing narrowed: the server searches what the project stores.
    expect(screen.queryByText(en.chat.agentResources.knowledgeScopeClearedWarning)).toBeNull();

    act(() => useChatStore.setState({ projectKnowledgeScope: hidden }));
    expect(screen.getByText(en.chat.agentResources.knowledgeScopeClearedWarning)).toBeTruthy();

    act(() => useChatStore.setState({ projectKnowledgeScope: { apps: [], kb: [] } }));
    expect(screen.getByText(en.chat.agentResources.knowledgeScopeClearedWarning)).toBeTruthy();
  });

  it('does not find a source that cannot be opened by a name known before', () => {
    renderProjectPanel();
    fireEvent.click(screen.getByRole('tab', { name: /collections/i }));
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'secret' } });
    expect(screen.queryByText("A source you can't open")).toBeNull();
    expect(shown()).not.toContain('Secret plan');
  });
});

describe('Agent chat MCP tab', () => {
  it("shows an attached server's own logo, on its tools too", () => {
    const agent = {
      mcpServers: [
        {
          _key: 'srv-1',
          name: 'atlassian_rovo',
          // Renamed in the builder: the logo still comes from the catalog type.
          displayName: 'Team wiki',
          typeId: 'atlassian_rovo',
          instanceId: 'inst-1',
          tools: [{ name: 'search', fullName: 'mcp_atlassian_rovo_search' }],
        },
      ],
    } as unknown as AgentDetail;
    useChatStore.setState({ agentChatMcpGroups: buildAgentChatMcpGroups(agent) });
    renderPanel();

    fireEvent.click(screen.getByRole('tab', { name: 'MCP' }));
    expect(screen.getByText('Team wiki')).toBeTruthy();
    expect(screen.getAllByRole('img', { name: 'atlassian icon' })).toHaveLength(1);

    fireEvent.click(screen.getByRole('button', { name: 'Expand' }));
    expect(screen.getAllByRole('img', { name: 'atlassian icon' })).toHaveLength(2);
  });
});

describe('Agent chat Actions and MCP tabs follow the "+" menu Actions switch', () => {
  it('turns both tabs off while Actions is off for this agent', () => {
    useChatStore.setState({ scopedAgentCapabilities: { 'agent-1': { internalSearch: true, webSearch: true, actions: false } } });
    renderPanel();
    expect(screen.getByRole('tab', { name: 'MCP' }).hasAttribute('disabled')).toBe(true);
    expect(screen.getByRole('tab', { name: 'Actions' }).hasAttribute('disabled')).toBe(true);
    expect(screen.queryByRole('note')).toBeNull();
  });

  it('keeps both tabs on by default', () => {
    useChatStore.setState({ scopedAgentCapabilities: {} });
    renderPanel();
    expect(screen.getByRole('tab', { name: 'MCP' }).hasAttribute('disabled')).toBe(false);
    expect(screen.getByRole('tab', { name: 'Actions' }).hasAttribute('disabled')).toBe(false);
  });

  it('says why, instead of a disabled tab\'s list, when Internal search and Actions are both off', () => {
    useChatStore.setState({ scopedAgentCapabilities: { 'agent-1': { internalSearch: false, webSearch: true, actions: false } } });
    renderPanel();
    expect(screen.getByRole('note').textContent).toBe(en.chat.agentResources.allTabsOff);
    expect(screen.queryByPlaceholderText(/search/i)?.closest('[style*="display: none"]')).toBeTruthy();
  });
});
