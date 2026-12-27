import React, { useState } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import { useChatStore } from '@/chat/store';
import type { ChatKnowledgeFilters } from '@/chat/types';

const api = vi.hoisted(() => ({ listCollectionsForChat: vi.fn(), getNodeChildren: vi.fn(), searchNodes: vi.fn() }));

vi.mock('@/chat/api', () => ({
  ChatApi: { listCollectionsForChat: (...args: unknown[]) => api.listCollectionsForChat(...args) },
}));
vi.mock('@/app/(main)/knowledge-base/api', () => ({
  KnowledgeHubApi: {
    getNodeChildren: (...args: unknown[]) => api.getNodeChildren(...args),
    searchNodes: (...args: unknown[]) => api.searchNodes(...args),
  },
}));
vi.mock('@/chat/hooks/use-main-chat-connector-default-hint', () => ({
  useMainChatConnectorDefaultHint: () => false,
}));

import { CollectionsTab } from '../chat-panel/expansion-panels/connectors-collections/collections-tab';
import { KnowledgeHubViewerContext } from '@/app/(main)/knowledge-base/knowledge-hub-viewer';

const EMPTY: ChatKnowledgeFilters = { apps: [], kb: [] };

const root = (id: string, name: string, hasChildren: boolean, origin = 'COLLECTION') => ({
  id,
  name,
  nodeType: 'app',
  hasChildren,
  origin,
  connector: origin === 'COLLECTION' ? 'KB' : 'Jira',
});
const child = (id: string, name: string, nodeType: string, hasChildren = false) => ({ id, name, nodeType, hasChildren });
const page = (items: unknown[], nextCursor: string | null = null) => ({ items, pagination: { nextCursor } });

// GS-Alpha > A (folder) > a1.md, and GS-Alpha > root.md; Jira > PT (record group)
const CHILDREN: Record<string, ReturnType<typeof page>> = {
  alpha: page([child('folder-a', 'A', 'folder', true), child('root-md', 'root.md', 'record')]),
  'folder-a': page([child('a1-md', 'a1.md', 'record')]),
  jira: page([child('group-pt', 'PT', 'recordGroup', true)]),
};

const onSelectionChange = vi.fn<(next: ChatKnowledgeFilters) => void>();
const latest = () => onSelectionChange.mock.lastCall?.[0];

function Host({
  initial = EMPTY,
  filterMode,
}: {
  initial?: ChatKnowledgeFilters;
  filterMode?: 'connectors' | 'collections';
}) {
  const [selection, setSelection] = useState(initial);
  return (
    <Theme>
      <CollectionsTab
        filterMode={filterMode}
        selection={selection}
        onSelectionChange={(next) => {
          onSelectionChange(next);
          setSelection(next);
        }}
      />
    </Theme>
  );
}

const checkbox = (name: string) => screen.getByRole('checkbox', { name });
const expand = (name: string) => fireEvent.click(screen.getByRole('button', { name: `Show what is in ${name}` }));

