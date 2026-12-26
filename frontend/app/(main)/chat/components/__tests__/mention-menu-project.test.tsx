import React from 'react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import { useChatStore } from '@/chat/store';
import { useAuthStore } from '@/config';
import type { MentionNode } from '@/chat/utils/node-mentions';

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

import {
  MentionMenu,
  SCOPED_SEARCH_APPS_PER_REQUEST,
  SCOPED_SEARCH_CONCURRENCY,
  SCOPED_SEARCH_DEBOUNCE_MS,
  SCOPED_SEARCH_MAX_SINGLE,
  type MentionMenuHandle,
  type MentionPick,
  type MentionSourcesOptions,
} from '../mention-menu';

const page = (items: unknown[], nextCursor: string | null = null) => ({ items, pagination: { nextCursor } });
const hubRoot = (id: string, name: string) => ({ id, name, nodeType: 'app', hasChildren: true, origin: 'CONNECTOR', connector: 'Slack' });
const record = (id: string, name: string) => ({ id, name, nodeType: 'record', hasChildren: false });

const WAIT = { timeout: 5000 };
vi.setConfig({ testTimeout: 20000 });

type SearchParams = { q: string; parent?: { id: string; nodeType: string }; connectorIds?: readonly string[]; cursor?: string; signal?: AbortSignal };
/** The scopes one search request covers: its parent, or the apps it names. */
const scopesOf = (params: SearchParams): string[] => (params.parent ? [params.parent.id] : [...(params.connectorIds ?? [])]);
const searchCalls = () => api.searchNodes.mock.calls.map(([params]) => params as SearchParams);
/** Every scope searched so far; a request with neither a parent nor apps would search every source. */
const searchedScopes = () => {
  for (const params of searchCalls()) expect(scopesOf(params).length).toBeGreaterThan(0);
  return new Set(searchCalls().flatMap(scopesOf));
};
const NOT_SEARCHED = "Some sources weren't searched. Open a source to search inside it.";

const optionNames = () => screen.getAllByRole('option').map((o) => within(o).queryByTestId('mention-label')?.textContent ?? o.textContent);

/**
 * A hub where `readable` nodes (id → name) can be opened (their place lookup answers with a breadcrumb) and any other
 * id is refused as the server refuses a node the person cannot open; `files` is what the project's own collection holds.
 */
function hub({ readable, files = {}, failing = new Set<string>() }: { readable: Record<string, string>; files?: Record<string, unknown[]>; failing?: Set<string> }) {
  api.getNodeChildren.mockImplementation((_type: string, id: string, params: { include?: string }) => {
    if (params?.include === 'breadcrumbs') {
      // A server fault, not a refusal: the lookup is asked again a few times.
      if (failing.has(id)) return Promise.reject({ statusCode: 503 });
      return id in readable
        ? Promise.resolve({ ...page([]), breadcrumbs: [{ id, name: readable[id], nodeType: 'app' }] })
        : Promise.reject({ statusCode: 404 });
    }
    return Promise.resolve(page(files[id] ?? []));
  });
}

function Menu({ query = '', sources, onPick = vi.fn() }: { query?: string; sources?: MentionSourcesOptions; onPick?: (pick: MentionPick) => void }) {
  return (
    <Theme>
      <MentionMenu
        query={query}
        onPick={onPick}
        onClearQuery={vi.fn()}
        maxHeight={400}
        listId="menu"
        onActiveChange={vi.fn()}
        footer={null}
        sources={sources}
      />
    </Theme>
  );
}

let n = 0;
/** Fresh ids per test: the place lookup asks once per node for the page's life. */
const ids = () => {
  n += 1;
  return { jira: `p-jira-${n}`, specs: `p-specs-${n}`, hidden: `p-hidden-${n}`, files: `p-files-${n}`, brief: `brief-${n}` };
};
const project = (id: ReturnType<typeof ids>, extra: MentionNode[] = []): MentionSourcesOptions => ({
  onlyUnder: [
    { id: id.jira, name: 'Team Jira', nodeType: 'app', connector: 'Jira' },
    { id: id.specs, name: 'Specs', nodeType: 'app', connector: 'KB' },
    ...extra,
  ],
  projectFiles: id.files,
});

beforeAll(() => {
  Element.prototype.scrollIntoView = vi.fn();
  Element.prototype.scrollTo = vi.fn() as unknown as typeof Element.prototype.scrollTo;
});

beforeEach(() => {
  window.localStorage.clear();
  useChatStore.setState({ collectionMetaCache: {}, collectionNamesCache: {} });
  api.listCollectionsForChat.mockResolvedValue({ knowledgeBases: [hubRoot('other-1', 'Other app'), hubRoot('other-2', 'Elsewhere')], nextCursor: null });
  api.searchNodes.mockResolvedValue(page([]));
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  useAuthStore.setState({ user: null });
});

