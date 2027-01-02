import { describe, expect, it, vi } from 'vitest';
import { capModel, diffModel, headId, moreId, type EngineLabels } from '../engine/model-diff';
import { buildStyle, createCytoscapeEngine } from '../engine/cytoscape-engine';
import type { EngineHandlers } from '../engine/types';
import { qualityFor } from '../engine/tiers';
import { emptyModel, mergeExpand, removeNodes, type GroupSpec } from '../model/graph-model';
import { groupKey } from '../model/group-placement';
import { COLUMN_PX, ROW_PX } from '../model/placement';
import type { ExpandRequest, ExpandResponse } from '../types';

const OUT_CALLS: GroupSpec = { side: 'out', family: 'calls' };
const answer = (over: Partial<ExpandResponse> = {}): ExpandResponse => ({
  nodes: [
    { id: 'block:main', label: 'main', kind: 'function' },
    { id: 'block:lib', label: 'lib', kind: 'class' },
  ],
  edges: [
    { id: 'e:1', from: 'block:main', to: 'block:lib', type: 'CALLS', confidence: 'INFERRED' },
  ],
  anchors: [{ id: 'block:main', total: 1 }],
  page: { truncated: false, incomplete: false },
  graphStatus: 'ready',
  ...over,
});
const req = (cursor?: string): ExpandRequest => ({ source: 'code', nodeIds: ['block:main'], ...(cursor ? { cursor } : {}) });
const built = () => mergeExpand(emptyModel(), req(), answer(), OUT_CALLS);
const KEY = groupKey('block:main', 'out', 'calls');
const nodeIds = (diff: ReturnType<typeof diffModel>) => diff.addNodes.map((n) => n.data.id as string).filter((id) => id.startsWith('block:'));

const canvas = qualityFor({ hasWebgl2: false, renderer: '', devicePixelRatio: 1, reducedMotion: false }, 'canvas', 0);
const handlers = (over: Partial<EngineHandlers> = {}): EngineHandlers => ({
  onSelect: () => undefined, onExpand: () => undefined, onHover: () => undefined, onFrame: () => undefined,
  onHoverEdge: () => undefined, onSelectEdge: () => undefined, onShowMore: () => undefined,
  ...over,
});

describe('diffModel', () => {
  it('adds everything the first time, with positions from the grid and a heading for the group', () => {
    const diff = diffModel(null, built());
    expect(nodeIds(diff).sort()).toEqual(['block:lib', 'block:main']);
    expect(diff.addNodes.find((n) => n.data.id === headId(KEY))?.data).toMatchObject({ decoration: 'head', family: 'calls' });
    expect(diff.addEdges).toHaveLength(1);
    expect(diff.addEdges[0].data).toMatchObject({ source: 'block:main', target: 'block:lib', inferred: 1, family: 'calls', verb: 'calls' });
    expect(diff.addNodes.every((n) => Number.isFinite(n.position?.x) && Number.isFinite(n.position?.y))).toBe(true);
  });

  it('writes the page\'s words for headings, "more" rows and link verbs', () => {
    const labels: EngineLabels = { head: (g) => `H ${g.total}${g.exact ? '' : '+'}`, more: () => 'More', verb: () => 'ruft auf' };
    const cut = mergeExpand(emptyModel(), req(), answer({ anchors: [{ id: 'block:main', total: 11 }], page: { truncated: true, incomplete: false, nextCursor: 'c' } }), OUT_CALLS);
    const diff = diffModel(null, cut, labels);
    expect(diff.addNodes.find((n) => n.data.id === headId(KEY))?.data.label).toBe('H 11+');
    expect(diff.addNodes.find((n) => n.data.id === moreId(KEY))?.data).toMatchObject({ label: 'More', decoration: 'more', group: KEY });
    expect(diff.addEdges[0].data.verb).toBe('ruft auf');
  });

  it('adds only what is new, so nodes already drawn are not touched', () => {
    const first = built();
    const second = mergeExpand(first, req(), answer({
      nodes: [{ id: 'block:main', label: 'main', kind: 'function' }, { id: 'block:new', label: 'new' }],
      edges: [{ id: 'e:2', from: 'block:main', to: 'block:new', type: 'CALLS' }],
    }), OUT_CALLS);
    const diff = diffModel(first, second);
    expect(nodeIds(diff)).toEqual(['block:new']);
    expect(diff.addEdges.map((e) => e.data.id)).toEqual(['e:2']);
    expect(diff.removeIds).toEqual([]);
  });

  it('moves what a growing group pushed down, within the same view', () => {
    const page = (ids: string[], cursor?: string) =>
      answer({
        nodes: [{ id: 'block:main', label: 'main' }, ...ids.map((id) => ({ id, label: id }))],
        edges: ids.map((id) => ({ id: `e:${id}`, from: 'block:main', to: id, type: 'CALLS' })),
        page: cursor ? { truncated: true, incomplete: false, nextCursor: cursor } : { truncated: false, incomplete: false },
      });
    const first = mergeExpand(emptyModel(), req(), page(['block:a', 'block:b'], 'c'), OUT_CALLS);
    const second = mergeExpand(first, req('c'), page(['block:c', 'block:d', 'block:e']), OUT_CALLS);
    const diff = diffModel(first, second);
    // The group was re-centred around its anchor: what it had shifts up, and the finished group loses its "more" row.
    expect(diff.moveNodes.map((m) => m.id)).toEqual(expect.arrayContaining(['block:a', 'block:b', headId(KEY)]));
    expect(diff.removeIds).toContain(moreId(KEY));
  });

  it('removes a revoked node, its edges, and the heading of a group it leaves empty', () => {
    const first = built();
    const diff = diffModel(first, removeNodes(first, ['block:lib']));
    const [heading, ...rest] = diff.removeIds.filter((id) => !['block:lib', 'e:1'].includes(id));
    expect(diff.removeIds).toEqual(expect.arrayContaining(['block:lib', 'e:1']));
    expect(rest).toEqual([]);
    expect(heading).toMatch(/head/);
  });

  it('updates a node whose record arrived fuller', () => {
    const first = built();
    const second = mergeExpand(first, req(), answer({
      nodes: [{ id: 'block:main', label: 'main_renamed', kind: 'function' }, { id: 'block:lib', label: 'lib', kind: 'class' }],
    }), OUT_CALLS);
    expect(diffModel(first, second).updateNodes).toEqual([
      { id: 'block:main', data: expect.objectContaining({ label: 'main_renamed' }) },
    ]);
  });

  it('draws inferred links dashed, inheritance with a hollow arrow, and each family in its own colour', () => {
    const style = JSON.stringify(buildStyle());
    expect(style).toContain('edge[inferred = 1]');
    expect(style).toContain('dashed');
    expect(style).toContain('edge[family = \\"types\\"]');
    expect(style).toContain('hollow');
    for (const family of ['calls', 'types', 'binds', 'imports', 'members']) expect(style).toContain(`edge[family = \\"${family}\\"]`);
  });
});