beforeEach(() => {
  useChatStore.setState({ collectionMetaCache: {}, collectionNamesCache: {} });
  api.listCollectionsForChat.mockResolvedValue({
    knowledgeBases: [root('alpha', 'GS-Alpha', true), root('empty', 'GS-Empty', false), root('jira', 'Jira', true, 'CONNECTOR')],
    nextCursor: null,
  });
  api.getNodeChildren.mockImplementation(async (_type: string, id: string) => CHILDREN[id] ?? page([]));
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('Picker tree — expanding', () => {
  it('lists the apps first and loads nothing under them until one is expanded', async () => {
    render(<Host />);

    expect(await screen.findByText('GS-Alpha')).toBeTruthy();
    expect(screen.getByText('Jira')).toBeTruthy();
    expect(api.getNodeChildren).not.toHaveBeenCalled();
    expect(screen.queryByRole('button', { name: 'Show what is in GS-Empty' })).toBeNull();
  });

  it('loads the children of an expanded node, folders and files alike, a page at a time', async () => {
    render(<Host />);
    await screen.findByText('GS-Alpha');

    expand('GS-Alpha');

    expect(await screen.findByText('root.md')).toBeTruthy();
    expect(api.getNodeChildren).toHaveBeenCalledWith('app', 'alpha', {
      onlyContainers: false,
      limit: 20,
      sortBy: 'name',
      sortOrder: 'asc',
      quiet: true,
    });
    expect(screen.queryByRole('button', { name: 'Show what is in root.md' })).toBeNull();

    expand('A');
    expect(await screen.findByText('a1.md')).toBeTruthy();
    expect(api.getNodeChildren).toHaveBeenLastCalledWith('folder', 'folder-a', expect.objectContaining({ limit: 20 }));
  });

  it('fetches the next page with the cursor the server issued', async () => {
    api.getNodeChildren.mockImplementation(async (_type: string, _id: string, params: { cursor?: string }) =>
      params.cursor === 'next-1'
        ? page([child('f2', 'second.md', 'record')])
        : page([child('f1', 'first.md', 'record')], 'next-1'),
    );
    render(<Host />);
    await screen.findByText('GS-Alpha');
    expand('GS-Alpha');
    await screen.findByText('first.md');

    fireEvent.click(screen.getByRole('button', { name: 'Load more' }));

    expect(await screen.findByText('second.md')).toBeTruthy();
    expect(screen.getByText('first.md')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Load more' })).toBeNull();
  });

  it('keeps what was loaded when a node is collapsed and expanded again', async () => {
    render(<Host />);
    await screen.findByText('GS-Alpha');
    expand('GS-Alpha');
    await screen.findByText('root.md');

    fireEvent.click(screen.getByRole('button', { name: 'Hide what is in GS-Alpha' }));
    expand('GS-Alpha');

    expect(api.getNodeChildren).toHaveBeenCalledTimes(1);
  });

  it('says so when a node has nothing under it, and offers a retry when loading fails', async () => {
    api.getNodeChildren.mockResolvedValueOnce(page([]));
    render(<Host />);
    await screen.findByText('GS-Alpha');
    expand('GS-Alpha');
    expect(await screen.findByText('Nothing here')).toBeTruthy();

    api.getNodeChildren.mockRejectedValueOnce(new Error('boom'));
    expand('Jira');
    fireEvent.click(await screen.findByRole('button', { name: 'Try again' }));
    expect(await screen.findByText('PT')).toBeTruthy();
  });
});

describe('Picker tree — selecting', () => {
  it('sends an app or a collection under apps, a record group and a folder under their own keys', async () => {
    render(<Host />);
    await screen.findByText('GS-Alpha');
    expand('GS-Alpha');
    expand('Jira');
    await screen.findByText('PT');
    await screen.findByText('A');

    fireEvent.click(checkbox('GS-Empty'));
    fireEvent.click(checkbox('PT'));
    fireEvent.click(checkbox('A'));

    expect(latest()).toEqual({ apps: ['empty'], kb: [], recordGroups: ['group-pt'], records: ['folder-a'] });
  });

  it('shows everything under a selected node as selected and locked, and what is above it as partly selected', async () => {
    render(<Host />);
    await screen.findByText('GS-Alpha');
    expand('GS-Alpha');
    await screen.findByText('A');
    expand('A');
    await screen.findByText('a1.md');

    fireEvent.click(checkbox('A'));

    expect(checkbox('A').getAttribute('aria-checked')).toBe('true');
    expect(checkbox('a1.md').getAttribute('aria-checked')).toBe('true');
    expect((checkbox('a1.md') as HTMLButtonElement).disabled).toBe(true);
    expect(checkbox('GS-Alpha').getAttribute('aria-checked')).toBe('mixed');
    expect(checkbox('root.md').getAttribute('aria-checked')).toBe('false');

    fireEvent.click(checkbox('a1.md'));
    expect(latest()?.records).toEqual(['folder-a']);
  });

  it('replaces what was selected under a node when the node itself is selected', async () => {
    render(<Host />);
    await screen.findByText('GS-Alpha');
    expand('GS-Alpha');
    await screen.findByText('A');
    fireEvent.click(checkbox('A'));
    fireEvent.click(checkbox('root.md'));
    expect(latest()?.records).toEqual(['folder-a', 'root-md']);

    fireEvent.click(checkbox('GS-Alpha'));

    expect(latest()).toEqual({ apps: ['alpha'], kb: [], recordGroups: [], records: [] });
    expect((checkbox('A') as HTMLButtonElement).disabled).toBe(true);
  });

  it('remembers the name of a selected node for its pill', async () => {
    render(<Host />);
    await screen.findByText('GS-Alpha');
    expand('GS-Alpha');
    await screen.findByText('A');

    fireEvent.click(checkbox('A'));

    const { collectionNamesCache, collectionMetaCache } = useChatStore.getState();
    expect(collectionNamesCache['folder-a']).toBe('A');
    expect(collectionMetaCache['folder-a']).toMatchObject({ nodeType: 'folder', ancestorIds: ['alpha'] });
  });

  it('shows a selection restored from an earlier message, and its parents once its row is on screen', async () => {
    render(<Host initial={{ apps: [], kb: [], records: ['folder-a'] }} />);
    await screen.findByText('GS-Alpha');
    expand('GS-Alpha');
    await screen.findByText('A');

    expect(checkbox('A').getAttribute('aria-checked')).toBe('true');
    await waitFor(() => expect(checkbox('GS-Alpha').getAttribute('aria-checked')).toBe('mixed'));
  });
});

describe('Picker tree — a selection this session did not pick from the tree', () => {
  // Restored from a message, handed over from All Records, or saved on an agent or a project.
  const crumbs = (...path: Array<[string, string, string]>) =>
    path.map(([id, name, nodeType]) => ({ id, name, nodeType }));

  beforeEach(() => {
    api.getNodeChildren.mockImplementation(async (_type: string, id: string, params: { include?: string }) =>
      params.include === 'breadcrumbs'
        ? { ...page([]), breadcrumbs: crumbs(['alpha', 'GS-Alpha', 'app'], ['folder-a', 'A', 'folder'], [id, 'Specs', 'folder']) }
        : (CHILDREN[id] ?? page([])),
    );
  });

  it('shows what is above it as partly selected without anything being opened', async () => {
    render(<Host initial={{ apps: [], kb: [], records: ['restored-1'] }} />);
    await screen.findByText('GS-Alpha');

    await waitFor(() => expect(checkbox('GS-Alpha').getAttribute('aria-checked')).toBe('mixed'));
    expect(api.getNodeChildren).toHaveBeenCalledWith('record', 'restored-1', {
      onlyContainers: false,
      limit: 1,
      include: 'breadcrumbs',
      quiet: true,
    });
    expect(useChatStore.getState().collectionMetaCache['restored-1']).toMatchObject({
      name: 'Specs',
      ancestorIds: ['alpha', 'folder-a'],
    });
  });

  it('marks a source the user cannot open as unavailable instead of naming it by id', async () => {
    api.getNodeChildren.mockImplementation(async (_type: string, id: string, params: { include?: string }) => {
      if (params.include === 'breadcrumbs' && id === 'gone-1') throw Object.assign(new Error('Node not found'), { statusCode: 404 });
      return CHILDREN[id] ?? page([]);
    });
    render(<Host initial={{ apps: [], kb: [], records: ['gone-1'] }} />);
    await screen.findByText('GS-Alpha');

    await waitFor(() => expect(useChatStore.getState().collectionMetaCache['gone-1']?.unavailable).toBe(true));
  });

  it('asks again about a closed collection ticked while something under it is picked', async () => {
    useChatStore.setState({
      collectionMetaCache: { alpha: { name: 'GS-Alpha', nodeType: 'app', connector: 'KB', ancestorIds: [], unavailable: true } },
    });
    render(<Host initial={{ apps: [], kb: [], records: ['restored-3'] }} />);
    await screen.findByText('GS-Alpha');
    await waitFor(() => expect(checkbox('GS-Alpha').getAttribute('aria-checked')).toBe('mixed'));

    fireEvent.click(checkbox('GS-Alpha'));

    await waitFor(() => expect(useChatStore.getState().collectionMetaCache.alpha?.unavailable).toBe(false));
  });

  it('looks a record group up as a record group', async () => {
    render(<Host initial={{ apps: [], kb: [], recordGroups: ['restored-group'] }} />);
    await screen.findByText('GS-Alpha');

    await waitFor(() =>
      expect(api.getNodeChildren).toHaveBeenCalledWith('recordGroup', 'restored-group', expect.objectContaining({ include: 'breadcrumbs' }))
    );
    expect(api.getNodeChildren).not.toHaveBeenCalledWith('record', 'restored-group', expect.anything());
  });

  it('is replaced when the collection above it is ticked', async () => {
    render(<Host initial={{ apps: [], kb: [], records: ['restored-2'] }} />);
    await screen.findByText('GS-Alpha');
    await waitFor(() => expect(checkbox('GS-Alpha').getAttribute('aria-checked')).toBe('mixed'));

    fireEvent.click(checkbox('GS-Alpha'));

    expect(latest()).toEqual({ apps: ['alpha'], kb: [], recordGroups: [], records: [] });
  });

  it('keeps a record selected alone ticked without locking what is under it', async () => {
    render(<Host initial={{ apps: [], kb: [], recordsExact: ['folder-a'] }} />);
    await screen.findByText('GS-Alpha');
    expand('GS-Alpha');
    await screen.findByText('A');
    expand('A');
    await screen.findByText('a1.md');

    expect(checkbox('A').getAttribute('aria-checked')).toBe('true');
    expect(checkbox('a1.md').getAttribute('aria-checked')).toBe('false');
    expect((checkbox('a1.md') as HTMLButtonElement).disabled).toBe(false);
  });
});

describe('Picker tree — searching the list', () => {
  const search = (text: string) =>
    fireEvent.change(screen.getByRole('textbox'), { target: { value: text } });

  it('says so when no connector and nothing inside one matches', async () => {
    api.searchNodes.mockResolvedValue(page([]));
    render(<Host filterMode="connectors" />);
    await screen.findByText('Jira');

    search('no such connector');

    expect(screen.queryByText('Jira')).toBeNull();
    // Not said before the server has been asked.
    expect(screen.queryByText('No connectors found')).toBeNull();
    await waitFor(() => expect(api.searchNodes).toHaveBeenCalled());
    expect(api.searchNodes.mock.lastCall?.[0]).toMatchObject({ q: 'no such connector', origins: 'CONNECTOR' });
    await waitFor(() => expect(screen.getByText('No connectors found')).toBeTruthy());
  });

  it('says so when no collection and nothing inside one matches', async () => {
    api.searchNodes.mockResolvedValue(page([]));
    render(<Host filterMode="collections" />);
    await screen.findByText('GS-Alpha');

    search('no such collection');

    await waitFor(() => expect(api.searchNodes).toHaveBeenCalled());
    expect(api.searchNodes.mock.lastCall?.[0]).toMatchObject({ q: 'no such collection', origins: 'COLLECTION' });
    await waitFor(() => expect(screen.getByText('No collections found')).toBeTruthy());
  });
});

describe('Picker tree — searching below the roots', () => {
  const search = (text: string) =>
    fireEvent.change(screen.getByRole('textbox'), { target: { value: text } });
  const result = (id: string, name: string, nodeType: string, parent: { id: string; name: string }) => ({
    id,
    name,
    nodeType,
    hasChildren: false,
    origin: 'COLLECTION',
    parent: { ...parent, nodeType: 'folder' },
  });
  // Where each search result sits: GS-Alpha > Plans > quarterly-plan.md
  const placeOf: Record<string, Array<{ id: string; name: string; nodeType: string }>> = {
    'sr-file': [
      { id: 'alpha', name: 'GS-Alpha', nodeType: 'app' },
      { id: 'sr-plans', name: 'Plans', nodeType: 'folder' },
      { id: 'sr-file', name: 'quarterly-plan.md', nodeType: 'record' },
    ],
    'sr-file-2': [
      { id: 'alpha', name: 'GS-Alpha', nodeType: 'app' },
      { id: 'sr-plans-2', name: 'Plans', nodeType: 'folder' },
      { id: 'sr-file-2', name: 'quarterly-budget.md', nodeType: 'record' },
    ],
  };

  beforeEach(() => {
    api.getNodeChildren.mockImplementation(async (_type: string, id: string) =>
      placeOf[id] ? { items: [], breadcrumbs: placeOf[id] } : CHILDREN[id] ?? page([])
    );
  });

  it('lists items found at any depth with where they sit, and ticks one like any tree row', async () => {
    api.searchNodes.mockResolvedValue(page([result('sr-file', 'quarterly-plan.md', 'record', { id: 'sr-plans', name: 'Plans' })]));
    render(<Host filterMode="collections" />);
    await screen.findByText('GS-Alpha');

    search('quarterly');

    expect(await screen.findByText('quarterly-plan.md')).toBeTruthy();
    expect(api.searchNodes.mock.lastCall?.[0]).toMatchObject({ q: 'quarterly', origins: 'COLLECTION' });
    expect(await screen.findByText('GS-Alpha / Plans')).toBeTruthy();
    // Its place is looked up as the type it is.
    expect(api.getNodeChildren).toHaveBeenCalledWith('record', 'sr-file', expect.objectContaining({ include: 'breadcrumbs', quiet: true }));

    fireEvent.click(checkbox('quarterly-plan.md, GS-Alpha / Plans'));
    expect(latest()).toMatchObject({ records: ['sr-file'] });
  });

  it('cannot be ticked before it is known where it sits', async () => {
    // A ticked node above it would not show it as included yet, so it could be selected twice.
    api.getNodeChildren.mockImplementation((_type: string, id: string) =>
      id === 'sr-slow' ? new Promise(() => undefined) : Promise.resolve(CHILDREN[id] ?? page([]))
    );
    api.searchNodes.mockResolvedValue(page([result('sr-slow', 'budget-notes.md', 'record', { id: 'sr-plans-3', name: 'Plans' })]));
    render(<Host filterMode="collections" initial={{ apps: ['alpha'], kb: [] }} />);
    await screen.findByText('GS-Alpha');

    search('budget');

    await screen.findByText('budget-notes.md');
    const box = screen.getByRole('checkbox', { name: /^budget-notes\.md/ }) as HTMLButtonElement;
    expect(box.disabled).toBe(true);
    fireEvent.click(box);
    expect(onSelectionChange).not.toHaveBeenCalled();
  });

  it('shows a result inside a ticked collection as already included', async () => {
    api.searchNodes.mockResolvedValue(page([result('sr-file-2', 'quarterly-budget.md', 'record', { id: 'sr-plans-2', name: 'Plans' })]));
    render(<Host filterMode="collections" initial={{ apps: ['alpha'], kb: [] }} />);
    await screen.findByText('GS-Alpha');

    search('budget');

    await screen.findByText('GS-Alpha / Plans');
    const box = checkbox('quarterly-budget.md, GS-Alpha / Plans');
    expect(box.hasAttribute('disabled')).toBe(true);
    expect(box.getAttribute('aria-checked')).toBe('true');
  });

  it('says so when the search fails', async () => {
    api.searchNodes.mockRejectedValue(new Error('down'));
    render(<Host filterMode="collections" />);
    await screen.findByText('GS-Alpha');

    search('anything');

    expect(await screen.findByText("Couldn't search. Try again.")).toBeTruthy();
  });

  describe('an app or collection past the first page of the list', () => {
    // As the server does: a search everywhere never returns a root, a search of the roots returns nothing else.
    const rootsNamed = (...pages: ReturnType<typeof page>[]) =>
      api.searchNodes.mockImplementation(async ({ flattened, cursor }: { flattened?: boolean; cursor?: string | null }) =>
        flattened === false ? pages[cursor ? 1 : 0] : page([]),
      );

    it.each([
      ['collections', 'COLLECTION', 'KB'],
      ['connectors', 'CONNECTOR', 'Jira'],
      [undefined, undefined, 'KB'],
    ] as const)('is found by name and can be ticked (%s)', async (filterMode, origins, connector) => {
      rootsNamed(page([{ ...root('late', 'Late arrival', true, origins), connector }]));
      render(<Host filterMode={filterMode} />);
      await screen.findByRole('textbox');

      search('late arr');

      fireEvent.click(await screen.findByRole('checkbox', { name: 'Late arrival' }));
      expect(latest()).toMatchObject({ apps: ['late'] });
      expect(screen.queryByText(/No (collections|connectors)/i)).toBeNull();
      const asked = api.searchNodes.mock.calls.map(([params]) => params);
      expect(asked).toHaveLength(2);
      expect(asked[0]).toMatchObject({ q: 'late arr', flattened: false, nodeTypes: 'app' });
      expect(asked.every((params) => params.origins === origins)).toBe(true);
    });

    it('is found on a later page of the matches', async () => {
      rootsNamed(page([root('m1', 'Match one', true)], 'more-roots'), page([root('m2', 'Match two', true)]));
      render(<Host filterMode="collections" />);
      await screen.findByText('GS-Alpha');

      search('match');
      await screen.findByText('Match one');
      fireEvent.click(screen.getByRole('button', { name: 'Load more' }));

      expect(await screen.findByText('Match two')).toBeTruthy();
      expect(api.searchNodes.mock.lastCall?.[0]).toMatchObject({ cursor: 'more-roots', flattened: false, nodeTypes: 'app' });
    });

    it('is listed once when it is loaded already', async () => {
      rootsNamed(page([root('alpha', 'GS-Alpha', true)]));
      render(<Host filterMode="collections" />);
      await screen.findByText('GS-Alpha');

      search('alpha');

      await waitFor(() => expect(api.searchNodes).toHaveBeenCalledTimes(2));
      await waitFor(() => expect(screen.getAllByText('GS-Alpha')).toHaveLength(1));
    });

    it('says none was found only when the server has none', async () => {
      rootsNamed(page([]));
      render(<Host filterMode="collections" />);
      await screen.findByText('GS-Alpha');

      search('nowhere');

      expect(await screen.findByText('No collections found')).toBeTruthy();
    });
  });

  it('does not ask the server for one character', async () => {
    render(<Host filterMode="collections" />);
    await screen.findByText('GS-Alpha');

    search('q');

    await new Promise((resolve) => setTimeout(resolve, 400));
    expect(api.searchNodes).not.toHaveBeenCalled();
  });
});

describe('Picker tree — collections and connectors tabs', () => {
  it('pages over the roots of the tab it shows, not every app', async () => {
    // The server answers with collections only, though connectors were updated more recently.
    api.listCollectionsForChat.mockResolvedValue({ knowledgeBases: [root('alpha', 'GS-Alpha', true)], nextCursor: null });

    render(<Host filterMode="collections" />);

    expect(await screen.findByText('GS-Alpha')).toBeTruthy();
    expect(api.listCollectionsForChat).toHaveBeenCalledWith(expect.objectContaining({ origins: 'COLLECTION' }));
  });

  it('ignores a slower answer for the tab it just left', async () => {
    let answerConnectors: (value: unknown) => void = () => {};
    api.listCollectionsForChat.mockImplementation(({ origins }: { origins?: string }) =>
      origins === 'CONNECTOR'
        ? new Promise((resolve) => { answerConnectors = resolve; })
        : Promise.resolve({ knowledgeBases: [root('alpha', 'GS-Alpha', true)], nextCursor: null }),
    );

    const { rerender } = render(<Host filterMode="connectors" />);
    rerender(<Host filterMode="collections" />);
    expect(await screen.findByText('GS-Alpha')).toBeTruthy();

    answerConnectors({ knowledgeBases: [root('jira', 'Jira', true, 'CONNECTOR')], nextCursor: null });
    await waitFor(() => expect(screen.queryByText('Jira')).toBeNull());
    expect(screen.getByText('GS-Alpha')).toBeTruthy();
  });
});

describe('Picker tree — browsing as another viewer', () => {
  // Every listing, expansion and search goes out as the viewer.
  const VIEWER = { id: 'svc-1', base: '/api/v1/other', params: { as: 'svc-1' } };
  const asAccount = (ui: React.ReactElement) => (
    <KnowledgeHubViewerContext.Provider value={VIEWER}>{ui}</KnowledgeHubViewerContext.Provider>
  );

  it('lists, expands and searches as the viewer', async () => {
    api.searchNodes.mockResolvedValue(page([]));
    render(asAccount(<Host />));
    await screen.findByText('GS-Alpha');
    expect(api.listCollectionsForChat.mock.calls.every(([params]) => params.viewer === VIEWER)).toBe(true);

    expand('GS-Alpha');
    await screen.findByText('root.md');
    expect(api.getNodeChildren).toHaveBeenCalledWith('app', 'alpha', expect.objectContaining({ viewer: VIEWER }));

    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'budget' } });
    await waitFor(() => expect(api.searchNodes).toHaveBeenCalled());
    expect(api.searchNodes.mock.lastCall?.[0]).toMatchObject({ q: 'budget', viewer: VIEWER });
  });

  it('names no viewer when browsing as yourself', async () => {
    render(<Host />);
    await screen.findByText('GS-Alpha');
    expand('GS-Alpha');
    await screen.findByText('root.md');

    expect(api.listCollectionsForChat.mock.calls.some(([params]) => 'viewer' in params)).toBe(false);
    expect(api.getNodeChildren.mock.calls.some(([, , params]) => 'viewer' in params)).toBe(false);
  });
});

it('shows a loaded collection the server finds and the match here misses', async () => {
  const report = root('q3', 'Q3_Report', true);
  api.listCollectionsForChat.mockResolvedValue({ knowledgeBases: [report], nextCursor: null });
  api.searchNodes.mockImplementation(async ({ flattened }: { flattened?: boolean }) => page(flattened === false ? [report] : []));
  render(<Host filterMode="collections" />);
  await screen.findByText('Q3_Report');

  fireEvent.change(screen.getByRole('textbox'), { target: { value: 'q3 report' } });

  await waitFor(() => expect(api.searchNodes).toHaveBeenCalledTimes(2));
  expect(await screen.findByText('Q3_Report')).toBeTruthy();
});