describe('@ menu in a project chat', () => {
  it("lists only the project's sources and its files", async () => {
    const id = ids();
    hub({ readable: { [id.jira]: 'Team Jira', [id.specs]: 'Specs' }, files: { [id.files]: [record(id.brief, 'brief.pdf')] } });
    render(<Menu sources={project(id)} />);
    await screen.findByText('brief.pdf', undefined, WAIT);
    await screen.findByText('Team Jira', undefined, WAIT);
    // The roots were checked, and the project's own collection was listed.
    expect(api.getNodeChildren).toHaveBeenCalledWith('app', id.jira, expect.objectContaining({ include: 'breadcrumbs' }));
    expect(api.getNodeChildren).toHaveBeenCalledWith('app', id.files, expect.objectContaining({ onlyContainers: false }));
    expect(screen.getByText('Project files')).toBeTruthy();
    expect(optionNames()).toEqual(['Team Jira', 'Specs', 'brief.pdf']);
    expect(screen.queryByText('Browse all sources')).toBeNull();
    expect(api.listCollectionsForChat).not.toHaveBeenCalled();
  });

  it('leaves out a project source the user cannot open', async () => {
    const id = ids();
    hub({ readable: { [id.jira]: 'Team Jira', [id.specs]: 'Specs' } });
    render(<Menu sources={project(id, [{ id: id.hidden, name: 'Locked space', nodeType: 'recordGroup', connector: 'Confluence' }])} />);
    await screen.findByText('Specs', undefined, WAIT);
    await waitFor(
      () => expect(api.getNodeChildren).toHaveBeenCalledWith('recordGroup', id.hidden, expect.objectContaining({ include: 'breadcrumbs' })),
      WAIT,
    );
    await waitFor(() => expect(useChatStore.getState().collectionMetaCache[id.hidden]?.unavailable).toBe(true), WAIT);
    expect(optionNames()).toEqual(['Team Jira', 'Specs']);
    expect(screen.queryByText('Locked space')).toBeNull();
  });

  it("searches only under the project's sources", async () => {
    const id = ids();
    hub({ readable: { [id.jira]: 'Team Jira', [id.specs]: 'Specs' } });
    api.searchNodes.mockImplementation((params: SearchParams) =>
      Promise.resolve(
        page(params.parent?.id === id.files ? [record('hit-file', 'Roadmap notes')] : scopesOf(params).includes(id.jira) ? [record('hit-jira', 'Roadmap epic')] : [])
      )
    );
    render(<Menu query="roadmap" sources={project(id)} />);
    await screen.findByText('Roadmap epic', undefined, WAIT);
    await screen.findByText('Roadmap notes', undefined, WAIT);
    expect(searchCalls().length).toBeGreaterThan(0);
    expect(searchedScopes()).toEqual(new Set([id.jira, id.specs, id.files]));
    // The two apps in one request, the project's own files in another.
    expect(searchCalls().map((params) => (params.parent ? params.parent.id : [...(params.connectorIds ?? [])].sort().join(','))).sort()).toEqual(
      [[id.jira, id.specs].sort().join(','), id.files].sort()
    );
    expect(api.listCollectionsForChat).not.toHaveBeenCalled();
  });

  it('names a found project file\'s place "Project files", never the hidden collection\'s own name', async () => {
    const id = ids();
    hub({ readable: { [id.jira]: 'Team Jira', [id.specs]: 'Specs' } });
    const hidden = { id: id.files, name: 'project:6b2627c44759002f94a9440a', type: 'app' };
    api.searchNodes.mockImplementation((params: SearchParams) =>
      Promise.resolve(page(params.parent?.id === id.files ? [{ ...record('hit-file', 'quartz-brief-D'), parent: hidden }] : []))
    );
    render(<Menu query="quartz" sources={project(id)} />);
    await screen.findByText('quartz-brief-D', undefined, WAIT);
    const row = screen.getByRole('option', { name: /quartz-brief-D/ });
    expect(within(row).getByTestId('mention-description').textContent).toBe('Project files');
    expect(screen.queryByText(/project:/)).toBeNull();
  });

  it('picks a project file as a source', async () => {
    const id = ids();
    hub({ readable: { [id.jira]: 'Team Jira', [id.specs]: 'Specs' }, files: { [id.files]: [record(id.brief, 'brief.pdf')] } });
    const onPick = vi.fn();
    render(<Menu sources={project(id)} onPick={onPick} />);
    await screen.findByText('brief.pdf', undefined, WAIT);
    fireEvent.click(screen.getByRole('option', { name: /brief\.pdf/ }));
    expect(onPick).toHaveBeenCalledWith({ kind: 'source', node: expect.objectContaining({ id: id.brief, name: 'brief.pdf', nodeType: 'record' }) });
  });

  it('outside a project the menu is unchanged', async () => {
    render(<Menu />);
    await screen.findByText('Other app', undefined, WAIT);
    expect(api.listCollectionsForChat).toHaveBeenCalled();
    expect(screen.queryByText('Project files')).toBeNull();
    expect(screen.getByText('Browse all sources')).toBeTruthy();
  });

  describe('a project with many sources', () => {
    const many = (count: number, tag: string, nodeType = 'app'): MentionNode[] =>
      Array.from({ length: count }, (_, i) => ({ id: `${tag}-${n}-${i}`, name: `Source ${i + 1}`, nodeType, connector: 'KB' }));

    for (const count of [20, 25]) {
      it(`searches under every one of ${count} sources and the project files`, async () => {
        const id = ids();
        const roots = many(count, 'wide');
        hub({ readable: Object.fromEntries(roots.map((root) => [root.id, root.name])) });
        const last = roots[count - 1].id;
        api.searchNodes.mockImplementation((params: SearchParams) =>
          Promise.resolve(
            page(scopesOf(params).includes(last) ? [record(`deep-${n}`, 'Quarterly plan')] : params.parent?.id === id.files ? [record(`file-${n}`, 'Quarterly brief')] : [])
          )
        );
        render(<Menu query="quarterly" sources={{ onlyUnder: roots, projectFiles: id.files }} />);
        await screen.findByText('Quarterly plan', undefined, WAIT);
        await screen.findByText('Quarterly brief', undefined, WAIT);
        // Every source and the project's own collection were searched, and nothing outside them.
        await waitFor(() => expect(searchedScopes()).toEqual(new Set([...roots.map((root) => root.id), id.files])), WAIT);
        expect(api.listCollectionsForChat).not.toHaveBeenCalled();
      });
    }

    it('keeps a few searches in flight and cancels them when the query changes', async () => {
      const id = ids();
      // Record groups take a request each: 19 of them and the files are as many as one query searches that way.
      const roots = many(SCOPED_SEARCH_MAX_SINGLE - 1, 'busy', 'recordGroup');
      hub({ readable: Object.fromEntries(roots.map((root) => [root.id, root.name])) });
      let active = 0;
      let peak = 0;
      type Call = { q: string; parent: string; signal: AbortSignal; settled: boolean; answer: () => void };
      const calls: Call[] = [];
      api.searchNodes.mockImplementation(
        ({ q, parent, signal }: { q: string; parent: { id: string }; signal: AbortSignal }) =>
          new Promise((resolve, reject) => {
            active += 1;
            peak = Math.max(peak, active);
            const call: Call = {
              q,
              parent: parent.id,
              signal,
              settled: false,
              answer: () => {
                if (call.settled) return;
                call.settled = true;
                active -= 1;
                resolve(page([]));
              },
            };
            signal.addEventListener('abort', () => {
              if (call.settled) return;
              call.settled = true;
              active -= 1;
              reject(Object.assign(new Error('canceled'), { name: 'CanceledError' }));
            });
            calls.push(call);
          })
      );
      const sources = { onlyUnder: roots, projectFiles: id.files };
      const { rerender } = render(<Menu query="quarterly" sources={sources} />);
      // Every root is placed first, so the search below runs over all of them and the files.
      await waitFor(() => expect(roots.every((root) => useChatStore.getState().collectionMetaCache[root.id]?.ancestorIds)).toBe(true), WAIT);
      const open = (q: string) => calls.filter((call) => call.q === q && !call.settled);
      const asked = (q: string) => new Set(calls.filter((call) => call.q === q && !call.signal.aborted).map((call) => call.parent));
      await waitFor(() => expect(open('quarterly').length).toBe(SCOPED_SEARCH_CONCURRENCY), WAIT);
      await new Promise((resolve) => setTimeout(resolve, 300));
      // The rest wait for a free slot (six at most, the gate's number); the project's files are among the first asked.
      expect(open('quarterly').length).toBe(6);
      expect(open('quarterly').map((call) => call.parent)).toContain(id.files);
      // Answering frees the slots until every scope was asked.
      while (asked('quarterly').size < SCOPED_SEARCH_MAX_SINGLE) {
        const batch = open('quarterly');
        expect(batch.length).toBeGreaterThan(0);
        batch.forEach((call) => call.answer());
        await waitFor(() => expect(open('quarterly').length > 0 || asked('quarterly').size === SCOPED_SEARCH_MAX_SINGLE).toBe(true), WAIT);
      }
      open('quarterly').forEach((call) => call.answer());
      expect(asked('quarterly')).toEqual(new Set([...roots.map((root) => root.id), id.files]));
      expect(peak).toBeLessThanOrEqual(SCOPED_SEARCH_CONCURRENCY);
      // Nothing was left out, so nothing says so.
      expect(screen.queryByText(NOT_SEARCHED)).toBeNull();

      // A new query cancels what the last one still had running, and starts no more of it.
      rerender(<Menu query="roadmap" sources={sources} />);
      await waitFor(() => expect(open('roadmap').length).toBe(SCOPED_SEARCH_CONCURRENCY), WAIT);
      rerender(<Menu query="roadmaps" sources={sources} />);
      await waitFor(() => expect(open('roadmaps').length).toBe(SCOPED_SEARCH_CONCURRENCY), WAIT);
      const stale = calls.filter((call) => call.q === 'roadmap');
      expect(stale.length).toBe(SCOPED_SEARCH_CONCURRENCY);
      expect(stale.every((call) => call.signal.aborted)).toBe(true);
      await new Promise((resolve) => setTimeout(resolve, 300));
      expect(calls.filter((call) => call.q === 'roadmap').length).toBe(SCOPED_SEARCH_CONCURRENCY);
      expect(peak).toBeLessThanOrEqual(SCOPED_SEARCH_CONCURRENCY);
    });
  });

  describe('a project source that cannot be loaded', () => {
    afterEach(() => vi.useRealTimers());
    // The place lookup asks three times, 3 s and 6 s apart, before it gives up.
    const giveUp = async () => {
      for (const ms of [3000, 6000, 1000]) await vi.advanceTimersByTimeAsync(ms);
    };

    it('stops loading, says so with a Retry, and lists the source once it loads', async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      const id = ids();
      const failing = new Set([id.specs]);
      hub({ readable: { [id.jira]: 'Team Jira', [id.specs]: 'Specs' }, failing });
      render(<Menu sources={project(id)} />);
      await screen.findByText('Team Jira', undefined, WAIT);
      await giveUp();
      const notice = await screen.findByText("Some project sources couldn't be loaded.", undefined, WAIT);
      expect(api.getNodeChildren.mock.calls.filter(([, nodeId, params]) => nodeId === id.specs && params?.include === 'breadcrumbs').length).toBe(3);
      expect(optionNames()).toEqual(['Team Jira']);
      expect(screen.queryByText('Other app')).toBeNull();

      failing.clear();
      fireEvent.click(within(notice.closest('[role="alert"]') as HTMLElement).getByRole('button', { name: 'Try again' }));
      await screen.findByText('Specs', undefined, WAIT);
      expect(optionNames()).toEqual(['Team Jira', 'Specs']);
      expect(screen.queryByText("Some project sources couldn't be loaded.")).toBeNull();
      expect(api.listCollectionsForChat).not.toHaveBeenCalled();
    });

    it('with every source failing, ends the loading state and never falls back to other sources', async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      const id = ids();
      hub({ readable: {}, failing: new Set([id.jira, id.specs]) });
      render(<Menu sources={{ ...project(id), projectFiles: null }} />);
      await screen.findByTestId('mention-group-loading-sources', undefined, WAIT);
      await giveUp();
      await screen.findByText("Some project sources couldn't be loaded.", undefined, WAIT);
      expect(screen.queryByTestId('mention-group-loading-sources')).toBeNull();
      expect(screen.getByRole('button', { name: 'Try again' })).toBeTruthy();
      expect(screen.queryAllByRole('option')).toEqual([]);
      expect(screen.queryByText('Other app')).toBeNull();
      expect(screen.queryByText('Browse all sources')).toBeNull();
      expect(api.listCollectionsForChat).not.toHaveBeenCalled();
    });

    it('searches a source still failing its lookup, shows nothing extra for its refusal, and says so while searching', async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      const id = ids();
      // Two sources whose place lookup keeps failing: an app (searched with the other apps) and a record group (searched
      // on its own, and refused by the server as a node the user cannot open).
      hub({ readable: { [id.jira]: 'Team Jira' }, failing: new Set([id.specs, id.hidden]) });
      api.searchNodes.mockImplementation((params: SearchParams) =>
        params.parent?.id === id.hidden
          ? Promise.reject({ statusCode: 404 })
          : Promise.resolve(page(scopesOf(params).includes(id.jira) ? [record(`team-${n}`, 'Team roadmap')] : []))
      );
      const sources = project(id, [{ id: id.hidden, name: 'Locked space', nodeType: 'recordGroup', connector: 'Confluence' }]);
      render(<Menu query="team" sources={sources} />);
      await screen.findByText('Team roadmap', undefined, WAIT);
      // Searched before their lookups gave up: the server decides what the user may see under them.
      expect(searchedScopes()).toEqual(new Set([id.jira, id.specs, id.hidden, id.files]));
      await giveUp();
      await screen.findByText("Some project sources couldn't be loaded.", undefined, WAIT);
      expect(screen.getByRole('button', { name: 'Try again' })).toBeTruthy();
      // The refusal under the record group is no error, no row and no restart: one request per scope, none cancelled.
      expect(optionNames()).toEqual(['Team Jira', 'Team roadmap']);
      expect(screen.queryByText("Couldn't search. Try again.")).toBeNull();
      expect(searchCalls().length).toBe(3);
      expect(searchCalls().every((params) => !params.signal?.aborted)).toBe(true);
    });

    it('leaves out of a new search a source known to be refused, and one whose lookup gave up', async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      const id = ids();
      const locked = { id: id.hidden, name: 'Locked space', nodeType: 'recordGroup', connector: 'Confluence' };
      hub({ readable: { [id.jira]: 'Team Jira' }, failing: new Set([id.specs]) });
      const sources = project(id, [locked]);
      const { rerender } = render(<Menu sources={sources} />);
      await giveUp();
      await screen.findByText("Some project sources couldn't be loaded.", undefined, WAIT);
      expect(useChatStore.getState().collectionMetaCache[id.hidden]?.unavailable).toBe(true);
      rerender(<Menu query="team" sources={sources} />);
      await waitFor(() => expect(searchCalls().length).toBe(2), WAIT);
      expect(searchedScopes()).toEqual(new Set([id.jira, id.files]));
    });

    it('reads a refused search under a source as nothing found, not as a failed search', async () => {
      const id = ids();
      // Its place lookup is still being asked again when the search starts.
      hub({ readable: {}, failing: new Set([id.hidden]) });
      api.searchNodes.mockImplementation((params: SearchParams) => (params.parent?.id === id.hidden ? Promise.reject({ statusCode: 403 }) : Promise.resolve(page([]))));
      render(<Menu query="team" sources={{ onlyUnder: [{ id: id.hidden, name: 'Locked space', nodeType: 'recordGroup', connector: 'Confluence' }], projectFiles: null }} />);
      await screen.findByText('No matches', undefined, WAIT);
      expect(searchedScopes()).toEqual(new Set([id.hidden]));
      expect(screen.queryByText("Couldn't search. Try again.")).toBeNull();
      expect(screen.queryAllByRole('option')).toEqual([]);
    });
  });
});

