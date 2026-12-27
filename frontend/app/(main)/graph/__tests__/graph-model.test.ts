import { describe, expect, it } from 'vitest';
import { applyVisible, emptyModel, mergeExpand, nodeCount, removeNodes, type GroupSpec } from '../model/graph-model';
import { groupKey } from '../model/group-placement';
import { cellKey } from '../model/placement';
import type { ExpandRequest, ExpandResponse, GraphEdge, GraphNode } from '../types';

const node = (id: string, kind?: string, file?: string): GraphNode => ({ id: `block:${id}`, label: id, ...(kind ? { kind } : {}), ...(file ? { file } : {}) });
const edge = (from: string, to: string, type = 'CALLS'): GraphEdge => ({
  id: `e:${from}-${to}-${type}`,
  from: `block:${from}`,
  to: `block:${to}`,
  type,
});

function response(over: Partial<ExpandResponse> & Pick<ExpandResponse, 'nodes' | 'edges'>): ExpandResponse {
  return {
    anchors: [],
    page: { truncated: false, incomplete: false },
    graphStatus: 'ready',
    ...over,
  };
}

const request = (...ids: string[]): ExpandRequest => ({ source: 'code', nodeIds: ids.map((i) => `block:${i}`) });
const IN_CALLS: GroupSpec = { side: 'in', family: 'calls' };
const OUT_CALLS: GroupSpec = { side: 'out', family: 'calls' };
const IN_TYPES: GroupSpec = { side: 'in', family: 'types' };

describe('mergeExpand into groups', () => {
  it('puts what points at the centre in a group on its left and what it points at on its right', () => {
    let model = mergeExpand(
      emptyModel(),
      request('main'),
      response({ nodes: [node('main'), node('caller')], edges: [edge('caller', 'main')], anchors: [{ id: 'block:main', total: 1 }] }),
      IN_CALLS,
    );
    model = mergeExpand(
      model,
      request('main'),
      response({ nodes: [node('main'), node('callee')], edges: [edge('main', 'callee')], anchors: [{ id: 'block:main', total: 1 }] }),
      OUT_CALLS,
    );
    const at = (id: string) => model.positions[`block:${id}`];
    expect(model.centre).toBe('block:main');
    expect(nodeCount(model)).toBe(3);
    expect(at('caller').c).toBeLessThan(at('main').c);
    expect(at('callee').c).toBeGreaterThan(at('main').c);
    expect(model.groups[groupKey('block:main', 'in', 'calls')]).toMatchObject({ members: ['block:caller'], total: 1, exact: true });
    expect(model.groups[groupKey('block:main', 'out', 'calls')].members).toEqual(['block:callee']);
  });

  it('stacks the groups of one side in one column, each under its own heading, without overlaps', () => {
    let model = mergeExpand(
      emptyModel(),
      request('main'),
      response({ nodes: [node('main'), node('a'), node('b')], edges: [edge('a', 'main'), edge('b', 'main')] }),
      IN_CALLS,
    );
    model = mergeExpand(
      model,
      request('main'),
      response({ nodes: [node('main'), node('sub')], edges: [edge('sub', 'main', 'INHERITS')] }),
      IN_TYPES,
    );
    const calls = model.groups[groupKey('block:main', 'in', 'calls')];
    const types = model.groups[groupKey('block:main', 'in', 'types')];
    expect(calls.head!.c).toBe(types.head!.c);
    // Calls come before inheritance, and every member sits under its own heading.
    expect(calls.head!.r).toBeLessThan(types.head!.r);
    for (const id of calls.members) expect(model.positions[id].r).toBeGreaterThan(calls.head!.r);
    expect(model.positions['block:sub'].r).toBeGreaterThan(types.head!.r);
    const cells = [...Object.values(model.positions), calls.head!, types.head!].map(cellKey);
    expect(new Set(cells).size).toBe(cells.length);
  });

  it('gives the same picture whatever order the groups arrive in', () => {
    const a = response({ nodes: [node('main'), node('x')], edges: [edge('x', 'main')] });
    const b = response({ nodes: [node('main'), node('y')], edges: [edge('y', 'main', 'INHERITS')] });
    const one = mergeExpand(mergeExpand(emptyModel(), request('main'), a, IN_CALLS), request('main'), b, IN_TYPES);
    const two = mergeExpand(mergeExpand(emptyModel(), request('main'), b, IN_TYPES), request('main'), a, IN_CALLS);
    expect(two.positions).toEqual(one.positions);
  });

  it('counts a cut-off group as at least its total, remembers how to continue it, and extends it on the next page', () => {
    const first = mergeExpand(
      emptyModel(),
      request('hub'),
      response({
        nodes: [node('hub'), node('a')],
        edges: [edge('a', 'hub')],
        anchors: [{ id: 'block:hub', total: 11 }],
        page: { truncated: true, incomplete: false, nextCursor: 'cur1' },
      }),
      IN_CALLS,
    );
    const key = groupKey('block:hub', 'in', 'calls');
    expect(first.groups[key]).toMatchObject({ total: 11, exact: false, more: { cursor: 'cur1', anchors: ['block:hub'] } });
    expect(first.groups[key].tail).toBeDefined();
    const done = mergeExpand(
      first,
      { ...request('hub'), cursor: 'cur1' },
      response({ nodes: [node('hub'), node('b')], edges: [edge('b', 'hub')], anchors: [{ id: 'block:hub', total: 2 }] }),
      IN_CALLS,
    );
    expect(done.groups[key].members).toEqual(['block:a', 'block:b']);
    expect(done.groups[key].more).toBeUndefined();
    expect(done.groups[key].tail).toBeUndefined();
    expect(done.groups[key].exact).toBe(true);
  });

  it('makes no group, and no heading, for a side with nothing on it', () => {
    const model = mergeExpand(emptyModel(), request('a'), response({ nodes: [node('a')], edges: [] }), IN_CALLS);
    expect(model.groups).toEqual({});
    expect(model.positions['block:a']).toBeDefined();
  });

  it('drops header and comment placeholders and the links that touch them', () => {
    const model = mergeExpand(
      emptyModel(),
      { source: 'code', nodeIds: ['block:cls'] },
      response({
        nodes: [node('cls', 'class'), node('hdr', 'header', 'a.ts'), node('m', 'method')],
        edges: [edge('cls', 'hdr', 'CONTAINS'), edge('cls', 'm', 'METHOD')],
      }),
      { side: 'out', family: 'members' },
    );
    expect(model.nodes['block:hdr']).toBeUndefined();
    expect(Object.values(model.edges).map((e) => e.to)).toEqual(['block:m']);
  });

  it('puts an expanded neighbour\'s groups one column further out, away from the centre', () => {
    let model = mergeExpand(
      emptyModel(),
      request('main'),
      response({ nodes: [node('main'), node('caller')], edges: [edge('caller', 'main')] }),
      IN_CALLS,
    );
    model = mergeExpand(
      model,
      request('caller'),
      response({ nodes: [node('caller'), node('far')], edges: [edge('far', 'caller')] }),
      IN_CALLS,
    );
    expect(model.positions['block:far'].c).toBeLessThan(model.positions['block:caller'].c);
    expect(model.centre).toBe('block:main');
  });

  it('merges the same edge seen twice into one, and draws a node in two groups once', () => {
    let model = mergeExpand(emptyModel(), request('a'), response({ nodes: [node('a'), node('b')], edges: [edge('b', 'a')] }), IN_CALLS);
    model = mergeExpand(model, request('a'), response({ nodes: [node('a'), node('b')], edges: [edge('b', 'a', 'INHERITS'), edge('b', 'a')] }), IN_TYPES);
    expect(Object.keys(model.edges)).toHaveLength(2);
    expect(nodeCount(model)).toBe(2);
    expect(model.groups[groupKey('block:a', 'in', 'types')].owns).toEqual([]);
  });

  it('keeps incomplete once any answer said so, and takes the latest graph status', () => {
    const one = mergeExpand(
      emptyModel(),
      request('a'),
      response({ nodes: [node('a')], edges: [], page: { truncated: false, incomplete: true }, graphStatus: 'stale' }),
      IN_CALLS,
    );
    const two = mergeExpand(one, request('a'), response({ nodes: [node('a')], edges: [], graphStatus: 'ready' }), IN_CALLS);
    expect(two.incomplete).toBe(true);
    expect(two.status).toBe('ready');
  });
});

