import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, screen, within } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { installBrowserShims, openPaletteSections, renderInTheme } from './agent-builder-harness';
import type { BuilderSidebarToolset } from '@/app/(main)/toolsets/api';
import type { McpMyServerEntry } from '../../../workspace/mcp-servers/types';
import type { Edge, Node } from '@xyflow/react';
import type { TFunction } from 'i18next';
import type { Connector } from '@/app/(main)/workspace/connectors/types';
import type { FlowNodeData, NodeTemplate } from '../types';
import { useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import { useUserStore } from '@/lib/store/user-store';
import {
  filterMcpServerTools,
  filterPaletteGroup,
  filterTemplatesBySearch,
  filterToolsetTools,
  matchesPaletteSearch,
} from '../sidebar-utils';

vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('../components/sidebar-web-search-section', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../components/sidebar-web-search-section')>()),
  AgentBuilderWebSearchSection: () => null,
}));
const webSearch = vi.hoisted(() => ({ configured: [] as { provider: string }[] }));
vi.mock('../hooks/use-web-search-config', () => ({
  useWebSearchConfig: () => ({ configuredProviders: webSearch.configured, loading: false, error: null, reload: async () => {} }),
}));

// A catalog with one server nobody added, ranked as the backend would for a search.
const mcpApi = vi.hoisted(() => ({
  getCatalog: vi.fn(async (params?: { search?: string }) => {
    const linear = {
      typeId: 'linear', displayName: 'Linear', description: 'Issues.', transport: 'streamable_http', defaultAuthMode: 'oauth',
      supportedAuthModes: ['oauth'], args: [], requiredEnv: [], optionalEnv: [], defaultScopes: [], supportsDcr: true, tags: [],
      category: 'projects', capabilities: ['Plan cycles and projects'],
    };
    const hit = params?.search?.includes('cycles');
    return { templates: params?.search ? (hit ? [{ ...linear, matchedCapability: 'Plan cycles and projects' }] : []) : [linear], total: 1 };
  }),
  getPopular: vi.fn(async () => []),
}));
vi.mock('../../../workspace/mcp-servers/api', () => ({ McpServersApi: mcpApi }));
// The setup form has its own tests; here it only reports a save.
vi.mock('../../../workspace/mcp-servers/team/components/mcp-instance-config-panel', () => ({
  McpInstanceConfigPanel: (props: { onSaved: (saved: { id: string; created: boolean }) => void }) => (
    <button type="button" onClick={() => props.onSaved({ id: 'new-1', created: true })}>
      Save it
    </button>
  ),
}));

import { AgentBuilderSidebar } from '../components/agent-builder-sidebar';
import { addNodeAtViewportCenter } from '../components/canvas-drop-handler';
import { PaletteTapAddContext } from '../components/sidebar-draggable-row';

function toolset(overrides: Partial<BuilderSidebarToolset> = {}): BuilderSidebarToolset {
  return {
    name: 'gmail', normalized_name: 'gmail', displayName: 'Gmail', description: 'Read and send email',
    iconPath: '', category: 'app', toolCount: 2,
    tools: [
      { name: 'send_email', fullName: 'gmail.send_email', description: 'Send a message' },
      { name: 'search_emails', fullName: 'gmail.search_emails', description: 'Find messages' },
    ],
    isConfigured: true, isAuthenticated: true, isFromRegistry: false, instanceId: 'inst-gmail',
    instanceName: 'Team Gmail', toolsetType: 'gmail', scope: 'org', ...overrides,
  };
}

function mcpServer(overrides: Partial<McpMyServerEntry> = {}): McpMyServerEntry {
  return {
    _id: 'mcp-1', name: 'Docs Server', typeId: 'docs', authMode: 'none', isAuthenticated: true,
    tools: [{ name: 'lookup_page', namespacedName: 'docs.lookup_page', description: 'Fetch a wiki page', inputSchema: {} }],
    ...overrides,
  } as McpMyServerEntry;
}

function template(overrides: Partial<NodeTemplate>): NodeTemplate {
  return { type: 'x', label: 'X', description: '', icon: '', defaultConfig: {}, category: 'llm', ...overrides };
}