describe('@ menu in a project with many sources', () => {
  const sourcesOf = (count: number, tag: string, nodeType = 'app'): MentionNode[] =>
    Array.from({ length: count }, (_, i) => ({ id: `${tag}-${n}-${i}`, name: `Source ${i + 1}`, nodeType, connector: 'KB' }));
  /** Marks the sources placed, as after an earlier visit, so a search runs over every one at once. */
  const placed = (roots: MentionNode[]) =>
    useChatStore.setState({
      collectionMetaCache: Object.fromEntries(roots.map((root) => [root.id, { name: root.name, nodeType: root.nodeType, connector: 'KB', ancestorIds: [] }])),
    });

  for (const count of [41, 100, 200]) {
    it(`lists and searches every one of ${count} sources of a fresh menu, and nothing else`, async () => {
      n += 1;
      const roots = sourcesOf(count, 'fresh');
      const files = `fresh-files-${n}`;
      const names = Object.fromEntries(roots.map((root) => [root.id, root.name]));
      // Each place lookup takes a while, so they come back in batches.
      api.getNodeChildren.mockImplementation((_type: string, nodeId: string, params: { include?: string }) =>
        params?.include === 'breadcrumbs'
          ? new Promise((resolve, reject) =>
              setTimeout(() => (nodeId in names ? resolve({ ...page([]), breadcrumbs: [{ id: nodeId, name: names[nodeId], nodeType: 'app' }] }) : reject({ statusCode: 404 })), 30)
            )
          : Promise.resolve(page([]))
      );
      const last = roots[count - 1].id;
      api.searchNodes.mockImplementation((params: SearchParams) =>
        Promise.resolve(page(scopesOf(params).includes(last) ? [record(`last-${n}`, 'Quarterly plan')] : []))
      );
      const sources = { onlyUnder: roots, projectFiles: files };
      const { rerender } = render(<Menu sources={sources} />);
      // All but the first rows sit behind "N more": every source was placed and listed.
      await screen.findByText(`${count - 6} more`, undefined, { timeout: 15_000 });
      expect(roots.every((root) => useChatStore.getState().collectionMetaCache[root.id]?.ancestorIds)).toBe(true);
      rerender(<Menu query="quarterly" sources={sources} />);
      await screen.findByText('Quarterly plan', undefined, WAIT);
      await waitFor(() => expect(searchedScopes()).toEqual(new Set([...roots.map((root) => root.id), files])), WAIT);
      expect(api.listCollectionsForChat).not.toHaveBeenCalled();
    });
  }

  it(`searches the apps in one request per ${SCOPED_SEARCH_APPS_PER_REQUEST}, and the project files on their own`, async () => {
    const id = ids();
    const roots = sourcesOf(200, 'apps');
    placed(roots);
    render(<Menu query="quarterly" sources={{ onlyUnder: roots, projectFiles: id.files }} />);
    await waitFor(() => expect(searchCalls().length).toBe(3), WAIT);
    await new Promise((resolve) => setTimeout(resolve, SCOPED_SEARCH_DEBOUNCE_MS));
    const calls = searchCalls();
    expect(calls.length).toBe(3);
    // The first request is the project's files; the apps follow in project order, a hundred at a time.
    expect(calls[0].parent).toEqual({ id: id.files, nodeType: 'app' });
    expect(calls.slice(1).map((params) => params.parent)).toEqual([undefined, undefined]);
    expect(calls.slice(1).map((params) => params.connectorIds)).toEqual([roots.slice(0, 100).map((root) => root.id), roots.slice(100).map((root) => root.id)]);
    expect(screen.queryByText(NOT_SEARCHED)).toBeNull();
  });

  it(`searches at most ${SCOPED_SEARCH_MAX_SINGLE} sources one by one, says the rest weren't searched, and lists nothing from elsewhere`, async () => {
    const id = ids();
    const groups = sourcesOf(30, 'groups', 'recordGroup');
    const apps = sourcesOf(3, 'few');
    const roots = [...apps, ...groups];
    placed(roots);
    const inside = new Set([...roots.map((root) => root.id), id.files]);
    // A server that also answers with something from outside the project: it is listed only if it was asked for.
    api.searchNodes.mockImplementation((params: SearchParams) =>
      Promise.resolve(page(params.parent?.id === groups[0].id ? [record(`g0-${n}`, 'Quarterly notes')] : []))
    );
    render(<Menu query="quarterly" sources={{ onlyUnder: roots, projectFiles: id.files }} />);
    await screen.findByText('Quarterly notes', undefined, WAIT);
    await screen.findByText(NOT_SEARCHED, undefined, WAIT);
    await new Promise((resolve) => setTimeout(resolve, SCOPED_SEARCH_DEBOUNCE_MS));
    const calls = searchCalls();
    // One request for the 3 apps, the files and the first 19 record groups.
    expect(calls.filter((params) => params.parent).map((params) => params.parent?.id)).toEqual([id.files, ...groups.slice(0, SCOPED_SEARCH_MAX_SINGLE - 1).map((g) => g.id)]);
    expect(calls.filter((params) => !params.parent).map((params) => params.connectorIds)).toEqual([apps.map((app) => app.id)]);
    expect([...searchedScopes()].every((scope) => inside.has(scope))).toBe(true);
    expect(api.listCollectionsForChat).not.toHaveBeenCalled();
  });

  it('says what was not searched also when nothing matched', async () => {
    const id = ids();
    const groups = sourcesOf(25, 'none', 'recordGroup');
    placed(groups);
    render(<Menu query="zzz" sources={{ onlyUnder: groups, projectFiles: id.files }} />);
    await screen.findByText(NOT_SEARCHED, undefined, WAIT);
    await screen.findByText('No matches', undefined, WAIT);
    expect(screen.queryAllByRole('option')).toEqual([]);
  });

  describe('while typing', () => {
    afterEach(() => vi.useRealTimers());

    it(`waits ${SCOPED_SEARCH_DEBOUNCE_MS} ms after the last key before it searches`, async () => {
      vi.useFakeTimers();
      const id = ids();
      const roots = sourcesOf(3, 'typing');
      placed(roots);
      const sources = { onlyUnder: roots, projectFiles: id.files };
      const { rerender } = render(<Menu query="qu" sources={sources} />);
      await act(() => vi.advanceTimersByTimeAsync(SCOPED_SEARCH_DEBOUNCE_MS - 10));
      expect(api.searchNodes).not.toHaveBeenCalled();
      rerender(<Menu query="qua" sources={sources} />);
      await act(() => vi.advanceTimersByTimeAsync(SCOPED_SEARCH_DEBOUNCE_MS - 10));
      expect(api.searchNodes).not.toHaveBeenCalled();
      await act(() => vi.advanceTimersByTimeAsync(20));
      expect(searchCalls().map((params) => params.q)).toEqual(['qua', 'qua']);
    });

    // One typed word, a key every 200 ms, a server that takes 250 ms to answer.
    for (const [label, apps, groups] of [
      ['200 apps', 200, 0],
      ['200 record groups', 0, 200],
      ['300 sources of both kinds', 150, 150],
    ] as const) {
      it(`keeps one typed word within its request budget: ${label}`, async () => {
        vi.useFakeTimers();
        const id = ids();
        const roots = [...sourcesOf(apps, 'budget-app'), ...sourcesOf(groups, 'budget-rg', 'recordGroup')];
        placed(roots);
        const inside = new Set([...roots.map((root) => root.id), id.files]);
        let active = 0;
        let peak = 0;
        api.searchNodes.mockImplementation(
          (params: SearchParams) =>
            new Promise((resolve, reject) => {
              active += 1;
              peak = Math.max(peak, active);
              const timer = setTimeout(() => {
                active -= 1;
                resolve(page([]));
              }, 250);
              params.signal?.addEventListener('abort', () => {
                clearTimeout(timer);
                active -= 1;
                reject(Object.assign(new Error('canceled'), { name: 'CanceledError' }));
              });
            })
        );
        const sources = { onlyUnder: roots, projectFiles: id.files };
        const { rerender } = render(<Menu sources={sources} />);
        for (let i = 1; i <= 'quarterly'.length; i += 1) {
          await act(() => vi.advanceTimersByTimeAsync(200));
          rerender(<Menu query={'quarterly'.slice(0, i)} sources={sources} />);
        }
        await act(() => vi.advanceTimersByTimeAsync(10_000));
        const calls = searchCalls();
        const perQuery = new Map<string, number>();
        for (const params of calls) perQuery.set(params.q, (perQuery.get(params.q) ?? 0) + 1);
        expect(perQuery.get('quarterly')).toBeGreaterThan(0);
        expect(calls.length).toBeLessThanOrEqual(60);
        expect(Math.max(...perQuery.values())).toBeLessThanOrEqual(25);
        expect(peak).toBeLessThanOrEqual(6);
        expect([...searchedScopes()].every((scope) => inside.has(scope))).toBe(true);
      });
    }
  });
});

describe('@ menu search results in a project', () => {
  it('lists a source found by name once, even when a search also returns it, and keeps the order whoever answers first', async () => {
    const run = async (delays: { apps: number; files: number }) => {
      cleanup();
      useChatStore.setState({ collectionMetaCache: {}, collectionNamesCache: {} });
      const id = ids();
      const roots: MentionNode[] = [
        { id: id.jira, name: 'Team Jira', nodeType: 'app', connector: 'Jira' },
        { id: id.specs, name: 'Plan space', nodeType: 'app', connector: 'KB' },
      ];
      hub({ readable: { [id.jira]: 'Team Jira', [id.specs]: 'Plan space' } });
      api.searchNodes.mockImplementation((params: SearchParams) => {
        const items = params.parent
          ? [record('f1', 'plan file'), record('shared', 'plan shared')]
          : [record('a1', 'plan alpha'), record('shared', 'plan shared'), { id: id.specs, name: 'Plan space', nodeType: 'app', hasChildren: true }];
        return new Promise((resolve) => setTimeout(() => resolve(page(items)), params.parent ? delays.files : delays.apps));
      });
      render(<Menu query="plan" sources={{ onlyUnder: roots, projectFiles: id.files }} />);
      await waitFor(() => expect(optionNames()).toContain('plan alpha'), WAIT);
      await waitFor(() => expect(optionNames()).toContain('plan file'), WAIT);
      await new Promise((resolve) => setTimeout(resolve, 400));
      return optionNames();
    };
    const appsFirst = await run({ apps: 0, files: 300 });
    const filesFirst = await run({ apps: 300, files: 0 });
    expect(appsFirst.filter((name) => name === 'Plan space')).toEqual(['Plan space']);
    expect(appsFirst.filter((name) => name === 'plan shared')).toEqual(['plan shared']);
    expect(filesFirst).toEqual(appsFirst);
  });
});

