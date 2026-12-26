import { describe, expect, it, vi } from 'vitest';
import type { DataExplorerApiType } from '../api';
import { ExplorerController, GROUP_AT, noteFields, splitId } from '../controller';
import { addPage, groupId, MAX_NODES } from '../engine/model';
import type { EdgeCount, ExplorerNode, ExplorerSession, GraphPage } from '../types';

const SESSION: ExplorerSession = { token: 't', expiresAt: Date.now() + 60_000, sessionId: 's', reason: 'debugging' };

const node = (collection: string, key: string): ExplorerNode =>
  ({ id: `${collection}/${key}`, collection, key, label: key, props: { name: key }, missing: false });

function fakeApi(over: Partial<DataExplorerApiType> = {}): DataExplorerApiType {
  const users = Array.from({ length: 250 }, (_, i) => node('users', `u${String(i).padStart(3, '0')}`));
  const permissionPage = (cursor?: string, limit = 100): GraphPage => {
    const start = cursor ? Number(cursor) : 0;
    const slice = users.slice(start, start + limit);
    return {
      nodes: slice,
      edges: slice.map((u) => ({ id: `p:${u.id}`, collection: 'permission', from: u.id, to: 'records/r1', props: {} })),
      nextCursor: start + limit < users.length ? String(start + limit) : null,
    };
  };
  return {
    status: vi.fn(),
    startSession: vi.fn(),
    schema: vi.fn(async () => ({ nodeCollections: [{ name: 'users', count: 250, capped: false }], edgeCollections: [] })),
    search: vi.fn(async (_s, body) => {
      const hits = users.filter((u) => !body.filter || u.key.includes(body.filter.value));
      const start = body.cursor ? Number(body.cursor) : 0;
      const limit = body.limit ?? 100;
      return { nodes: hits.slice(start, start + limit), edges: [], nextCursor: start + limit < hits.length ? String(start + limit) : null };
    }),
    node: vi.fn(async (_s, collection, key) => {
      if (collection === 'records' && key === 'r1') {
        return {
          node: node('records', 'r1'),
          edgeCounts: [
            { edgeCollection: 'permission', direction: 'in', count: 250, capped: false },
            { edgeCollection: 'isOfType', direction: 'out', count: 1, capped: false },
          ] as EdgeCount[],
        };
      }
      return { node: node(collection, key), edgeCounts: [] };
    }),
    expand: vi.fn(async (_s, body) => {
      if (body.edgeCollection === 'permission') return permissionPage(body.cursor, body.limit);
      return {
        nodes: [{ ...node('files', 'f1'), missing: true, props: null }],
        edges: [{ id: 'iot', collection: 'isOfType', from: 'records/r1', to: 'files/f1', props: {} }],
        nextCursor: null,
      };
    }),
    ...over,
  } as DataExplorerApiType;
}

function make(api = fakeApi()) {
  const c = new ExplorerController(api);
  c.setSession(SESSION);
  return { c, api };
}