describe('cytoscape engine (headless)', () => {
  it('draws the model, applies a revocation, and tears down', async () => {
    const engine = createCytoscapeEngine({ headless: true });
    await engine.mount(document.createElement('div'), canvas, handlers());
    const model = built();
    engine.setModel(model);
    engine.setModel(removeNodes(model, ['block:lib']));
    engine.select('block:main');
    engine.reveal('block:main');
    engine.reveal();
    engine.destroy();
  });

  it('says which link was clicked, asks for a group\'s next page from its "more" row, and ignores a heading', async () => {
    let cy!: import('cytoscape').Core;
    const onSelectEdge = vi.fn();
    const onShowMore = vi.fn();
    const onSelect = vi.fn();
    const engine = createCytoscapeEngine({ headless: true, expose: (c) => (cy = c) });
    await engine.mount(document.createElement('div'), canvas, handlers({ onSelectEdge, onShowMore, onSelect }));
    engine.setModel(mergeExpand(emptyModel(), req(), answer({ page: { truncated: true, incomplete: false, nextCursor: 'c' } }), OUT_CALLS));
    cy.getElementById('e:1').emit('tap');
    cy.getElementById(moreId(KEY)).emit('tap');
    cy.getElementById(headId(KEY)).emit('tap');
    expect(onSelectEdge).toHaveBeenCalledWith('e:1');
    expect(onShowMore).toHaveBeenCalledWith(KEY);
    expect(onSelect).not.toHaveBeenCalled();
    engine.selectEdge('e:1');
    expect(cy.getElementById('e:1').selected()).toBe(true);
    engine.select('block:main');
    expect(cy.getElementById('e:1').selected()).toBe(true);
    engine.destroy();
  });
});