describe('@ menu Retry for a project source that still fails', () => {
  afterEach(() => vi.useRealTimers());

  it('asks it three times again, 3 s and 6 s apart, before the line comes back', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const id = ids();
    hub({ readable: { [id.jira]: 'Team Jira', [id.specs]: 'Specs' }, failing: new Set([id.specs]) });
    const lookups = (nodeId: string) => api.getNodeChildren.mock.calls.filter(([, asked, params]) => asked === nodeId && params?.include === 'breadcrumbs').length;
    const giveUp = async () => {
      for (const ms of [3000, 6000, 1000]) await vi.advanceTimersByTimeAsync(ms);
    };
    render(<Menu sources={{ ...project(id), projectFiles: null }} />);
    await screen.findByText('Team Jira', undefined, WAIT);
    await giveUp();
    await screen.findByText("Some project sources couldn't be loaded.", undefined, WAIT);
    expect(lookups(id.specs)).toBe(3);
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    // A fresh start: the line goes while it asks again.
    await waitFor(() => expect(screen.queryByText("Some project sources couldn't be loaded.")).toBeNull(), WAIT);
    await giveUp();
    await screen.findByText("Some project sources couldn't be loaded.", undefined, WAIT);
    expect(lookups(id.specs)).toBe(6);
    expect(lookups(id.jira)).toBe(1);
  });
});

describe('@ menu in a project whose sources are still being placed', () => {
  afterEach(() => vi.useRealTimers());

  /** A seeded mix of 200 apps, record groups and folders, in a seeded order, as a project lists them. */
  function seeded(seed: number, count = 200) {
    let state = seed >>> 0;
    const next = () => {
      state = (state + 0x6d2b79f5) >>> 0;
      let t = state;
      t = Math.imul(t ^ (t >>> 15), t | 1);
      t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
      return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    };
    n += 1;
    const roots: MentionNode[] = Array.from({ length: count }, (_, i) => {
      const x = next();
      return { id: `slow-${n}-${i}`, name: `Source ${i + 1}`, nodeType: x < 0.45 ? 'app' : x < 0.85 ? 'recordGroup' : 'folder', connector: 'KB' };
    });
    for (let i = roots.length - 1; i > 0; i -= 1) {
      const j = Math.floor(next() * (i + 1));
      [roots[i], roots[j]] = [roots[j], roots[i]];
    }
    return { roots, next, files: `slow-files-${n}` };
  }

  /** Place lookups that take `band` ms each (3 of them refused), and a search server that answers in 250 ms. */
  function slowHub(roots: MentionNode[], next: () => number, band: [number, number]) {
    const refused = new Set(roots.slice(0, 3).map((root) => root.id));
    api.getNodeChildren.mockImplementation((_type: string, nodeId: string, params: { include?: string }) => {
      if (params?.include !== 'breadcrumbs') return Promise.resolve(page([]));
      const wait = band[0] + Math.floor(next() * (band[1] - band[0] + 1));
      return new Promise((resolve, reject) =>
        setTimeout(() => (refused.has(nodeId) ? reject({ statusCode: 403 }) : resolve({ ...page([]), breadcrumbs: [{ id: nodeId, name: nodeId, nodeType: 'app' }] })), wait)
      );
    });
    let active = 0;
    let peak = 0;
    const aborted: SearchParams[] = [];
    api.searchNodes.mockImplementation(
      (params: SearchParams) =>
        new Promise((resolve, reject) => {
          active += 1;
          peak = Math.max(peak, active);
          const timer = setTimeout(() => {
            active -= 1;
            resolve(page([]));
          }, 250);
          params.signal?.addEventListener('abort', () => {
            clearTimeout(timer);
            active -= 1;
            aborted.push(params);
            reject(Object.assign(new Error('canceled'), { name: 'CanceledError' }));
          });
        })
    );
    return { peak: () => peak, aborted, refused };
  }

  const placedAll = (roots: MentionNode[], refused: Set<string>) => {
    const cache = useChatStore.getState().collectionMetaCache;
    return roots.every((root) => (refused.has(root.id) ? cache[root.id]?.unavailable : cache[root.id]?.ancestorIds));
  };

  /** Steps the fake clock in small steps, so React renders and runs effects between timers as it would in a browser. */
  async function runFor(ms: number, step = 50) {
    for (let spent = 0; spent < ms; spent += step) await act(() => vi.advanceTimersByTimeAsync(step));
  }

  for (const band of [
    [2000, 6000],
    [4000, 10000],
  ] as Array<[number, number]>) {
    it(`sends one search for a query typed before 200 sources are placed, with lookups of ${band[0] / 1000}-${band[1] / 1000} s`, async () => {
      vi.useFakeTimers();
      const { roots, next, files } = seeded(5303 + band[0]);
      const server = slowHub(roots, next, band);
      const inside = new Set([...roots.map((root) => root.id), files]);
      render(<Menu query="quarterly" sources={{ onlyUnder: roots, projectFiles: files }} />);
      // Placing 200 sources, 20 lookups at a time, takes about a minute at these latencies.
      await runFor(5_000);
      expect(placedAll(roots, server.refused)).toBe(false);
      for (let waited = 0; waited < 240_000 && !placedAll(roots, server.refused); waited += 5_000) await runFor(5_000);
      expect(placedAll(roots, server.refused)).toBe(true);
      await runFor(2_000);
      const calls = searchCalls();
      // One settled query: its requests were made once and none was cancelled by a lookup that settled.
      expect(calls.length).toBeGreaterThan(0);
      expect(calls.length).toBeLessThanOrEqual(25);
      expect(server.aborted).toEqual([]);
      expect(server.peak()).toBeLessThanOrEqual(6);
      expect([...searchedScopes()].every((scope) => inside.has(scope))).toBe(true);
    });

    it(`keeps one word typed while 200 sources are placed within its budget, with lookups of ${band[0] / 1000}-${band[1] / 1000} s`, async () => {
      vi.useFakeTimers();
      const { roots, next, files } = seeded(7907 + band[0]);
      const server = slowHub(roots, next, band);
      const inside = new Set([...roots.map((root) => root.id), files]);
      const sources = { onlyUnder: roots, projectFiles: files };
      const { rerender } = render(<Menu sources={sources} />);
      for (let i = 1; i <= 'quarterly'.length; i += 1) {
        await runFor(200);
        rerender(<Menu query={'quarterly'.slice(0, i)} sources={sources} />);
      }
      for (let waited = 0; waited < 240_000 && !placedAll(roots, server.refused); waited += 5_000) await runFor(5_000);
      expect(placedAll(roots, server.refused)).toBe(true);
      await runFor(2_000);
      const calls = searchCalls();
      const perQuery = new Map<string, number>();
      for (const params of calls) perQuery.set(params.q, (perQuery.get(params.q) ?? 0) + 1);
      expect(perQuery.get('quarterly')).toBeGreaterThan(0);
      expect(calls.length).toBeLessThanOrEqual(60);
      expect(Math.max(...perQuery.values())).toBeLessThanOrEqual(25);
      // Only a new query cancels a search; a lookup that settles never does.
      expect(server.aborted.every((params) => params.q !== 'quarterly')).toBe(true);
      expect(server.peak()).toBeLessThanOrEqual(6);
      expect([...searchedScopes()].every((scope) => inside.has(scope))).toBe(true);
    });
  }
});

describe('@ menu: which sources a project search covers one by one', () => {
  const placed = (roots: MentionNode[]) =>
    useChatStore.setState({
      collectionMetaCache: Object.fromEntries(roots.map((root) => [root.id, { name: root.name, nodeType: root.nodeType, connector: 'KB', ancestorIds: [] }])),
    });
  const groupsOf = (count: number, tag: string): MentionNode[] =>
    Array.from({ length: count }, (_, i) => ({ id: `${tag}-${n}-${i}`, name: `Group ${i + 1}`, nodeType: 'recordGroup', connector: 'KB' }));

  // The note's boundaries: Project files take one of the 20 requests.
  for (const [groups, withFiles, noted] of [
    [19, true, false],
    [20, true, true],
    [21, true, true],
    [20, false, false],
    [21, false, true],
  ] as Array<[number, boolean, boolean]>) {
    it(`${groups} record groups ${withFiles ? 'and' : 'without'} Project files: ${noted ? 'says' : 'does not say'} some weren't searched`, async () => {
      n += 1;
      const roots = groupsOf(groups, 'edge');
      const files = withFiles ? `edge-files-${n}` : null;
      placed(roots);
      render(<Menu query="zzqx" sources={{ onlyUnder: roots, projectFiles: files }} />);
      await screen.findByText('No matches', undefined, WAIT);
      const parents = searchCalls().map((params) => params.parent?.id);
      expect(parents.length).toBe(Math.min(SCOPED_SEARCH_MAX_SINGLE, groups + (withFiles ? 1 : 0)));
      if (files) expect(parents[0]).toBe(files);
      expect(screen.queryByText(NOT_SEARCHED) !== null).toBe(noted);
    });
  }

  it('spends the 20 requests on Project files, then record groups, then folders, then other kinds, then records, each in project order', async () => {
    n += 1;
    const kinds = ['record', 'folder', 'recordGroup'];
    // Interleaved as a project may list them: record, folder, record group, … eight of each, and two apps.
    const singles: MentionNode[] = Array.from({ length: 24 }, (_, i) => ({ id: `mix-${n}-${i}`, name: `Mixed ${i + 1}`, nodeType: kinds[i % 3], connector: 'KB' }));
    const apps: MentionNode[] = [
      { id: `mix-app-${n}-0`, name: 'App 1', nodeType: 'app', connector: 'KB' },
      { id: `mix-app-${n}-1`, name: 'App 2', nodeType: 'app', connector: 'KB' },
    ];
    // A collection that is not the project's own files, listed after every record: it still goes before them.
    const other: MentionNode = { id: `mix-kb-${n}`, name: 'Other collection', nodeType: 'kb', connector: 'KB' };
    const roots = [singles[0], apps[0], ...singles.slice(1, 12), apps[1], ...singles.slice(12), other];
    const files = `mix-files-${n}`;
    placed(roots);
    render(<Menu query="zzqx" sources={{ onlyUnder: roots, projectFiles: files }} />);
    await screen.findByText('No matches', undefined, WAIT);
    await screen.findByText(NOT_SEARCHED, undefined, WAIT);
    const ofKind = (kind: string) => singles.filter((node) => node.nodeType === kind).map((node) => node.id);
    const parents = searchCalls().flatMap((params) => (params.parent ? [params.parent.id] : []));
    expect(parents).toEqual([files, ...ofKind('recordGroup'), ...ofKind('folder'), other.id, ...ofKind('record').slice(0, 2)]);
    expect(searchCalls().filter((params) => !params.parent).map((params) => params.connectorIds)).toEqual([apps.map((app) => app.id)]);
  });
});

