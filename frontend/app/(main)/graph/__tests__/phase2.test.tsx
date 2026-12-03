// Counted groups, owner-qualified names, the path between two symbols, the code preview and search ranking.
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import en from '@/lib/i18n/locales/en-US.json';
import { DetailPanel } from '../components/detail-panel';
import { rankHits } from '../components/search-box';
import { ExplorerController, GROUP_PAGE, type ExplorerApi } from '../controller';
import { emptyModel, mergeExpand } from '../model/graph-model';
import { groupKey } from '../model/group-placement';
import { displayLabels } from '../model/labels';
import { useGraphStore } from '../store';
import type { ExpandRequest, ExpandResponse, PathResponse } from '../types';
import { callers, fakeExpand } from './fake-graph';

vi.mock('@/lib/api', async () => {
  const { ErrorType } = await import('@/lib/api/api-error');
  return { apiClient: {}, ErrorType };
});
vi.mock('@/lib/i18n', () => ({ i18n: { t: (key: string) => key } }));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    i18n: { language: 'en-US' },
    t: (key: string, vars?: Record<string, unknown>) => {
      let cur: unknown = en;
      for (const part of key.split('.')) {
        if (typeof cur !== 'object' || cur === null || !(part in cur)) return key;
        cur = (cur as Record<string, unknown>)[part];
      }
      return typeof cur === 'string' ? cur.replace(/{{(\w+)}}/g, (_, k) => String(vars?.[k] ?? '')) : key;
    },
  }),
}));

beforeEach(() => useGraphStore.getState().reset());
afterEach(cleanup);
const ui = (node: React.ReactNode) => render(<Theme>{node}</Theme>);

/** The fake expand, answering a counted first page as the server does: the whole count, and whether it is a floor. */
const counted = (expand: ExplorerApi['expand'], cap = 1000) => async (req: ExpandRequest): Promise<ExpandResponse> => {
  const page = await expand(req);
  if (!req.count) return page;
  const all = await expand({ ...req, limit: 100, cursor: undefined });
  return { ...page, anchors: page.anchors.map((a) => ({ id: a.id, total: Math.min(all.edges.length, cap), atLeast: all.edges.length > cap })) };
};

describe('counted groups', () => {
  it('asks for a count on a group\'s first page only, and shows the true number', async () => {
    const real = fakeExpand([...callers('block:hub', 25), { from: 'block:hub', to: 'block:dep' }]);
    const api = { expand: vi.fn(counted(real)), resolve: vi.fn(), revalidate: vi.fn() } as unknown as ExplorerApi & { expand: ReturnType<typeof vi.fn> };
    const controller = new ExplorerController(api);
    await controller.open('block:hub');
    expect(api.expand.mock.calls.every(([req]) => (req as ExpandRequest).count === true)).toBe(true);
    const key = groupKey('block:hub', 'in', 'calls');
    expect(controller.getSnapshot().model.groups[key]).toMatchObject({ total: 25, exact: true, counted: true });
    api.expand.mockClear();
    await controller.showMore(key);
    expect((api.expand.mock.calls[0][0] as ExpandRequest).count).toBeUndefined();
    // A later page does not change a counted number.
    expect(controller.getSnapshot().model.groups[key]).toMatchObject({ total: 25, exact: true, members: expect.any(Array) });
    expect(controller.getSnapshot().model.groups[key].members).toHaveLength(2 * GROUP_PAGE);
  });

  it('says "at least" when the count stopped at its cap', () => {
    const model = mergeExpand(
      emptyModel(),
      { source: 'code', nodeIds: ['block:a'], count: true },
      {
        nodes: [{ id: 'block:a' }, { id: 'block:b' }],
        edges: [{ id: 'e', from: 'block:b', to: 'block:a', type: 'CALLS' }],
        anchors: [{ id: 'block:a', total: 1000, atLeast: true }],
        page: { truncated: true, incomplete: false, nextCursor: 'c' },
        graphStatus: 'ready',
      },
      { side: 'in', family: 'calls' },
    );
    expect(model.groups[groupKey('block:a', 'in', 'calls')]).toMatchObject({ total: 1000, exact: false, counted: true });
  });
});