const templates: NodeTemplate[] = [
  template({ type: 'llm-gpt', label: 'GPT-4o', description: 'openAI model', defaultConfig: { provider: 'openAI', modelName: 'gpt-4o' } }),
  template({ type: 'llm-sonnet', label: 'Claude Sonnet', description: 'anthropic model', defaultConfig: { provider: 'anthropic' } }),
  template({ type: 'kb-group', label: 'Collections', category: 'knowledge' }),
  template({ type: 'kb-1', label: 'Sales playbook', category: 'knowledge' }),
  template({ type: 'kb-2', label: 'Engineering wiki', category: 'knowledge' }),
  template({ type: 'skill-pdf', label: 'Pdf', description: 'Work with PDF files', category: 'skills', defaultConfig: { skillName: 'pdf' } }),
  template({ type: 'skill-xlsx', label: 'Xlsx', description: 'Spreadsheets', category: 'skills', defaultConfig: { skillName: 'xlsx' } }),
];

describe('palette search helpers', () => {
  it('matches case-insensitively, trims the query and treats an empty query as a match', () => {
    expect(matchesPaletteSearch('  GMAIL ', 'Team Gmail')).toBe(true);
    expect(matchesPaletteSearch('', 'anything')).toBe(true);
    expect(matchesPaletteSearch('drive', 'Gmail', undefined, null)).toBe(false);
  });

  it('shows every item when the query names the group, matching items otherwise, and null when nothing matches', () => {
    const items = ['Send', 'Search'];
    expect(filterPaletteGroup('mail', ['Gmail'], items, (i) => [i])).toEqual(items);
    expect(filterPaletteGroup('sea', ['Gmail'], items, (i) => [i])).toEqual(['Search']);
    expect(filterPaletteGroup('zzz', ['Gmail'], items, (i) => [i])).toBeNull();
    // A group that names the query still shows even without items.
    expect(filterPaletteGroup('gmail', ['Gmail'], [], () => [])).toEqual([]);
  });

  it('filters toolset tools by toolset name, tool name and tool description', () => {
    expect(filterToolsetTools(toolset(), 'gmail')).toHaveLength(2);
    expect(filterToolsetTools(toolset(), 'team')).toHaveLength(2);
    expect(filterToolsetTools(toolset(), 'send_')?.map((t) => t.name)).toEqual(['send_email']);
    expect(filterToolsetTools(toolset(), 'find')?.map((t) => t.name)).toEqual(['search_emails']);
    expect(filterToolsetTools(toolset(), 'drive')).toBeNull();
  });

  it('filters MCP servers by server name and tool name/description', () => {
    expect(filterMcpServerTools(mcpServer(), 'docs server')).toHaveLength(1);
    expect(filterMcpServerTools(mcpServer(), 'wiki')).toHaveLength(1);
    expect(filterMcpServerTools(mcpServer(), 'gmail')).toBeNull();
  });

  it('filters node templates without failing on missing descriptions', () => {
    const noDescription = template({ label: 'Plain', description: undefined as unknown as string });
    expect(filterTemplatesBySearch([noDescription], 'plain')).toEqual([noDescription]);
    expect(filterTemplatesBySearch(templates, 'SONNET').map((t) => t.type)).toEqual(['llm-sonnet']);
  });
});

function renderSidebar(extra: Partial<React.ComponentProps<typeof AgentBuilderSidebar>> = {}) {
  const view = renderInTheme(
    <AgentBuilderSidebar
      open
      width={320}
      loading={false}
      nodeTemplates={templates}
      availableSkills={[]}
      configuredConnectors={[]}
      toolsets={[toolset()]}
      activeToolsetTypeKeys={new Set()}
      toolsetMergeCheckNodes={[]}
      refreshToolsets={async () => {}}
      mcpServers={[mcpServer()]}
      mcpMergeCheckNodes={[]}
      refreshMcpServers={async () => {}}
      onNotify={vi.fn()}
      webSearchAttached={null}
      {...extra}
    />,
  );
  return view;
}

const typeQuery = (value: string) =>
  fireEvent.change(screen.getByPlaceholderText('Search nodes…'), { target: { value } });

beforeEach(() => {
  installBrowserShims();
  useFeatureFlagsStore.setState({ flags: { ENABLE_MCP: true, ENABLE_ACTIONS: true, ENABLE_SKILLS: true } });
  useUserStore.setState({ profile: { isAdmin: true } } as never);
  webSearch.configured = [];
});