describe('@ menu: an error under a project source is not "nothing found"', () => {
  const ERR = "Couldn't search. Try again.";
  /** Two record groups and Project files (each searched on its own, as a parent), or two apps (searched together). */
  const sourcesOf = (nodeType: 'recordGroup' | 'app') => {
    n += 1;
    const roots: MentionNode[] = [
      { id: `err-${n}-1`, name: 'First source', nodeType, connector: 'KB' },
      { id: `err-${n}-2`, name: 'Second source', nodeType, connector: 'KB' },
    ];
    hub({ readable: Object.fromEntries(roots.map((root) => [root.id, root.name])) });
    return { roots, sources: { onlyUnder: roots, projectFiles: nodeType === 'app' ? null : `err-files-${n}` } };
  };

  // Only a refusal (403/404) under a parent means the member may not open it. Anything else is an outage, and an outage
  // is not an absence.
  for (const [label, error] of [
    ['503', { statusCode: 503 }],
    ['500', { statusCode: 500 }],
    ['a network failure', new Error('Network Error')],
    ['401', { statusCode: 401 }],
    ['400', { statusCode: 400 }],
    ['429', { statusCode: 429 }],
  ] as Array<[string, unknown]>) {
    it(`a search answered with ${label} under every source says it couldn't search`, async () => {
      const { sources } = sourcesOf('recordGroup');
      api.searchNodes.mockImplementation(() => Promise.reject(error));
      render(<Menu query="plan" sources={sources} />);
      await screen.findByText(ERR, undefined, WAIT);
      expect(screen.queryByText('No matches')).toBeNull();
      expect(searchCalls().every((params) => params.parent)).toBe(true);
    });
  }

  for (const status of [403, 404]) {
    it(`a search refused with ${status} under every source reads as "No matches"`, async () => {
      const { sources } = sourcesOf('recordGroup');
      api.searchNodes.mockImplementation(() => Promise.reject({ statusCode: status }));
      render(<Menu query="plan" sources={sources} />);
      await screen.findByText('No matches', undefined, WAIT);
      expect(screen.queryByText(ERR)).toBeNull();
    });
  }

  it('the apps search answering 404 is a failed search: it names no parent, so it is no refusal', async () => {
    const { roots, sources } = sourcesOf('app');
    api.searchNodes.mockImplementation(() => Promise.reject({ statusCode: 404 }));
    render(<Menu query="plan" sources={sources} />);
    await screen.findByText(ERR, undefined, WAIT);
    expect(screen.queryByText('No matches')).toBeNull();
    expect(searchCalls().map((params) => [params.parent, params.connectorIds])).toEqual([[undefined, roots.map((root) => root.id)]]);
  });

  it('every request refused with 403, the apps search too, reads as "No matches": nothing is shown, as when nothing is readable', async () => {
    n += 1;
    const roots: MentionNode[] = [
      { id: `deny-${n}-app`, name: 'Team Jira', nodeType: 'app', connector: 'Jira' },
      { id: `deny-${n}-group`, name: 'Plan space', nodeType: 'recordGroup', connector: 'Confluence' },
    ];
    hub({ readable: Object.fromEntries(roots.map((root) => [root.id, root.name])) });
    api.searchNodes.mockImplementation(() => Promise.reject({ statusCode: 403 }));
    render(<Menu query="zzqx" sources={{ onlyUnder: roots, projectFiles: `deny-files-${n}` }} />);
    await screen.findByText('No matches', undefined, WAIT);
    expect(screen.queryByText(ERR)).toBeNull();
    expect(screen.queryAllByRole('option')).toEqual([]);
    // The apps request, the group and Project files were all asked, and all refused.
    expect(searchCalls().length).toBe(3);
    expect(searchCalls().filter((params) => !params.parent).map((params) => params.connectorIds)).toEqual([[roots[0].id]]);
  });

  it('one source answering 503 among good answers: the other rows show, and no error', async () => {
    const { roots, sources } = sourcesOf('recordGroup');
    api.searchNodes.mockImplementation((params: SearchParams) =>
      params.parent?.id === roots[0].id ? Promise.reject({ statusCode: 503 }) : Promise.resolve(page([record(`row-${params.parent?.id}`, 'Plan row')]))
    );
    render(<Menu query="plan" sources={sources} />);
    await waitFor(() => expect(screen.getAllByText('Plan row')).toHaveLength(2), WAIT);
    expect(screen.queryByText(ERR)).toBeNull();
  });
});

describe('@ menu in a project: a fresh menu with refused sources and renders React throws away', () => {
  /** A seeded generator (mulberry32), so each run lists the same project. */
  const rng = (seed: number) => {
    let state = seed >>> 0;
    return () => {
      state = (state + 0x6d2b79f5) >>> 0;
      let t = state;
      t = Math.imul(t ^ (t >>> 15), t | 1);
      t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
      return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    };
  };
  /** A state update that ends where it started, every 40 ms: React renders and discards the render. */
  function FlickeringMenu({ query = '', sources }: { query?: string; sources: MentionSourcesOptions }) {
    const [, setFlag] = React.useState(0);
    React.useEffect(() => {
      const timer = setInterval(() => {
        setFlag(1);
        setFlag(0);
      }, 40);
      return () => clearInterval(timer);
    }, []);
    return <Menu query={query} sources={sources} />;
  }

  for (const [count, seed] of [
    [41, 5303],
    [100, 7411],
    [200, 8123],
  ] as Array<[number, number]>) {
    it(`places ${count} mixed sources once each and searches the readable ones by kind, 3 refused left out`, async () => {
      n += 1;
      const random = rng(seed);
      const roots: MentionNode[] = Array.from({ length: count }, (_, i) => {
        const x = random();
        return { id: `fl-${n}-${i}`, name: `Source ${i + 1}`, nodeType: x < 0.45 ? 'app' : x < 0.85 ? 'recordGroup' : 'folder', connector: 'KB' };
      });
      // The project lists them in no particular order.
      for (let i = roots.length - 1; i > 0; i -= 1) {
        const j = Math.floor(random() * (i + 1));
        [roots[i], roots[j]] = [roots[j], roots[i]];
      }
      const refused = new Set<string>();
      while (refused.size < 3) refused.add(roots[Math.floor(random() * roots.length)].id);
      const files = `fl-files-${n}`;
      const names = Object.fromEntries(roots.map((root) => [root.id, root.name]));
      const lookups = new Map<string, number>();
      let open = 0;
      let peak = 0;
      api.getNodeChildren.mockImplementation((_type: string, nodeId: string, params: { include?: string }) => {
        if (params?.include !== 'breadcrumbs') return Promise.resolve(page([]));
        lookups.set(nodeId, (lookups.get(nodeId) ?? 0) + 1);
        open += 1;
        peak = Math.max(peak, open);
        const wait = 5 + Math.floor(random() * 146);
        return new Promise((resolve, reject) =>
          setTimeout(() => {
            open -= 1;
            if (refused.has(nodeId)) reject({ statusCode: 403 });
            else if (nodeId in names) resolve({ ...page([]), breadcrumbs: [{ id: nodeId, name: names[nodeId], nodeType: 'app' }] });
            else reject({ statusCode: 404 });
          }, wait)
        );
      });
      // The server refuses a search under a source the member cannot open with the 404 of a missing id.
      api.searchNodes.mockImplementation((params: SearchParams) =>
        params.parent && refused.has(params.parent.id) ? Promise.reject({ statusCode: 404 }) : Promise.resolve(page([]))
      );
      const sources = { onlyUnder: roots, projectFiles: files };
      const readable = roots.filter((root) => !refused.has(root.id));
      const { rerender } = render(<FlickeringMenu sources={sources} />);
      await waitFor(
        () => expect(readable.every((root) => useChatStore.getState().collectionMetaCache[root.id]?.ancestorIds)).toBe(true),
        { timeout: 15_000 }
      );
      await waitFor(() => expect(roots.every((root) => lookups.has(root.id))).toBe(true), WAIT);
      // Each source asked once, the refused ones too, never more than 20 at once.
      expect([...lookups.values()].every((asked) => asked === 1)).toBe(true);
      expect(lookups.size).toBe(count);
      expect(peak).toBeLessThanOrEqual(20);

      rerender(<FlickeringMenu query="quarterly" sources={sources} />);
      await screen.findByText('No matches', undefined, WAIT);
      const singles = readable.filter((root) => root.nodeType !== 'app');
      const ofKind = (kind: string) => singles.filter((root) => root.nodeType === kind).map((root) => root.id);
      const parents = searchCalls().flatMap((params) => (params.parent ? [params.parent.id] : []));
      // Project files, then record groups, then folders, each in project order, up to the cap; refused ones never.
      expect(parents).toEqual([files, ...ofKind('recordGroup'), ...ofKind('folder')].slice(0, SCOPED_SEARCH_MAX_SINGLE));
      const apps = new Set(searchCalls().flatMap((params) => (params.parent ? [] : [...(params.connectorIds ?? [])])));
      expect(apps).toEqual(new Set(readable.filter((root) => root.nodeType === 'app').map((root) => root.id)));
      expect(screen.queryByText(NOT_SEARCHED) !== null).toBe(singles.length + 1 > SCOPED_SEARCH_MAX_SINGLE);
      expect(api.listCollectionsForChat).not.toHaveBeenCalled();
    });
  }
});