describe('ExplorerController', () => {
  it('reads nothing without a session', async () => {
    const api = fakeApi();
    const c = new ExplorerController(api);
    await c.loadSchema();
    await c.search('users');
    expect(api.schema).not.toHaveBeenCalled();
    expect(api.search).not.toHaveBeenCalled();
    expect(c.getSnapshot().counts.nodes).toBe(0);
  });

  it('adds search pages to the view and continues from the cursor', async () => {
    const { c } = make();
    await c.search('users', undefined, 100);
    expect(c.getSnapshot().counts.nodes).toBe(100);
    expect(c.getSnapshot().search?.cursor).toBe('100');
    await c.searchMore(500);
    expect(c.getSnapshot().counts.nodes).toBe(250);
    expect(c.getSnapshot().search?.cursor).toBeNull();
  });

  it('draws a small edge set at once and turns a large one into a group it pages through', async () => {
    const { c } = make();
    await c.open('records', 'r1');
    await c.expand('records/r1');
    const gid = groupId('records/r1', 'permission', 'in');
    const snap = c.getSnapshot();
    expect(c.graph.hasNode('files/f1')).toBe(true);
    expect(c.graph.getNodeAttribute('files/f1', 'missing')).toBe(true);
    expect(snap.groups[gid]).toMatchObject({ total: 250, loaded: 0 });
    expect(c.graph.hasNode(gid)).toBe(true);
    expect(snap.counts.nodes).toBe(2);

    await c.expandGroup(gid);
    expect(c.getSnapshot().groups[gid]).toMatchObject({ loaded: 100, cursor: '100' });
    expect(c.graph.getNodeAttribute(gid, 'label')).toContain('+150');
    await c.expandGroup(gid);
    await c.expandGroup(gid);
    expect(c.graph.hasNode(gid)).toBe(false);                 // all loaded: the group goes
    expect(c.getSnapshot().groups[gid]).toBeUndefined();
    expect(c.getSnapshot().counts.nodes).toBe(252);
  });

  it('reads every edge collection of an expansion at once and draws them as one change', async () => {
    let inFlight = 0;
    let most = 0;
    const api = fakeApi({
      node: vi.fn(async () => ({
        node: node('records', 'r2'),
        edgeCounts: [
          { edgeCollection: 'a', direction: 'out', count: 1, capped: false },
          { edgeCollection: 'b', direction: 'out', count: 1, capped: false },
          { edgeCollection: 'c', direction: 'in', count: 1, capped: false },
        ] as EdgeCount[],
      })),
      expand: vi.fn(async (_s, body) => {
        inFlight += 1;
        most = Math.max(most, inFlight);
        await new Promise((r) => setTimeout(r, 5));
        inFlight -= 1;
        // `shared` is reached through two edge collections: it must be added once.
        return { nodes: [node('x', body.edgeCollection), node('x', 'shared')], edges: [
          { id: `e-${body.edgeCollection}`, collection: body.edgeCollection, from: 'records/r2', to: `x/${body.edgeCollection}`, props: {} },
          { id: `s-${body.edgeCollection}`, collection: body.edgeCollection, from: 'records/r2', to: 'x/shared', props: {} },
        ], nextCursor: null };
      }),
    });
    const { c } = make(api);
    await c.open('records', 'r2');
    const before = c.getSnapshot().version;
    await c.expand('records/r2');
    expect(most).toBe(3);                                      // all three read together
    expect(c.getSnapshot().version).toBe(before + 1);           // and drawn in one change
    expect(c.getSnapshot().counts).toMatchObject({ nodes: 5, edges: 6 });
    expect(c.lastAdded).toHaveLength(4);
  });

  it(`expands up to ${GROUP_AT} neighbours without a group`, async () => {
    const { c, api } = make();
    await c.open('records', 'r1');
    await c.expandEdge('records/r1', { edgeCollection: 'permission', direction: 'in', count: GROUP_AT, capped: false });
    expect(api.expand).toHaveBeenCalledWith(SESSION, expect.objectContaining({ limit: GROUP_AT, edgeCollection: 'permission' }));
    expect(Object.keys(c.getSnapshot().groups)).toHaveLength(0);
  });

  it('keeps a failure and never reads it as empty; a lost session asks for a new one', async () => {
    const lost = vi.fn();
    const { c } = make(fakeApi({ schema: vi.fn(async () => { throw { statusCode: 412 }; }) }));
    c.onSessionLost = lost;
    await c.loadSchema();
    expect(c.getSnapshot().failure).toBe('session');
    expect(c.getSnapshot().schema).toBeNull();
    expect(lost).toHaveBeenCalled();
  });

  it('a second double click collapses what the expansion brought, its group pages too', async () => {
    const { c } = make();
    await c.open('records', 'r1');
    await c.toggle('records/r1');
    const gid = groupId('records/r1', 'permission', 'in');
    await c.expandGroup(gid);
    expect(c.getSnapshot().counts.nodes).toBe(102);
    await c.toggle('records/r1');
    expect(c.graph.order).toBe(1);                           // only r1 is left
    expect(c.getSnapshot().groups).toEqual({});
    await c.toggle('records/r1');                            // and a third expands again
    expect(c.graph.hasNode('files/f1')).toBe(true);
  });

  it('collapsing keeps what was in view before and what links elsewhere', async () => {
    const { c } = make();
    await c.search('users', undefined, 10);                  // u000..u009 were there first
    await c.open('records', 'r1');
    await c.expand('records/r1');
    await c.expandGroup(groupId('records/r1', 'permission', 'in'));
    addPage(c.graph, [node('teams', 't1')], [{ id: 'm', collection: 'member', from: 'users/u050', to: 'teams/t1', props: {} }]);
    c.collapse('records/r1');
    expect(c.graph.hasNode('users/u000')).toBe(true);
    expect(c.graph.hasNode('users/u050')).toBe(true);        // also a member of t1
    expect(c.graph.hasNode('users/u051')).toBe(false);
    expect(c.graph.hasNode('files/f1')).toBe(false);
    expect(c.getSnapshot().counts.nodes).toBe(13);           // r1, t1, u050 and the ten searched
  });

  it('hides nodes and the groups left without an anchor', async () => {
    const { c } = make();
    await c.open('records', 'r1');
    await c.expand('records/r1');
    c.hide(['records/r1']);
    expect(c.getSnapshot().groups).toEqual({});
    expect(c.graph.order).toBe(1);                           // files/f1 stays, the group went with its anchor
    expect(c.getSnapshot().selected).toBeNull();
  });

  it('selects an edge with its stored properties, and selecting a node clears it', async () => {
    const { c } = make();
    await c.open('records', 'r1');
    await c.expand('records/r1');
    c.selectEdge('iot');
    expect(c.getSnapshot()).toMatchObject({ selectedEdge: 'iot', selected: null });
    expect(c.edgeInfo('iot')).toMatchObject({ collection: 'isOfType', from: 'records/r1', to: 'files/f1', fromLabel: 'r1', props: {} });
    await c.select('records/r1');
    expect(c.getSnapshot().selectedEdge).toBeNull();
    c.selectEdge('no-such-edge');
    expect(c.getSnapshot().selectedEdge).toBeNull();
    expect(c.edgeInfo(null)).toBeNull();
  });

  it('opening a node drops a selected edge', async () => {
    const { c } = make();
    await c.open('records', 'r1');
    await c.expand('records/r1');
    c.selectEdge('iot');
    await c.open('users', 'u001');
    expect(c.getSnapshot()).toMatchObject({ selected: 'users/u001', selectedEdge: null });
  });

  it('a read still out when the view is cleared adds nothing', async () => {
    let release!: () => void;
    const gate = new Promise<void>((r) => { release = r; });
    const base = fakeApi();
    const { c } = make(fakeApi({ search: vi.fn(async (s, b) => { await gate; return base.search(s, b); }) }));
    const pending = c.search('users');
    c.clear();
    release();
    expect(await pending).toEqual([]);
    expect(c.getSnapshot()).toMatchObject({ counts: { nodes: 0, edges: 0, groups: 0 }, search: null, busy: 0 });
  });

  it('an expansion cleared between its batches brings nothing back', async () => {
    const many = Array.from({ length: 7 }, (_, i) => ({ edgeCollection: `e${i}`, direction: 'out', count: 1, capped: false })) as EdgeCount[];
    let release!: () => void;
    const gate = new Promise<void>((r) => { release = r; });
    const expand = vi.fn(async (_s: unknown, body: { edgeCollection: string }) => {
      if (body.edgeCollection === 'e0') await gate;
      return { nodes: [node('files', body.edgeCollection)], edges: [], nextCursor: null };
    });
    const { c } = make(fakeApi({ node: vi.fn(async (_s, collection, key) => ({ node: node(collection, key), edgeCounts: many })), expand }));
    const pending = c.expand('users/u001');
    await vi.waitFor(() => expect(expand).toHaveBeenCalledTimes(6));
    c.clear();
    release();
    await pending;
    expect(expand).toHaveBeenCalledTimes(6);                  // the seventh read is never sent
    expect(c.getSnapshot().counts).toEqual({ nodes: 0, edges: 0, groups: 0 });
  });

  it('a failed batch of an expansion stays shown after later batches succeed', async () => {
    const many = Array.from({ length: 7 }, (_, i) => ({ edgeCollection: `e${i}`, direction: 'out', count: 1, capped: false })) as EdgeCount[];
    const { c } = make(fakeApi({
      node: vi.fn(async (_s, collection, key) => ({ node: node(collection, key), edgeCounts: many })),
      expand: vi.fn(async (_s, body) => {
        if (body.edgeCollection === 'e0') throw { statusCode: 503 };
        return { nodes: [], edges: [], nextCursor: null };
      }),
    }));
    await c.expand('users/u001');
    expect(c.getSnapshot().failure).toBe('unavailable');
  });

  it('keeps the edges to the expanded node when the view is nearly full', async () => {
    const { c } = make();
    await c.open('records', 'r1');
    addPage(c.graph, Array.from({ length: MAX_NODES - 2 }, (_, i) => node('pad', String(i))), []);   // room for one more
    await c.expandEdge('records/r1', { edgeCollection: 'permission', direction: 'in', count: 5, capped: false });
    expect(c.graph.order).toBe(MAX_NODES);
    expect(c.graph.size).toBe(1);                            // the admitted neighbour keeps its edge to records/r1
  });

  it('clear empties the view', async () => {
    const { c } = make();
    await c.search('users');
    c.clear();
    expect(c.getSnapshot().counts).toEqual({ nodes: 0, edges: 0, groups: 0 });
    expect(c.getSnapshot().search).toBeNull();
  });
});

describe('noteFields', () => {
  it('keeps plain top-level fields per collection, never masked or nested ones', () => {
    const a: ExplorerNode = { ...node('people', 'p1'), props: { name: 'Ada', level: 2, active: true, apiToken: '[redacted]', profile: { x: 1 }, 'bad-name': 'x' } };
    const b: ExplorerNode = { ...node('people', 'p2'), props: { email: 'b@example.com' } };
    const seen = noteFields({}, [a, b, { ...node('teams', 't1'), props: null }]);
    expect(seen).toEqual({ people: ['active', 'email', 'level', 'name'] });
    expect(noteFields(seen, [b])).toBe(seen);                 // nothing new: the same object, no re-render
  });

  it('never offers a secret-named field, even an empty one the server leaves unmasked', () => {
    const n: ExplorerNode = { ...node('people', 'p1'), props: { name: 'Ada', apiToken: '', clientSecret: '', note: '' } };
    expect(noteFields({}, [n])).toEqual({ people: ['name', 'note'] });
  });
});

describe('splitId', () => {
  it('keeps slashes in the key', () => {
    expect(splitId('records/a/b')).toEqual(['records', 'a/b']);
    expect(splitId('plain')).toEqual(['', 'plain']);
  });
});