describe('capModel and the table page', () => {
  const many = (n: number) =>
    mergeExpand(
      emptyModel(),
      { source: 'code', nodeIds: ['block:n0'] },
      {
        nodes: Array.from({ length: n }, (_, i) => ({ id: `block:n${i}`, label: `n${i}` })),
        edges: Array.from({ length: n - 1 }, (_, i) => ({ id: `e:${i}`, from: 'block:n0', to: `block:n${i + 1}`, type: 'CALLS' })),
        anchors: [{ id: 'block:n0', total: n - 1 }],
        page: { truncated: false, incomplete: false },
        graphStatus: 'ready',
      },
      OUT_CALLS,
    );

  it('keeps the first nodes that arrived and the edges between them', () => {
    const capped = capModel(many(10), 4);
    expect(Object.keys(capped.nodes)).toEqual(['block:n0', 'block:n1', 'block:n2', 'block:n3']);
    expect(Object.keys(capped.edges)).toHaveLength(3);
  });

  it('leaves a model under the cap as it was, and draws nothing new when the cap holds', () => {
    const model = many(5);
    expect(capModel(model, 100)).toBe(model);
    const grown = mergeExpand(model, { source: 'code', nodeIds: ['block:n0'] }, {
      nodes: [{ id: 'block:n0' }, { id: 'block:x1' }],
      edges: [{ id: 'e:x', from: 'block:n0', to: 'block:x1', type: 'CALLS' }],
      anchors: [], page: { truncated: false, incomplete: false }, graphStatus: 'ready',
    }, OUT_CALLS);
    // At a cap of 5, the sixth node is in the model (and the table) but not in the picture.
    const diff = diffModel(capModel(model, 5), capModel(grown, 5));
    expect(nodeIds(diff)).toEqual([]);
    expect(diff.addEdges).toEqual([]);
  });
});

describe('a new view is laid out afresh', () => {
  const moved = (base: ReturnType<typeof built>, view: number, positions: ReturnType<typeof built>['positions']) => ({ ...base, view, positions });

  it('moves a node that was already drawn to its cell in the new view, and only then', () => {
    const before = built();
    const shifted = Object.fromEntries(Object.entries(before.positions).map(([id, c]) => [id, { c: c.c + 3, r: c.r + 2 }]));
    const newView = diffModel(before, moved(before, before.view + 1, shifted));
    expect(newView.moveNodes.map((m) => m.id).filter((id) => id.startsWith('block:')).sort()).toEqual(['block:lib', 'block:main']);
    expect(newView.addNodes).toEqual([]);
    const sameCells = diffModel(before, moved(before, before.view, before.positions));
    expect(sameCells.moveNodes).toEqual([]);
  });

  it('puts the survivor of a new view on the new grid in the drawing too', async () => {
    let cy!: import('cytoscape').Core;
    const engine = createCytoscapeEngine({ headless: true, expose: (c) => (cy = c) });
    await engine.mount(document.createElement('div'), canvas, handlers());
    const before = built();
    engine.setModel(before);
    const shifted = Object.fromEntries(Object.entries(before.positions).map(([id, c]) => [id, { c: c.c + 3, r: c.r + 2 }]));
    engine.setModel(moved(before, before.view + 1, shifted));
    const cell = shifted['block:main'];
    expect(cy.getElementById('block:main').position()).toEqual({ x: cell.c * COLUMN_PX, y: cell.r * ROW_PX });
    engine.destroy();
  });
});

describe('the engine on its own', () => {
  type Rule = { selector: string; style: Record<string, unknown> };

  it('draws the focus ring in the theme colour, so it shows on a dark page too', () => {
    const focus = (buildStyle({ text: '#ededed', background: '#111111', dark: true }) as unknown as Rule[]).find((r) => r.selector === 'node.focus');
    expect(focus?.style['border-color']).toBe('#ededed');
  });

  it('uses the dark theme\'s line colours on a dark page', () => {
    const dark = JSON.stringify(buildStyle({ text: '#ededed', background: '#111111', dark: true }));
    expect(dark).toContain('#a89bff');
    expect(dark).not.toContain('#6550b9');
  });

  it('builds nothing when destroy() ran while the library was still loading', async () => {
    let created = 0;
    const engine = createCytoscapeEngine({ headless: true, expose: () => { created += 1; } });
    const mounting = engine.mount(document.createElement('div'), canvas, handlers());
    engine.destroy(); // before the import resolves, as a replayed effect or a quick toggle does
    await mounting;
    expect(created).toBe(0);
  });

  it('turns fits and centring into jumps for reduced motion, and animates them otherwise', async () => {
    const run = async (reducedMotion: boolean) => {
      let cy!: import('cytoscape').Core;
      const engine = createCytoscapeEngine({ headless: true, expose: (c) => (cy = c) });
      await engine.mount(document.createElement('div'), qualityFor({ hasWebgl2: true, renderer: 'GPU', devicePixelRatio: 1, reducedMotion }, 'gpu', 0), handlers());
      engine.setModel(built());
      const spy = vi.spyOn(cy, 'animate');
      engine.reveal('block:main');
      const duration = (spy.mock.calls[0][0] as { duration: number }).duration;
      engine.destroy();
      return duration;
    };
    expect(await run(true)).toBe(0);
    expect(await run(false)).toBeGreaterThan(0);
  });
});