// A project source could not be found by its own name when the name held "-", "_" or ".".
describe('@ menu in a project: a source found by a name typed with its separators', () => {
  const NAMES = ['src-45', 'src-46', 'team_docs', 'Q4.report', 'Plan 2025 notes'];
  const cases: Array<[string, string[]]> = [
    ['src-45', ['src-45']],
    ['SRC-45', ['src-45']],
    ['src-4', ['src-45', 'src-46']],
    ['src_45', ['src-45']],
    ['team_docs', ['team_docs']],
    ['team_d', ['team_docs']],
    ['q4.rep', ['Q4.report']],
    ['Q4.REPORT', ['Q4.report']],
    ['plan 2025 no', ['Plan 2025 notes']],
    ['2025', ['Plan 2025 notes']],
  ];
  for (const [typed, found] of cases) {
    it(`"${typed}" lists ${found.join(', ')}, sends the text as typed, and shows nothing from outside the project`, async () => {
      n += 1;
      const roots: MentionNode[] = NAMES.map((name, i) => ({ id: `sep-${n}-${i}`, name, nodeType: 'app', connector: 'KB' }));
      // A project source the user cannot open, and an app outside the project, both with matching names.
      const locked: MentionNode = { id: `sep-locked-${n}`, name: `${typed} locked`, nodeType: 'recordGroup', connector: 'KB' };
      api.listCollectionsForChat.mockResolvedValue({ knowledgeBases: [hubRoot(`sep-out-${n}`, `${typed} outside`)], nextCursor: null });
      hub({ readable: Object.fromEntries(roots.map((root) => [root.id, root.name])) });
      const files = `sep-files-${n}`;
      render(<Menu query={typed} sources={{ onlyUnder: [...roots, locked], projectFiles: files }} />);
      await waitFor(() => expect(optionNames()).toEqual(expect.arrayContaining(found)), WAIT);
      await waitFor(() => expect(searchCalls().length).toBeGreaterThan(0), WAIT);
      await new Promise((resolve) => setTimeout(resolve, SCOPED_SEARCH_DEBOUNCE_MS));
      expect(optionNames().filter((name) => NAMES.includes(name ?? ''))).toEqual([...found].sort((a, b) => a.localeCompare(b)));
      expect(screen.queryByText(`${typed} locked`)).toBeNull();
      expect(screen.queryByText(`${typed} outside`)).toBeNull();
      expect(screen.queryByText('No matches')).toBeNull();
      // The server gets the text as typed, and only the project's own sources are searched.
      expect(searchCalls().every((params) => params.q === typed)).toBe(true);
      // The source the user cannot open may still be asked (the server refuses it); it is never listed.
      const inside = new Set([...roots.map((root) => root.id), locked.id, files]);
      expect([...searchedScopes()].every((scope) => inside.has(scope))).toBe(true);
      expect(api.listCollectionsForChat).not.toHaveBeenCalled();
    });
  }
});

// The note sat after "15 more", below what the menu shows without scrolling.
describe('@ menu in a project: the note on sources not searched is the first thing in its group', () => {
  const folders = (): MentionNode[] =>
    Array.from({ length: 25 }, (_, i) => ({ id: `fold-${n}-${i}`, name: `fold-${String(i + 1).padStart(2, '0')}`, nodeType: 'recordGroup', connector: 'KB' }));
  const setUp = () => {
    n += 1;
    const roots = folders();
    useChatStore.setState({
      collectionMetaCache: Object.fromEntries(roots.map((root) => [root.id, { name: root.name, nodeType: root.nodeType, connector: 'KB', ancestorIds: [] }])),
    });
    api.searchNodes.mockImplementation((params: SearchParams) => {
      const at = roots.findIndex((root) => root.id === params.parent?.id);
      return Promise.resolve(page(at < 0 || params.q !== 'kappa' ? [] : [record(`doc-${n}-${at}`, `doc-${String(at + 1).padStart(2, '0')}-kappa`)]));
    });
    return roots;
  };
  const before = (a: Node, b: Node) => Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);

  it('comes before the first result and before "N more", in the first group of the list, in readable text', async () => {
    const roots = setUp();
    render(<Menu query="kappa" sources={{ onlyUnder: roots, projectFiles: null }} />);
    // One row fewer than without the note, so "N more" stays in view under it.
    await screen.findByText('16 more', undefined, WAIT);
    const note = screen.getByText(NOT_SEARCHED);
    const listbox = screen.getByRole('listbox');
    const firstGroup = listbox.querySelector('[role="group"]');
    expect(firstGroup?.contains(note)).toBe(true);
    const options = within(listbox).getAllByRole('option');
    expect(options.length).toBe(5);
    for (const option of options) expect(before(note, option)).toBe(true);
    // Nothing but the group's label comes before it.
    const label = within(firstGroup as HTMLElement).getByText('Sources');
    expect(before(label, note)).toBe(true);
    // Step-11 or the menu's secondary text, never a faint step 9 or 10.
    const colour = (note as HTMLElement).style.color;
    expect(colour).toMatch(/var\(--(text-secondary|[a-z]+-11)\)/);
  });

  it('stays first when the group is opened whole', async () => {
    const roots = setUp();
    render(<Menu query="kappa" sources={{ onlyUnder: roots, projectFiles: null }} />);
    fireEvent.click(await screen.findByText('16 more', undefined, WAIT));
    await waitFor(() => expect(screen.getAllByRole('option').length).toBe(20), WAIT);
    const note = screen.getByText(NOT_SEARCHED);
    for (const option of screen.getAllByRole('option')) expect(before(note, option)).toBe(true);
  });

  it('shows the usual five rows when every source was searched', async () => {
    const roots = setUp().slice(0, SCOPED_SEARCH_MAX_SINGLE);
    render(<Menu query="kappa" sources={{ onlyUnder: roots, projectFiles: null }} />);
    await screen.findByText('15 more', undefined, WAIT);
    expect(screen.queryByText(NOT_SEARCHED)).toBeNull();
  });

  it('comes before "No matches" when nothing matched', async () => {
    const roots = setUp();
    render(<Menu query="zzqx" sources={{ onlyUnder: roots, projectFiles: null }} />);
    const note = await screen.findByText(NOT_SEARCHED, undefined, WAIT);
    expect(before(note, await screen.findByText('No matches', undefined, WAIT))).toBe(true);
  });
});

const FAILED_LINE = "Some project sources couldn't be loaded.";
const placeLookups = (nodeId: string) =>
  api.getNodeChildren.mock.calls.filter(([, asked, params]) => asked === nodeId && params?.include === 'breadcrumbs').length;

describe('@ menu in a project: a source that failed to load, with the menu closed and opened again', () => {
  afterEach(() => vi.useRealTimers());

  it('shows the line and Retry on every open until it loads, and asks again when the menu opens anew', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const id = ids();
    const failing = new Set([id.specs]);
    hub({ readable: { [id.jira]: 'Team Jira', [id.specs]: 'Specs' }, failing });
    const sources = { ...project(id), projectFiles: null };
    const first = render(<Menu sources={sources} />);
    await screen.findByText('Team Jira', undefined, WAIT);
    // The first answer is a failure: the menu says so at once, not after every attempt.
    await screen.findByText(FAILED_LINE, undefined, WAIT);
    expect(placeLookups(id.specs)).toBe(1);

    // "@", Backspace, "@" within 1.5 s: the menu that asked is gone before its next attempt.
    first.unmount();
    await act(() => vi.advanceTimersByTimeAsync(1500));
    const second = render(<Menu sources={sources} />);
    await screen.findByText(FAILED_LINE, undefined, WAIT);
    // Opened anew: asked again at once (attempt 2 of 3), and still said while it fails.
    await waitFor(() => expect(placeLookups(id.specs)).toBe(2), WAIT);
    expect(optionNames()).toEqual(['Team Jira']);
    expect(screen.getByRole('button', { name: 'Try again' })).toBeTruthy();

    // Its last attempt comes from the open menu, though the menu that set it up is gone.
    second.unmount();
    const third = render(<Menu sources={sources} />);
    await waitFor(() => expect(placeLookups(id.specs)).toBe(3), WAIT);
    await screen.findByText(FAILED_LINE, undefined, WAIT);
    // Every attempt spent: opening again asks nothing more, and still says so.
    third.unmount();
    for (let i = 0; i < 2; i += 1) {
      const again = render(<Menu sources={sources} />);
      await screen.findByText(FAILED_LINE, undefined, WAIT);
      expect(screen.getByRole('button', { name: 'Try again' })).toBeTruthy();
      await act(() => vi.advanceTimersByTimeAsync(10_000));
      expect(placeLookups(id.specs)).toBe(3);
      again.unmount();
    }

    // It loads: listed, and the line goes.
    failing.clear();
    render(<Menu sources={sources} />);
    fireEvent.click(await screen.findByRole('button', { name: 'Try again' }, WAIT));
    await screen.findByText('Specs', undefined, WAIT);
    expect(optionNames()).toEqual(['Team Jira', 'Specs']);
    expect(screen.queryByText(FAILED_LINE)).toBeNull();
    expect(placeLookups(id.jira)).toBe(1);
  });

  it('Retry searches again under a source a search left out while its lookup had given up', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const id = ids();
    const failing = new Set([id.specs]);
    hub({ readable: { [id.jira]: 'Team Jira', [id.specs]: 'Specs' }, failing });
    api.searchNodes.mockImplementation((params: SearchParams) =>
      Promise.resolve(page(scopesOf(params).includes(id.specs) ? [record('hit-specs', 'Launch spec')] : []))
    );
    const sources = { ...project(id), projectFiles: null };
    const view = render(<Menu sources={sources} />);
    await screen.findByText(FAILED_LINE, undefined, WAIT);
    await act(() => vi.advanceTimersByTimeAsync(3000));
    await waitFor(() => expect(placeLookups(id.specs)).toBe(2), WAIT);
    await act(() => vi.advanceTimersByTimeAsync(6000));
    await waitFor(() => expect(placeLookups(id.specs)).toBe(3), WAIT);

    // Every attempt spent: the search leaves the source out.
    view.rerender(<Menu query="launch" sources={sources} />);
    await act(() => vi.advanceTimersByTimeAsync(1000));
    expect(searchedScopes().has(id.specs)).toBe(false);

    failing.clear();
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    await screen.findByText('Launch spec', undefined, WAIT);
    expect(searchedScopes().has(id.specs)).toBe(true);
  });

  it('Retry does not search again when the running search already covered the source whose lookup gave up', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const id = ids();
    const failing = new Set([id.specs]);
    hub({ readable: { [id.jira]: 'Team Jira', [id.specs]: 'Specs' }, failing });
    api.searchNodes.mockImplementation((params: SearchParams) =>
      Promise.resolve(page(scopesOf(params).includes(id.specs) ? [record('hit-specs', 'Launch spec')] : []))
    );
    const sources = { ...project(id), projectFiles: null };
    // Searched while its lookup is still being asked again: the search includes it.
    render(<Menu query="launch" sources={sources} />);
    await screen.findByText('Launch spec', undefined, WAIT);
    expect(searchedScopes().has(id.specs)).toBe(true);
    for (const ms of [3000, 6000, 1000]) await act(() => vi.advanceTimersByTimeAsync(ms));
    await waitFor(() => expect(placeLookups(id.specs)).toBe(3), WAIT);
    const searches = searchCalls().length;

    failing.clear();
    fireEvent.click(await screen.findByRole('button', { name: 'Try again' }, WAIT));
    await waitFor(() => expect(placeLookups(id.specs)).toBe(4), WAIT);
    await act(() => vi.advanceTimersByTimeAsync(1000));
    expect(screen.queryByText(FAILED_LINE)).toBeNull();
    expect(searchCalls().length).toBe(searches);
    expect(screen.getByText('Launch spec')).toBeTruthy();
  });

  it('a menu opened while the failed lookup waits picks up its next attempt from the timer, in step 3 s apart', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const id = ids();
    hub({ readable: { [id.jira]: 'Team Jira' }, failing: new Set([id.specs]) });
    const sources = { ...project(id), projectFiles: null };
    // Two menus at once (a second composer): the one that asked closes, the other stays.
    const asker = render(<Menu sources={sources} />);
    const stays = render(<Menu sources={sources} />);
    await waitFor(() => expect(screen.getAllByText(FAILED_LINE).length).toBe(2), WAIT);
    expect(placeLookups(id.specs)).toBe(1);
    asker.unmount();
    await act(() => vi.advanceTimersByTimeAsync(3000));
    await waitFor(() => expect(placeLookups(id.specs)).toBe(2), WAIT);
    await act(() => vi.advanceTimersByTimeAsync(6000));
    await waitFor(() => expect(placeLookups(id.specs)).toBe(3), WAIT);
    expect(within(stays.container).getByText(FAILED_LINE)).toBeTruthy();
  });
});