describe('owner-qualified names', () => {
  it('names a member by its owner, and keeps a placeholder\'s label', () => {
    const names = displayLabels({
      a: { id: 'a', label: 'fire', kind: 'method', qualifiedName: 'method:Emitter.fire' },
      b: { id: 'b', label: 'fire', kind: 'method', qualifiedName: 'method:PauseableEmitter.fire' },
      c: { id: 'c', label: 'Emitter', kind: 'class', qualifiedName: 'class:Emitter' },
      d: { id: 'd', label: 'dom.ts · top level', kind: 'statements', qualifiedName: 'statements:Emitter@2d14ab97#6' },
    });
    expect(names).toEqual({ a: 'Emitter.fire', b: 'PauseableEmitter.fire', c: 'Emitter', d: 'dom.ts · top level' });
  });
});

describe('the path between two symbols', () => {
  const answer: PathResponse = {
    found: true,
    nodes: [{ id: 'block:a', label: 'a' }, { id: 'block:b', label: 'b' }, { id: 'block:c', label: 'c' }],
    edges: [
      { id: 'e1', from: 'block:a', to: 'block:b', type: 'CALLS' },
      { id: 'e2', from: 'block:b', to: 'block:c', type: 'INHERITS' },
    ],
  };
  const setup = (path: ExplorerApi['path']) => {
    const api = { expand: vi.fn(fakeExpand([{ from: 'block:a', to: 'block:x' }])), resolve: vi.fn(async () => ({ nodeId: 'block:c' })), revalidate: vi.fn(), path: vi.fn(path) } as unknown as ExplorerApi;
    return { api, controller: new ExplorerController(api) };
  };

  it('draws the hops in a row as a view of its own, and Back to the graph re-opens the focus', async () => {
    const { controller } = setup(async () => answer);
    await controller.open('block:a');
    expect(await controller.findPath('block:a', 'block:c')).toBe(true);
    const snap = controller.getSnapshot();
    expect(snap.path).toEqual({ from: 'block:a', to: 'block:c', found: true, reversed: false });
    expect(Object.keys(snap.model.nodes).sort()).toEqual(['block:a', 'block:b', 'block:c']);
    expect(['block:a', 'block:b', 'block:c'].map((id) => snap.model.positions[id].c)).toEqual([0, 1, 2]);
    expect(useGraphStore.getState().trail).toEqual(['block:a']);
    await controller.closePath();
    expect(controller.getSnapshot().path).toBeNull();
    expect(Object.keys(controller.getSnapshot().model.nodes)).toContain('block:x');
  });

  it('says there is no path without replacing the view, and finds one to a searched symbol', async () => {
    const { controller, api } = setup(async () => ({ found: false, nodes: [], edges: [] }));
    await controller.open('block:a');
    const before = controller.getSnapshot().model;
    await controller.findPath('block:a', 'block:z');
    expect(controller.getSnapshot().path).toMatchObject({ found: false });
    expect(controller.getSnapshot().model).toBe(before);
    await controller.closePath();
    expect(controller.getSnapshot().path).toBeNull();
    await controller.findPathToAddress('block:a', { source: 'code', repo: 'r', filePath: 'f.ts' });
    expect(api.path).toHaveBeenLastCalledWith({ source: 'code', fromId: 'block:a', toId: 'block:c', includeTests: false });
  });

  it('lists the hops in words in the panel, and offers the way back', () => {
    const model = { ...emptyModel(), nodes: Object.fromEntries(answer.nodes.map((n) => [n.id, n])), edges: Object.fromEntries(answer.edges.map((e) => [e.id, e])) };
    const onClosePath = vi.fn();
    ui(<DetailPanel model={model} selection={null} path={{ from: 'block:a', to: 'block:c', found: true, reversed: false }} onClosePath={onClosePath} onOpen={vi.fn()} onExpand={vi.fn()} onShowMore={vi.fn()} />);
    expect(screen.getByRole('heading', { name: 'How a reaches c' })).toBeTruthy();
    expect(screen.queryByText(/does not reach/)).toBeNull();
    expect(screen.getAllByRole('listitem').map((li) => li.textContent)).toEqual(['a calls b', 'b extends c']);
    fireEvent.click(screen.getByRole('button', { name: en.graph.path.back }));
    expect(onClosePath).toHaveBeenCalled();
  });

  it('names a reversed path from where it was walked, and reads a climb to a container from the member', () => {
    // a does not reach c; c calls b, a method of a: the walk climbs from b to a against the METHOD link.
    const nodes = { 'block:a': { id: 'block:a', label: 'a' }, 'block:b': { id: 'block:b', label: 'b' }, 'block:c': { id: 'block:c', label: 'c' } };
    const edges = { e1: { id: 'e1', from: 'block:c', to: 'block:b', type: 'CALLS' }, e2: { id: 'e2', from: 'block:a', to: 'block:b', type: 'METHOD' } };
    ui(<DetailPanel model={{ ...emptyModel(), nodes, edges }} selection={null} path={{ from: 'block:a', to: 'block:c', found: true, reversed: true }} onClosePath={vi.fn()} onOpen={vi.fn()} onExpand={vi.fn()} onShowMore={vi.fn()} />);
    expect(screen.getByRole('heading', { name: 'How c reaches a' })).toBeTruthy();
    expect(screen.getByText('a does not reach c, so this path runs the other way.')).toBeTruthy();
    expect(screen.getAllByRole('listitem').map((li) => li.textContent)).toEqual(['c calls b', 'b method of a']);
  });
});