describe('revocation', () => {
  const built = () =>
    mergeExpand(
      emptyModel(),
      { source: 'code', nodeIds: ['block:main'], limit: 10 },
      response({
        nodes: [node('main'), node('lib'), node('secret')],
        edges: [edge('main', 'lib'), edge('main', 'secret'), edge('secret', 'lib')],
        anchors: [{ id: 'block:main', total: 2 }],
      }),
      OUT_CALLS,
    );

  it('removes a node and every edge, position and group place that touched it, leaving no trace', () => {
    const model = removeNodes(built(), ['block:secret']);
    expect(model.nodes['block:secret']).toBeUndefined();
    expect(model.positions['block:secret']).toBeUndefined();
    expect(JSON.stringify(model)).not.toContain('secret');
    expect(Object.keys(model.edges)).toHaveLength(1);
  });

  it('drops the groups a revoked node anchored, and the centre when it is the one revoked', () => {
    const model = removeNodes(built(), ['block:main']);
    expect(model.groups).toEqual({});
    expect(model.centre).toBeNull();
  });

  it('applies a revalidation: only asked-and-not-returned ids go, nodes added meanwhile stay', () => {
    const before = built();
    const asked = ['block:main', 'block:lib', 'block:secret'];
    const during = mergeExpand(before, request('lib'), response({ nodes: [node('lib'), node('fresh')], edges: [edge('lib', 'fresh')] }), OUT_CALLS);
    const { model, revoked } = applyVisible(during, asked, ['block:main', 'block:lib']);
    expect(revoked).toEqual(['block:secret']);
    expect(model.nodes['block:fresh']).toBeDefined();
    expect(model.nodes['block:secret']).toBeUndefined();
  });

  it('drops a revoked anchor from the reads that continue a group', () => {
    const model = mergeExpand(
      emptyModel(),
      request('a', 'b'),
      response({
        nodes: [node('a'), node('b'), node('c')],
        edges: [edge('a', 'c')],
        page: { truncated: true, incomplete: false, nextCursor: 'c' },
      }),
      OUT_CALLS,
    );
    const after = removeNodes(model, ['block:b']);
    expect(after.groups[groupKey('block:a', 'out', 'calls')].more?.anchors).toEqual(['block:a']);
  });
});