describe('@ menu in a project: where the "couldn\'t be loaded" line shows', () => {
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  const hostGroups = [
    { key: 'chat', label: 'In this chat', items: [{ key: 'pipeshub', label: 'PipesHub' }], limit: 5, status: 'ready' as const },
    {
      key: 'people',
      label: 'People',
      items: ['Ada Admin', 'Ben Owner', 'Chen Reader', 'Dana Editor'].map((name) => ({ key: `person:${name}`, label: name })),
      limit: 5,
      status: 'ready' as const,
    },
  ];
  function HostMenu({ query = '', sources }: { query?: string; sources: MentionSourcesOptions }) {
    return (
      <Theme>
        <MentionMenu query={query} onPick={vi.fn()} onClearQuery={vi.fn()} maxHeight={300} listId="menu" onActiveChange={vi.fn()} footer={null} groups={hostGroups} sources={sources} />
      </Theme>
    );
  }
  const phone = (matches: boolean) =>
    vi.stubGlobal('matchMedia', (query: string) => ({ matches, media: query, addEventListener: vi.fn(), removeEventListener: vi.fn() }));
  const before = (a: Node, b: Node) => Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);
  const setUp = () => {
    const id = ids();
    hub({ readable: { [id.jira]: 'Team Jira' }, failing: new Set([id.specs]) });
    return { ...project(id), projectFiles: null };
  };

  for (const isPhone of [false, true]) {
    it(`with a bare @ and groups above Sources, it shows above the list, before every group (${isPhone ? '375' : '1440'} px)`, async () => {
      phone(isPhone);
      render(<HostMenu sources={setUp()} />);
      const line = await screen.findByText(FAILED_LINE, undefined, WAIT);
      const notice = line.closest('[role="alert"]') as HTMLElement;
      const listbox = screen.getByRole('listbox');
      // Outside the scrolled list, ahead of it: seen without scrolling, whatever the groups above Sources hold.
      expect(listbox.contains(notice)).toBe(false);
      expect(before(notice, listbox)).toBe(true);
      expect(screen.getAllByText(FAILED_LINE)).toHaveLength(1);
      // The Sources group still lists what loaded, after the host's groups.
      expect(optionNames()).toEqual(['PipesHub', 'Ada Admin', 'Ben Owner', 'Chen Reader', 'Dana Editor', 'Team Jira']);
      // Secondary text, as the other notes under a label; Retry in the page's font with a finger-sized target on a phone.
      expect((line as HTMLElement).style.color).toBe('var(--text-secondary)');
      const retry = within(notice).getByRole('button', { name: 'Try again' });
      expect(retry.style.fontFamily).toBe('inherit');
      if (isPhone) {
        expect(retry.style.minHeight).toBe('44px');
        expect(retry.style.minWidth).toBe('44px');
      } else {
        expect(retry.style.minHeight).toBe('24px');
      }
    });
  }

  it('when Sources is the first group, it shows under its label, before the first row', async () => {
    render(<Menu sources={setUp()} />);
    const line = await screen.findByText(FAILED_LINE, undefined, WAIT);
    const notice = line.closest('[role="alert"]') as HTMLElement;
    const listbox = screen.getByRole('listbox');
    const group = listbox.querySelector('[role="group"]') as HTMLElement;
    expect(group.contains(notice)).toBe(true);
    expect(before(within(group).getByText('Sources'), notice)).toBe(true);
    for (const option of within(listbox).getAllByRole('option')) expect(before(notice, option)).toBe(true);
  });

  it('while searching, it shows under the Sources label, before the results', async () => {
    const sources = setUp();
    api.searchNodes.mockResolvedValue(page([record(`team-${n}`, 'Team roadmap')]));
    render(<HostMenu query="team" sources={sources} />);
    await screen.findByText('Team roadmap', undefined, WAIT);
    const line = await screen.findByText(FAILED_LINE, undefined, WAIT);
    const notice = line.closest('[role="alert"]') as HTMLElement;
    for (const option of screen.getAllByRole('option')) expect(before(notice, option)).toBe(true);
  });
});

describe('@ menu in a project: sources saved without a name', () => {
  it('lists and finds them by the name their place lookup gives, and names none it cannot open', async () => {
    const id = ids();
    // Saved through the API with ids only: the project gives no names.
    hub({ readable: { [id.jira]: 'q4.rep', [id.specs]: 'team_docs' } });
    const sources: MentionSourcesOptions = {
      onlyUnder: [
        { id: id.jira, name: '', nodeType: 'app', connector: '' },
        { id: id.specs, name: '', nodeType: 'app', connector: '' },
        { id: id.hidden, name: '', nodeType: 'app', connector: '' },
      ],
      projectFiles: null,
    };
    const { rerender } = render(<Menu sources={sources} />);
    await waitFor(() => expect(optionNames()).toEqual(['q4.rep', 'team_docs']), WAIT);
    expect(useChatStore.getState().collectionMetaCache[id.hidden]?.unavailable).toBe(true);
    for (const [typed, found] of [['q4.rep', 'q4.rep'], ['team_docs', 'team_docs'], ['team', 'team_docs']] as const) {
      rerender(<Menu query={typed} sources={sources} />);
      await waitFor(() => expect(optionNames()).toEqual([found]), WAIT);
    }
    // No id is ever shown as a name.
    expect(document.body.textContent).not.toContain(id.jira);
    expect(document.body.textContent).not.toContain(id.hidden);
  });
});

describe('@ menu in a project: the project scope hydrated again while its sources are being placed', () => {
  afterEach(() => vi.useRealTimers());

  it('still finds every source by its name when the tool catalog lands between the place lookups', async () => {
    vi.useFakeTimers();
    n += 1;
    const names = ['q4.rep', 'team_docs', 'Q4-plan 🚀', 'تقارير الإطلاق'];
    const roots = names.map((name, i) => ({ id: `pn-${n}-${i}`, name, nodeType: 'app', connector: 'KB' }));
    // The lookups answer when told: the first two before the catalog, the last two after, as a page load can order them.
    const answers = new Map<string, () => void>();
    api.getNodeChildren.mockImplementation((_type: string, id: string, params: { include?: string }) => {
      if (params?.include !== 'breadcrumbs') return Promise.resolve(page([]));
      const root = roots.find((r) => r.id === id);
      return new Promise((resolve) => answers.set(id, () => resolve({ ...page([]), breadcrumbs: [{ id, name: root?.name ?? id, nodeType: 'app' }] })));
    });
    const scope = (toolCatalogFullNames: string[]) => ({
      projectId: `proj-${n}`,
      connectors: [],
      knowledgeCollectionRows: roots.map(({ id, name }) => ({ id, name, sourceType: 'KB' })),
      knowledgeDefaults: { apps: [], kb: roots.map((r) => r.id) },
      linkedKnowledgeBaseId: null,
      toolGroups: [],
      mcpGroups: [],
      toolCatalogFullNames,
    });
    // The project loads: its scope is hydrated before the catalog.
    useChatStore.getState().setProjectScope(scope([]));
    const sources = { onlyUnder: roots, projectFiles: null };
    const { rerender } = render(<Menu sources={sources} />);
    await act(() => vi.advanceTimersByTimeAsync(0));
    expect(answers.size).toBe(4);
    for (const root of roots.slice(0, 2)) answers.get(root.id)?.();
    await act(() => vi.advanceTimersByTimeAsync(0));
    // The catalog arrives: the same project is hydrated again.
    act(() => useChatStore.getState().setProjectScope(scope(['i1:slack.send'])));
    for (const root of roots.slice(2)) answers.get(root.id)?.();
    await act(() => vi.advanceTimersByTimeAsync(0));

    for (const [typed, want] of [['q4.rep', 'q4.rep'], ['team_docs', 'team_docs'], ['Q4-plan', 'Q4-plan 🚀'], ['تقارير', 'تقارير الإطلاق']] as const) {
      rerender(<Menu query={typed} sources={sources} />);
      await act(() => vi.advanceTimersByTimeAsync(SCOPED_SEARCH_DEBOUNCE_MS + 50));
      expect(optionNames()).toContain(want);
      expect(screen.queryByText('No matches')).toBeNull();
    }
    // Each source was looked up once: nothing had to be asked again.
    for (const root of roots) expect(placeLookups(root.id)).toBe(1);
  });
});