describe('the details panel', () => {
  const model = {
    ...emptyModel(),
    nodes: {
      'block:a': { id: 'block:a', label: 'a', recordId: 'rec-a', file: 'src/a.ts', line: 10, endLine: 12 },
      'block:b': { id: 'block:b', label: 'b', recordId: 'rec-b', file: 'src/b.ts', line: 3 },
    },
    edges: { e: { id: 'e', from: 'block:a', to: 'block:b', type: 'CALLS', line: 11, confidence: 'EXTRACTED' } },
  };
  const actions = () => ({ onOpen: vi.fn(), onExpand: vi.fn(), onShowMore: vi.fn() });

  it('shows a symbol\'s code with a link to it in the repository, and the line a link was found on', async () => {
    const read = vi.fn(async (_r: string, from: number) => ({ startLine: from, code: 'one\ntwo\nthree', webUrl: 'https://github.com/o/r/blob/x/src/a.ts#L10-L12' }));
    ui(<DetailPanel model={model} selection="block:a" readLines={read} {...actions()} />);
    await act(async () => undefined);
    expect(read).toHaveBeenCalledWith('rec-a', 10, 12, expect.anything());
    expect(screen.getByText('two')).toBeTruthy();
    expect(screen.getByRole('link', { name: /Open in the repository/ }).getAttribute('href')).toContain('#L10-L12');
    cleanup();
    ui(<DetailPanel model={model} selection={null} edgeSelection="e" readLines={read} {...actions()} />);
    await act(async () => undefined);
    expect(read).toHaveBeenLastCalledWith('rec-a', 6, 16, expect.anything());
  });

  it('never links to an address that is not a web page', async () => {
    const read = vi.fn(async () => ({ startLine: 10, code: 'x', webUrl: 'javascript:alert(1)' }));
    ui(<DetailPanel model={model} selection="block:a" readLines={read} {...actions()} />);
    await act(async () => undefined);
    expect(screen.queryByRole('link')).toBeNull();
  });

  it('starts a path from a symbol, and offers to finish it on another', () => {
    const onStartPath = vi.fn();
    const onPathTo = vi.fn();
    ui(<DetailPanel model={model} selection="block:a" onStartPath={onStartPath} onPathTo={onPathTo} {...actions()} />);
    fireEvent.click(screen.getByRole('button', { name: en.graph.path.start }));
    expect(onStartPath).toHaveBeenCalledWith('block:a');
    cleanup();
    ui(<DetailPanel model={model} selection="block:b" pathFrom="block:a" onStartPath={onStartPath} onPathTo={onPathTo} {...actions()} />);
    fireEvent.click(screen.getByRole('button', { name: en.graph.path.toHere }));
    expect(onPathTo).toHaveBeenCalledWith('block:b');
  });
});

describe('search ranking', () => {
  it('puts the name typed exactly first, then types, then what runs, then fields', () => {
    const hit = (qualified_name: string, kind: string) => ({ file_path: 'f.ts', qualified_name, kind });
    const ranked = rankHits(
      [hit('field:ITemplateData.disposable', 'field'), hit('method:Store.dispose', 'method'), hit('class:Disposable', 'class'), hit('field:X.Disposable', 'field')],
      'Disposable',
    );
    expect(ranked.map((h) => h.qualified_name)).toEqual(['class:Disposable', 'field:X.Disposable', 'method:Store.dispose', 'field:ITemplateData.disposable']);
  });
});