afterEach(() => {
  cleanup();
});

describe('the palette while closed', () => {
  it('says on each section header how many items it holds', () => {
    renderSidebar();
    const mcp = screen.getByRole('button', { name: /^MCP servers/, expanded: false });
    expect(mcp.querySelector('.agent-builder-section-count')?.textContent).toBe('1');
  });

  it('opens and closes a group when its name is clicked, not only its chevron', () => {
    renderSidebar();
    fireEvent.click(screen.getByRole('button', { name: /^Tools/ }));
    const row = document.querySelector('.agent-builder-sidebar-category-row') as HTMLElement;
    const chevron = row.querySelector('[aria-expanded]') as HTMLElement;
    const name = row.querySelector('[draggable], .rt-Text') as HTMLElement;
    expect(chevron.getAttribute('aria-expanded')).toBe('false');
    fireEvent.click(name);
    expect(chevron.getAttribute('aria-expanded')).toBe('true');
    fireEvent.click(name);
    expect(chevron.getAttribute('aria-expanded')).toBe('false');
  });

  it('hides from a button in its own header', () => {
    const onHide = vi.fn();
    renderSidebar({ onHide });
    fireEvent.click(screen.getByRole('button', { name: 'Hide palette' }));
    expect(onHide).toHaveBeenCalledTimes(1);
  });
});