describe('@ menu in a project: Try again by keyboard', () => {
  afterEach(() => vi.unstubAllGlobals());

  const key = (k: string) => ({ key: k, shiftKey: false, altKey: false, ctrlKey: false, metaKey: false, nativeEvent: { isComposing: false }, preventDefault: vi.fn() });
  function KeyMenu({ sources, handle, onActive }: { sources: MentionSourcesOptions; handle: React.RefObject<MentionMenuHandle>; onActive: (id: string | undefined) => void }) {
    return (
      <Theme>
        <MentionMenu ref={handle} query="" onPick={vi.fn()} onClearQuery={vi.fn()} maxHeight={400} listId="menu" onActiveChange={onActive} footer={null} sources={sources} />
      </Theme>
    );
  }
  const setUp = (allFailing = false) => {
    const id = ids();
    const failing = new Set(allFailing ? [id.jira, id.specs, id.hidden] : [id.specs]);
    hub({ readable: allFailing ? {} : { [id.jira]: 'Team Jira', [id.hidden]: 'Roadmap' }, failing });
    const sources = { ...project(id, [{ id: id.hidden, name: 'Roadmap', nodeType: 'app', connector: 'KB' }]), projectFiles: null };
    const handle = React.createRef<MentionMenuHandle>();
    const onActive = vi.fn();
    render(<KeyMenu sources={sources} handle={handle} onActive={onActive} />);
    const press = (k: string) => {
      const event = key(k);
      let used = false;
      act(() => {
        used = handle.current?.keyDown(event, true) ?? false;
      });
      return { used, prevented: event.preventDefault.mock.calls.length > 0 };
    };
    const active = () => onActive.mock.calls.at(-1)?.[0];
    return { id, press, active };
  };
  const retryButton = () => screen.getByRole('button', { name: 'Try again' });

  it('the arrow keys reach it next to the first result, and Enter, Space or Tab there asks again', async () => {
    const { id, press, active } = setUp();
    await screen.findByText(FAILED_LINE, undefined, WAIT);
    await waitFor(() => expect(optionNames()).toEqual(['Team Jira', 'Roadmap']), WAIT);
    // The results are moved through as before.
    expect(active()).toBe('menu-0');
    press('ArrowDown');
    expect(active()).toBe('menu-1');
    // Past the last result, and above the first one: Try again, ringed as the active place.
    press('ArrowDown');
    expect(active()).toBe('menu-retry');
    expect(retryButton().id).toBe('menu-retry');
    expect(retryButton().style.outline).toContain('var(--focus-8)');
    press('ArrowDown');
    expect(active()).toBe('menu-0');
    expect(retryButton().style.outline).toBe('');
    press('ArrowUp');
    expect(active()).toBe('menu-retry');
    press('ArrowUp');
    expect(active()).toBe('menu-1');

    let asked = placeLookups(id.specs);
    for (const k of ['Enter', ' ', 'Tab']) {
      press('ArrowDown');
      expect(active()).toBe('menu-retry');
      const { used, prevented } = press(k);
      expect(used).toBe(true);
      expect(prevented).toBe(true);
      await waitFor(() => expect(placeLookups(id.specs)).toBe(asked + 1), WAIT);
      asked += 1;
      await screen.findByText(FAILED_LINE, undefined, WAIT);
      // The line went while it asked: the keys are back on the result they left, the results where they were.
      await waitFor(() => expect(active()).toBe('menu-1'), WAIT);
      expect(optionNames()).toEqual(['Team Jira', 'Roadmap']);
    }
    // The text keeps its keys when Try again is not the active place.
    expect(press(' ').used).toBe(false);
  });

  it('with no result to move to, Tab and the arrow keys stay in the menu on it', async () => {
    const { id, press, active } = setUp(true);
    await screen.findByText(FAILED_LINE, undefined, WAIT);
    expect(screen.queryAllByRole('option')).toEqual([]);
    const tab = press('Tab');
    expect(tab.used).toBe(true);
    expect(tab.prevented).toBe(true);
    expect(active()).toBe('menu-retry');
    expect(press('ArrowDown').used).toBe(true);
    expect(active()).toBe('menu-retry');
    const before = placeLookups(id.specs);
    press('Enter');
    await waitFor(() => expect(placeLookups(id.specs)).toBe(before + 1), WAIT);
  });

  it('pointing at a result takes the ring off it', async () => {
    const { press, active } = setUp();
    await screen.findByText(FAILED_LINE, undefined, WAIT);
    await waitFor(() => expect(optionNames()).toEqual(['Team Jira', 'Roadmap']), WAIT);
    press('ArrowUp');
    expect(active()).toBe('menu-retry');
    fireEvent.mouseMove(screen.getAllByRole('option')[1]);
    fireEvent.mouseEnter(screen.getAllByRole('option')[1]);
    await waitFor(() => expect(active()).toBe('menu-1'));
    expect(retryButton().style.outline).toBe('');
  });

  for (const isPhone of [false, true]) {
    it(`is a ${isPhone ? '44' : '24'} px target (${isPhone ? '375' : '1440'} px), and a real button the pointer can press`, async () => {
      vi.stubGlobal('matchMedia', (query: string) => ({ matches: isPhone, media: query, addEventListener: vi.fn(), removeEventListener: vi.fn() }));
      setUp();
      await screen.findByText(FAILED_LINE, undefined, WAIT);
      const button = retryButton();
      expect(button.tagName).toBe('BUTTON');
      expect(button.getAttribute('tabindex')).toBeNull();
      expect(button.style.minHeight).toBe(isPhone ? '44px' : '24px');
      if (isPhone) expect(button.style.minWidth).toBe('44px');
      // Read with the line it retries.
      const described = document.getElementById(button.getAttribute('aria-describedby') ?? '');
      expect(described?.textContent).toBe(FAILED_LINE);
    });
  }
});

describe('@ menu in a project: a source the person can no longer open, named before', () => {
  it('shows no name for it anywhere, bare or searched, and searches nothing under it', async () => {
    const id = ids();
    hub({ readable: { [id.jira]: 'Team Jira' } });
    // Named in the project and seen while it could be opened; the server refuses it now.
    useChatStore.setState({
      collectionMetaCache: { [id.specs]: { name: 'Secret plan', nodeType: 'app', connector: 'KB', ancestorIds: [], unavailable: true } },
      collectionNamesCache: { [id.specs]: 'Secret plan' },
    });
    const sources = { onlyUnder: [{ id: id.jira, name: 'Team Jira', nodeType: 'app', connector: 'Jira' }, { id: id.specs, name: 'Secret plan', nodeType: 'app', connector: 'KB' }], projectFiles: null };
    const exposed = () =>
      [document.body.textContent ?? '', ...[...document.querySelectorAll('*')].flatMap((el) => [...el.attributes].map((a) => a.value))].join('\n');
    const { rerender } = render(<Menu sources={sources} />);
    await waitFor(() => expect(optionNames()).toEqual(['Team Jira']), WAIT);
    expect(exposed()).not.toContain('Secret plan');
    rerender(<Menu query="secret" sources={sources} />);
    await waitFor(() => expect(screen.getByText('No matches')).toBeTruthy(), WAIT);
    expect(exposed()).not.toContain('Secret plan');
    expect(searchedScopes().has(id.specs)).toBe(false);
  });
});

describe('@ menu in a project: a source whose lookup failed and is asked again', () => {
  afterEach(() => vi.useRealTimers());

  it('Try again pressed while an attempt is still out adds no second request for it', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const id = ids();
    let release: (() => void) | null = null;
    let calls = 0;
    api.getNodeChildren.mockImplementation((_type: string, nodeId: string, params: { include?: string }) => {
      if (params?.include !== 'breadcrumbs') return Promise.resolve(page([]));
      if (nodeId !== id.specs) return Promise.resolve({ ...page([]), breadcrumbs: [{ id: nodeId, name: 'Team Jira', nodeType: 'app' }] });
      calls += 1;
      if (calls === 1) return Promise.reject({ statusCode: 500 });
      return new Promise((_resolve, reject) => {
        release = () => reject({ statusCode: 500 });
      });
    });
    const sources = { ...project(id), projectFiles: null };
    const first = render(<Menu sources={sources} />);
    await screen.findByText(FAILED_LINE, undefined, WAIT);
    first.unmount();
    // Opened again: attempt 2 goes out at once and hangs.
    render(<Menu sources={sources} />);
    await waitFor(() => expect(placeLookups(id.specs)).toBe(2), WAIT);
    for (let i = 0; i < 5; i += 1) fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    await act(() => vi.advanceTimersByTimeAsync(50));
    expect(placeLookups(id.specs)).toBe(2);
    act(() => release?.());
    await act(() => vi.advanceTimersByTimeAsync(10));
    expect(screen.getByText(FAILED_LINE)).toBeTruthy();
  });

  it('is not waited for while its next attempt is due: the line shows, and no loading state', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const id = ids();
    hub({ readable: {}, failing: new Set([id.jira, id.specs]) });
    render(<Menu sources={{ ...project(id), projectFiles: null }} />);
    // One failed attempt each; the next is 3 s away.
    await screen.findByText(FAILED_LINE, undefined, WAIT);
    expect(placeLookups(id.specs)).toBe(1);
    expect(screen.queryByTestId('mention-group-loading-sources')).toBeNull();
  });

  it('once loaded after a failure, is not said to have failed if its place is later forgotten', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const id = ids();
    const failing = new Set([id.specs]);
    hub({ readable: { [id.jira]: 'Team Jira', [id.specs]: 'Specs' }, failing });
    render(<Menu sources={{ ...project(id), projectFiles: null }} />);
    await screen.findByText(FAILED_LINE, undefined, WAIT);
    failing.clear();
    await act(() => vi.advanceTimersByTimeAsync(3000));
    await waitFor(() => expect(optionNames()).toEqual(['Team Jira', 'Specs']), WAIT);
    expect(screen.queryByText(FAILED_LINE)).toBeNull();
    // The project's sources are set again: its entry is replaced, without its place, as setProjectScope does.
    act(() =>
      useChatStore.setState((s) => ({ collectionMetaCache: { ...s.collectionMetaCache, [id.specs]: { name: 'Specs', nodeType: 'app', connector: 'KB' } } }))
    );
    expect(useChatStore.getState().collectionMetaCache[id.specs].ancestorIds).toBeUndefined();
    await act(() => vi.advanceTimersByTimeAsync(50));
    expect(screen.queryByText(FAILED_LINE)).toBeNull();
  });
});
