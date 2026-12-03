import { afterEach, describe, expect, it } from 'vitest';
import { classifyFailure } from '../api';
import { addPage, counts, createGraph, findInView, groupId, placeAround, placeRing, RING, upsertGroup } from '../engine/model';
import { colourFor, PALETTE } from '../engine/palette';
import { clearHistory, loadHistory, pushHistory } from '../history';
import type { ExplorerNode } from '../types';

const n = (c: string, k: string, missing = false): ExplorerNode => ({ id: `${c}/${k}`, collection: c, key: k, label: k, props: {}, missing });

describe('graph model', () => {
  it('adds only new nodes, keeps edges whose ends are in view, and makes a missing node real later', () => {
    const g = createGraph();
    expect(addPage(g, [n('a', '1'), n('b', '2', true)], [{ id: 'e1', collection: 'x', from: 'a/1', to: 'b/2', props: {} }])).toEqual(['a/1', 'b/2']);
    expect(addPage(g, [n('a', '1'), n('b', '2')], [{ id: 'e2', collection: 'x', from: 'a/1', to: 'zz/9', props: {} }])).toEqual([]);
    expect(g.order).toBe(2);
    expect(g.size).toBe(1);
    expect(g.getNodeAttribute('b/2', 'missing')).toBe(false);
  });

  it('grows new neighbours out of their anchor', () => {
    const g = createGraph();
    addPage(g, [n('a', 'hub')], []);
    g.mergeNodeAttributes('a/hub', { x: 1000, y: 1000 });
    addPage(g, [n('b', '1'), n('b', '2')], [], 'a/hub');
    const p = g.getNodeAttributes('b/1');
    expect(Math.hypot(p.x - 1000, p.y - 1000)).toBeLessThan(200);
  });

  it('puts a few neighbours on one ring, fanned away from the node they were reached from', () => {
    const g = createGraph();
    addPage(g, [n('a', 'hub'), n('a', 'parent')], []);
    g.mergeNodeAttributes('a/hub', { x: 0, y: 0 });
    g.mergeNodeAttributes('a/parent', { x: -RING, y: 0 });
    g.addEdge('a/parent', 'a/hub');
    addPage(g, [n('b', '1'), n('b', '2'), n('b', '3')], [], 'a/hub');
    for (const id of ['b/1', 'b/2', 'b/3']) {
      const p = g.getNodeAttributes(id);
      expect(Math.hypot(p.x, p.y)).toBeCloseTo(RING);
      expect(p.x).toBeGreaterThan(0);                        // on the far side from the parent
    }
    const [p1, p2] = ['b/1', 'b/2'].map((id) => g.getNodeAttributes(id));
    expect(Math.hypot(p1.x - p2.x, p1.y - p2.y)).toBeGreaterThan(10);
  });

  it('fills rings outwards when there are many neighbours', () => {
    const first = Array.from({ length: 40 }, (_, i) => placeRing(0, 0, i, 40, null)).map((p) => Math.round(Math.hypot(p.x, p.y)));
    expect(first[0]).toBe(RING);
    expect(Math.max(...first)).toBeGreaterThan(RING);
  });

  it('finds nodes and edges in view by caption, id, collection or property, ignoring case and groups', () => {
    const g = createGraph();
    addPage(
      g,
      [
        { ...n('people', 'p1'), label: 'Ada Lovelace', props: { email: 'ada@example.com' } },
        { ...n('teams', 't1'), label: 'Analytics' },
      ],
      [{ id: 'm1', collection: 'memberOf', from: 'people/p1', to: 'teams/t1', props: { role: 'Lead' } }],
    );
    upsertGroup(g, { id: groupId('teams/t1', 'memberOf', 'in'), anchor: 'teams/t1', edgeCollection: 'memberOf', direction: 'in', total: 900, loaded: 1, capped: false, cursor: 'x' });
    expect(findInView(g, 'LOVELACE')).toEqual({ nodes: ['people/p1'], edges: [] });
    expect(findInView(g, 'example.com').nodes).toEqual(['people/p1']);   // a property value
    expect(findInView(g, 'teams/').nodes).toEqual(['teams/t1']);         // the id
    expect(findInView(g, 'memberof')).toEqual({ nodes: [], edges: ['m1'] }); // the edge type, never the group
    expect(findInView(g, 'lead').edges).toEqual(['m1']);                 // an edge property
    expect(findInView(g, '   ')).toEqual({ nodes: [], edges: [] });
  });

  it('places points deterministically and apart', () => {
    const a = placeAround(0, 0, 0, 50);
    const b = placeAround(0, 0, 1, 50);
    expect(placeAround(0, 0, 0, 50)).toEqual(a);
    expect(Math.hypot(a.x - b.x, a.y - b.y)).toBeGreaterThan(10);
  });

  it('counts groups apart from nodes', () => {
    const g = createGraph();
    addPage(g, [n('r', '1')], []);
    upsertGroup(g, { id: groupId('r/1', 'permission', 'in'), anchor: 'r/1', edgeCollection: 'permission', direction: 'in', total: 900, loaded: 0, capped: false, cursor: null });
    expect(counts(g)).toEqual({ nodes: 1, edges: 0, groups: 1 });
  });

  it('gives a collection the same colour every time, from the palette', () => {
    expect(colourFor('users')).toBe(colourFor('users'));
    expect(PALETTE).toContain(colourFor('records'));
  });
});

describe('classifyFailure', () => {
  it.each([
    [412, 'session'], [401, 'refused'], [403, 'refused'], [404, 'notFound'], [422, 'tooSlow'], [429, 'rateLimited'],
    [400, 'invalid'], [503, 'unavailable'], [500, 'unavailable'], [undefined, 'unavailable'],
  ])('%s is %s', (status, kind) => {
    expect(classifyFailure({ statusCode: status })).toBe(kind);
  });
});

describe('history', () => {
  afterEach(() => clearHistory());
  it('keeps the latest first, without duplicates, per tab', () => {
    pushHistory({ collection: 'users' });
    pushHistory({ collection: 'records', filter: { field: 'id', op: 'eq', value: 'r1' } });
    pushHistory({ collection: 'users' });
    expect(loadHistory().map((h) => h.collection)).toEqual(['users', 'records']);
    expect(window.localStorage.getItem('pipeshub.dataExplorer.history')).toBeNull();
  });
});