describe('palette search box', () => {
  it('filters every section, opens the ones with matches and hides the rest', () => {
    renderSidebar();
    // AI models start collapsed; MCP server rows start collapsed.
    expect(screen.queryByText('GPT-4o')).toBeNull();
    expect(screen.queryByText('lookup_page')).toBeNull();

    typeQuery('sonnet');
    expect(screen.getByText('Claude Sonnet')).toBeTruthy();
    expect(screen.queryByText('GPT-4o')).toBeNull();
    expect(screen.queryByText('Knowledge')).toBeNull();
    expect(screen.queryByText('Skills')).toBeNull();

    typeQuery('wiki');
    expect(screen.getByText('Engineering wiki')).toBeTruthy();
    expect(screen.queryByText('Sales playbook')).toBeNull();
    // The MCP tool matches on its description, so its server opens.
    expect(screen.getByText('Lookup Page')).toBeTruthy();
    expect(screen.queryByText('Team Gmail')).toBeNull();

    typeQuery('send_');
    expect(screen.getByText('Team Gmail')).toBeTruthy();
    expect(screen.getByText('Send Email')).toBeTruthy();
    expect(screen.queryByText('Search Emails')).toBeNull();

    typeQuery('pdf');
    expect(screen.getByText('Pdf')).toBeTruthy();
    expect(screen.queryByText('Xlsx')).toBeNull();

    typeQuery('zzqxv');
    expect(screen.getByText('No results found')).toBeTruthy();
    expect(screen.queryByText('Tools')).toBeNull();
  });

  it('answers a search nothing in the palette matches from the MCP catalog', async () => {
    renderSidebar();
    typeQuery('plan cycles');

    expect(screen.getByText('No results found')).toBeTruthy();
    expect(await screen.findByText('From the catalog')).toBeTruthy();
    expect(screen.getByText('Linear')).toBeTruthy();
    expect(screen.getByText('Plan cycles and projects')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Browse MCP servers' })).toBeTruthy();
  });

  it('clears the search after adding a server from the catalog, so the new one and its sign-in are in view', async () => {
    renderSidebar();
    // Closed before searching (the default): adding still opens it.
    expect(screen.queryByText('Docs Server')).toBeNull();
    typeQuery('plan cycles');

    fireEvent.click(within(await screen.findByTestId('mcp-builder-from-catalog')).getByRole('button', { name: 'Add' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Add to your organization' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Save it' }));

    expect((screen.getByPlaceholderText('Search nodes…') as HTMLInputElement).value).toBe('');
    expect(screen.getByText('Docs Server')).toBeTruthy();
  });

  it('restores the palette when the query is cleared', () => {
    renderSidebar();
    typeQuery('pdf');
    expect(screen.getByText('Pdf')).toBeTruthy();
    typeQuery('');
    // Back to the closed sections the palette starts with, every one of them listed.
    for (const title of ['AI models', 'Knowledge', 'Tools', 'MCP servers', 'Skills']) {
      expect(screen.getByRole('button', { name: new RegExp(`^${title}`), expanded: false })).toBeTruthy();
    }
    expect(screen.queryByText('Pdf')).toBeNull();
    expect(screen.queryByText('No results found')).toBeNull();
  });

  it('counts only the web search providers this user can see', () => {
    // Serper needs setup: an admin sees it unconfigured, a member only once it is configured.
    renderSidebar();
    typeQuery('serper');
    expect(screen.queryByText('No results found')).toBeNull();
    cleanup();

    useUserStore.setState({ profile: { isAdmin: false } } as never);
    renderSidebar();
    typeQuery('serper');
    expect(screen.getByText('No results found')).toBeTruthy();
    cleanup();

    webSearch.configured = [{ provider: 'serper' }];
    renderSidebar();
    typeQuery('serper');
    expect(screen.queryByText('No results found')).toBeNull();
  });
});

describe('adding a knowledge group', () => {
  const drive = (key: string, name: string) => ({ _key: key, name, type: 'DRIVE', appGroup: 'Google', scope: 'team' }) as Connector;
  const connectors = [drive('c-1', 'Team Drive'), drive('c-2', 'Team Drive'), drive('c-3', 'Legal Drive')];
  const all: NodeTemplate[] = [
    template({ type: 'app-group', label: 'Apps', category: 'knowledge' }),
    template({ type: 'app-team-drive', label: 'Team Drive', category: 'knowledge' }),
    template({ type: 'app-legal-drive', label: 'Legal Drive', category: 'knowledge' }),
    template({ type: 'kb-group', label: 'Collections', category: 'knowledge', defaultConfig: { selectedKBs: ['1', '2', '3'] } }),
    template({ type: 'kb-1', label: 'Sales playbook', category: 'knowledge', defaultConfig: { kbId: '1' } }),
    template({ type: 'kb-2', label: 'Engineering wiki', category: 'knowledge', defaultConfig: { kbId: '2' } }),
    template({ type: 'kb-3', label: 'Sales wiki', category: 'knowledge', defaultConfig: { kbId: '3' } }),
  ].map((tmpl) => ({ ...tmpl, outputs: ['context'] }));
  const agent = {
    id: 'agent-core-1', type: 'flowNode', position: { x: 0, y: 0 },
    data: { id: 'agent-core-1', type: 'agent-core', label: 'Agent', config: {}, inputs: ['knowledge'], outputs: [] },
  } as Node<FlowNodeData>;
  let nodes: Node<FlowNodeData>[];
  let edges: Edge[];
  const onError = vi.fn();
  const add = (data: Record<string, string>) => {
    ({ nodes, edges } = addNodeAtViewportCenter({
      data, nodes, edges,
      reactFlow: { screenToFlowPosition: (p) => p },
      canvas: { getBoundingClientRect: () => ({ left: 0, top: 0, width: 400, height: 600 }) } as Element,
      drop: {
        nodeTemplates: all, configuredConnectors: connectors, activeAgentConnectors: [], readOnly: false, onError,
        t: ((key: string) => key) as unknown as TFunction,
      },
    }));
  };
  const added = () => nodes.slice(1).map((n) => n.data.config?.kbId ?? n.data.config?.connectorInstanceId ?? n.data.type);
  const groupRow = (label: string) =>
    screen.getByText(label, { selector: '.agent-builder-sidebar-category-row *' }).closest('.agent-builder-sidebar-category-row') as HTMLElement;
  const addGroup = (label: string) => fireEvent.click(within(groupRow(label)).getByRole('button', { name: 'Add to canvas' }));

  beforeEach(() => {
    nodes = [agent];
    edges = [];
    onError.mockClear();
    renderPalette();
  });

  function renderPalette(collectionsUnread = false) {
    const paging = (hasMore: boolean) => ({ hasMore, total: null, loadingMore: false, more: async () => {} });
    renderInTheme(
      <PaletteTapAddContext.Provider value={add}>
        <AgentBuilderSidebar
          open width={320} loading={false} nodeTemplates={all} availableSkills={[]} configuredConnectors={connectors}
          toolsets={[]} activeToolsetTypeKeys={new Set()} toolsetMergeCheckNodes={[]} refreshToolsets={async () => {}}
          mcpServers={[]} mcpMergeCheckNodes={[]} refreshMcpServers={async () => {}} onNotify={vi.fn()} webSearchAttached={null}
          catalogs={{ knowledgeBases: paging(collectionsUnread), connectors: paging(false), toolsets: paging(false) }}
        />
      </PaletteTapAddContext.Provider>,
    );
  }

  it('adds only the collections a search shows, each joined to the agent', () => {
    typeQuery('playbook');
    addGroup('Collections');
    expect(added()).toEqual(['1']);

    // The one that is on the canvas already is passed over without a word.
    typeQuery('sales');
    addGroup('Collections');
    expect(added()).toEqual(['1', '3']);
    expect(onError).not.toHaveBeenCalled();
    expect(edges.map((e) => [e.source, e.targetHandle])).toEqual(nodes.slice(1).map((n) => [n.id, 'knowledge']));

    addGroup('Collections');
    expect(added()).toEqual(['1', '3']);
    expect(onError.mock.calls).toEqual([['agentBuilder.dropDuplicateKB']]);
  });

  it('dragging the group carries what its button adds', () => {
    typeQuery('playbook');
    const data: Record<string, string> = {};
    const handle = groupRow('Collections').querySelector('[draggable="true"]') as HTMLElement;
    fireEvent.dragStart(handle, { dataTransfer: { setData: (k: string, v: string) => void (data[k] = v) } });
    add(data);
    expect(added()).toEqual(['1']);
  });

  it('adds only the apps a search shows, two of one name as two cards', () => {
    typeQuery('team drive');
    addGroup('Apps');
    expect(added()).toEqual(['c-1', 'c-2']);
    expect(new Set(nodes.map((n) => n.id)).size).toBe(3);
  });

  it('adds the whole group as one card without a search', () => {
    openPaletteSections();
    addGroup('Collections');
    expect(added()).toEqual(['kb-group']);
    expect(nodes[1].data.config?.selectedKBs).toEqual(['1', '2', '3']);
  });

  it('a search that shows every collection adds that one card too, but not while some are still unread', () => {
    typeQuery('collections');
    addGroup('Collections');
    expect(added()).toEqual(['kb-group']);

    cleanup();
    nodes = [agent];
    renderPalette(true);
    typeQuery('collections');
    addGroup('Collections');
    expect(added()).toEqual(['1', '2', '3']);
  });
});

describe('R30-LAT-FU-1: the palette pages and searches the catalogs on the server', () => {
  const paging = (overrides: Partial<{ hasMore: boolean; total: number | null }> = {}) => ({
    hasMore: false,
    total: null,
    loadingMore: false,
    more: vi.fn(async () => {}),
    ...overrides,
  });

  it('asks the server once per pause in typing, with the trimmed query, and clears it when the box empties', async () => {
    vi.useFakeTimers();
    try {
      const onSearchCatalogs = vi.fn(async () => {});
      renderSidebar({ onSearchCatalogs, catalogs: { knowledgeBases: paging(), connectors: paging(), toolsets: paging() } });
      await vi.advanceTimersByTimeAsync(0);
      onSearchCatalogs.mockClear();
      typeQuery('pla');
      typeQuery('playbook ');
      await vi.advanceTimersByTimeAsync(299);
      expect(onSearchCatalogs).not.toHaveBeenCalled();
      await vi.advanceTimersByTimeAsync(1);
      expect(onSearchCatalogs.mock.calls).toEqual([['playbook']]);
      typeQuery('');
      await vi.advanceTimersByTimeAsync(0);
      expect(onSearchCatalogs).toHaveBeenLastCalledWith('');
    } finally {
      vi.useRealTimers();
    }
  });

  it("Show more on Collections reads the catalog's next page once the rows read are all shown, and counts what the org holds", () => {
    const collections = paging({ hasMore: true, total: 250 });
    renderSidebar({ catalogs: { knowledgeBases: collections, connectors: paging(), toolsets: paging() } });
    openPaletteSections();
    const more = screen.getByRole('button', { name: 'Show more (248)' });
    fireEvent.click(more);
    expect(collections.more).toHaveBeenCalledTimes(1);
  });
});
