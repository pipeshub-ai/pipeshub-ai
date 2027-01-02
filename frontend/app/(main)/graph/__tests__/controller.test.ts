import { beforeEach, describe, expect, it, vi } from 'vitest';
import { ErrorType, type ProcessedError } from '@/lib/api';
import { ExplorerController, GROUP_PAGE, groupReads, MAX_MODEL_NODES, type ExplorerApi } from '../controller';
import { toggleFamily } from '../model/families';
import { groupKey } from '../model/group-placement';
import { useGraphStore } from '../store';
import type { ExpandRequest, ExpandResponse } from '../types';
import { callers, fakeExpand, type Link } from './fake-graph';

const failure = (statusCode: number): ProcessedError => ({ type: ErrorType.UNKNOWN_ERROR, message: 'x', statusCode });

function setup(expand: ExplorerApi['expand']) {
  const api = { expand: vi.fn(expand), revalidate: vi.fn() } as unknown as ExplorerApi & { expand: ReturnType<typeof vi.fn> };
  return { api, controller: new ExplorerController(api) };
}
const reads = (api: { expand: ReturnType<typeof vi.fn> }) => api.expand.mock.calls.map(([req]) => req as ExpandRequest);
const ids = (c: ExplorerController) => Object.keys(c.getSnapshot().model.nodes).sort();

const MIXED: Link[] = [
  { from: 'block:caller', to: 'block:a' },
  { from: 'block:sub', to: 'block:a', type: 'INHERITS' },
  { from: 'block:a', to: 'block:callee' },
  { from: 'block:a', to: 'block:m', type: 'METHOD' },
];

beforeEach(() => useGraphStore.getState().reset());

describe('groupReads', () => {
  it('reads each default family on each side, and members only when asked for', () => {
    expect(groupReads('any', []).map((r) => `${r.side}:${r.family}`)).toEqual([
      'in:calls', 'in:types', 'in:binds', 'in:imports', 'out:calls', 'out:types', 'out:binds', 'out:imports',
    ]);
    expect(groupReads('inbound', ['CALLS', 'METHOD'])).toEqual([
      { side: 'in', family: 'calls', types: ['CALLS'] },
      { side: 'in', family: 'members', types: ['METHOD'] },
    ]);
  });

  it('reads the default set when the filter names no type it knows', () => {
    expect(groupReads('outbound', ['NOT_A_TYPE']).map((r) => r.family)).toEqual(['calls', 'types', 'binds', 'imports']);
  });
});

describe('ExplorerController', () => {
  it('opens a node: one small read per group, the trail, and a model of groups', async () => {
    const { controller, api } = setup(fakeExpand(MIXED));
    await controller.open('block:a');
    expect(useGraphStore.getState().trail).toEqual(['block:a']);
    expect(reads(api)).toHaveLength(8);
    for (const req of reads(api)) expect(req).toMatchObject({ source: 'code', nodeIds: ['block:a'], includeTests: false, limit: GROUP_PAGE });
    const model = controller.getSnapshot().model;
    expect(model.centre).toBe('block:a');
    expect(Object.keys(model.groups).sort()).toEqual([
      groupKey('block:a', 'in', 'calls'), groupKey('block:a', 'in', 'types'), groupKey('block:a', 'out', 'calls'),
    ].sort());
    // Members are off by default: the method is not read.
    expect(ids(controller)).toEqual(['block:a', 'block:callee', 'block:caller', 'block:sub']);
    expect(controller.getSnapshot().loading).toBe(false);
  });

  it('a hub\'s thousand callers cannot hide what it calls', async () => {
    const { controller } = setup(fakeExpand([...callers('block:hub', 40), { from: 'block:hub', to: 'block:dep' }]));
    await controller.open('block:hub');
    const { groups } = controller.getSnapshot().model;
    // The first page asks for a count, so the heading has the whole number though only a page is drawn.
    expect(groups[groupKey('block:hub', 'in', 'calls')]).toMatchObject({ exact: true, total: 40, counted: true });
    expect(groups[groupKey('block:hub', 'in', 'calls')].members).toHaveLength(GROUP_PAGE);
    expect(groups[groupKey('block:hub', 'out', 'calls')]).toMatchObject({ members: ['block:dep'], exact: true, total: 1 });
  });

  it('reads one side under a direction, and only the chosen family\'s types', async () => {
    const { controller, api } = setup(fakeExpand(MIXED));
    useGraphStore.getState().setFilters({ direction: 'inbound', edgeTypes: ['INHERITS'], includeTests: true });
    await controller.open('block:a');
    expect(reads(api)).toEqual([expect.objectContaining({ direction: 'inbound', edgeTypes: ['INHERITS'], includeTests: true })]);
    expect(ids(controller)).toEqual(['block:a', 'block:sub']);
  });

  it('turning a family on reads it on the next open', async () => {
    const { controller, api } = setup(fakeExpand(MIXED));
    await controller.open('block:a');
    api.expand.mockClear();
    await controller.applyFilters({ edgeTypes: toggleFamily([], 'members') });
    expect(reads(api).some((r) => r.edgeTypes?.includes('METHOD'))).toBe(true);
    expect(ids(controller)).toContain('block:m');
  });

  it('continues one group from its own cursor and adds to it, leaving the others alone', async () => {
    const { controller, api } = setup(fakeExpand([...callers('block:hub', 15), { from: 'block:hub', to: 'block:dep' }]));
    await controller.open('block:hub');
    const key = groupKey('block:hub', 'in', 'calls');
    expect(controller.getSnapshot().model.groups[key].more?.cursor).toBe(`o:${GROUP_PAGE}`);
    api.expand.mockClear();
    await controller.showMore(key);
    expect(reads(api)).toEqual([expect.objectContaining({ nodeIds: ['block:hub'], direction: 'inbound', edgeTypes: ['CALLS', 'INDIRECT_CALL'], cursor: `o:${GROUP_PAGE}` })]);
    const group = controller.getSnapshot().model.groups[key];
    expect(group.members).toHaveLength(15);
    expect(group.more).toBeUndefined();
    expect(controller.getSnapshot().lastAdded).toBe(5);
  });

  it('reads the group again from the top, silently, when the server refuses a cursor', async () => {
    const real = fakeExpand(callers('block:hub', 15));
    const { controller, api } = setup(async (req) => {
      if (req.cursor) throw failure(400);
      return real(req);
    });
    await controller.open('block:hub');
    api.expand.mockClear();
    await controller.showMore(groupKey('block:hub', 'in', 'calls'));
    expect(reads(api).map((r) => r.cursor)).toEqual([`o:${GROUP_PAGE}`, undefined]);
    expect(controller.getSnapshot().failure).toBeNull();
    expect(controller.getSnapshot().loading).toBe(false);
  });

  it('shows the groups that loaded when others failed, and offers a retry that reads the missing ones again', async () => {
    let down = true;
    const real = fakeExpand(MIXED);
    const { controller, api } = setup(async (req) => {
      if (down && req.edgeTypes?.includes('INHERITS')) throw failure(503);
      return real(req);
    });
    await controller.open('block:a');
    expect(controller.getSnapshot().failure).toBe('partial');
    expect(ids(controller)).toEqual(['block:a', 'block:callee', 'block:caller']);
    down = false;
    api.expand.mockClear();
    await controller.retry();
    expect(reads(api).map((r) => r.direction).sort()).toEqual(['inbound', 'outbound']);
    expect(reads(api).every((r) => r.edgeTypes?.includes('INHERITS'))).toBe(true);
    expect(controller.getSnapshot().failure).toBeNull();
    expect(ids(controller)).toContain('block:sub');
  });

  it('stays partial while a failed group is missing, even after another group loads more', async () => {
    let down = true;
    const real = fakeExpand([...MIXED, ...callers('block:a', 15)]);
    const { controller, api } = setup(async (req) => {
      if (down && req.edgeTypes?.includes('INHERITS')) throw failure(503);
      return real(req);
    });
    await controller.open('block:a');
    await controller.showMore(groupKey('block:a', 'in', 'calls'));
    expect(controller.getSnapshot().failure).toBe('partial');
    down = false;
    api.expand.mockClear();
    // Retry reads what failed, not the page "more" read last.
    await controller.retry();
    expect(reads(api).every((r) => r.edgeTypes?.includes('INHERITS') && !r.cursor)).toBe(true);
    expect(controller.getSnapshot().failure).toBeNull();
  });

  it('puts the controls back to what is drawn when a filter change and a later open both fail', async () => {
    let fail = false;
    const real = fakeExpand(MIXED);
    const { controller } = setup(async (req) => {
      if (fail) throw failure(503);
      return real(req);
    });
    await controller.open('block:a');
    fail = true;
    const change = controller.applyFilters({ direction: 'inbound', edgeTypes: ['CALLS'] });
    const later = controller.open('block:caller');
    expect(await change).toBe(false);
    expect(await later).toBe(false);
    expect(useGraphStore.getState()).toMatchObject({ direction: 'any', edgeTypes: [] });
  });

  it('leaves the new filters when a filter change fails while a later open is still loading, and that open works', async () => {
    let fail = false;
    let release!: () => void;
    const held = new Promise<void>((r) => (release = r));
    const real = fakeExpand(MIXED);
    const { controller } = setup(async (req) => {
      if (req.nodeIds.includes('block:caller')) await held;
      if (fail) throw failure(503);
      return real(req);
    });
    await controller.open('block:a');
    fail = true;
    const change = controller.applyFilters({ direction: 'inbound', edgeTypes: ['CALLS'] });
    fail = false;
    const later = controller.open('block:caller');
    // The filter read settles first (it lost to the later open); the controls must not go back yet.
    expect(await change).toBe(false);
    expect(useGraphStore.getState()).toMatchObject({ direction: 'inbound', edgeTypes: ['CALLS'] });
    release();
    expect(await later).toBe(true);
    expect(useGraphStore.getState()).toMatchObject({ direction: 'inbound', edgeTypes: ['CALLS'] });
  });

  it('continues a group with the query its cursor came from, though the filters changed meanwhile', async () => {
    const { controller, api } = setup(fakeExpand(callers('block:hub', 15)));
    await controller.open('block:hub');
    useGraphStore.getState().setFilters({ includeTests: true, edgeTypes: ['IMPORTS'] });
    api.expand.mockClear();
    await controller.showMore(groupKey('block:hub', 'in', 'calls'));
    const [more] = reads(api);
    expect(more).toMatchObject({ cursor: `o:${GROUP_PAGE}`, includeTests: false });
    expect(more.edgeTypes).toContain('CALLS');
  });

  it('drops a page of the old view that arrives after a new view opened', async () => {
    let release!: () => void;
    const held = new Promise<void>((r) => (release = r));
    const real = fakeExpand([...callers('block:hub', 15), { from: 'block:x', to: 'block:y' }]);
    const { controller } = setup(async (req) => {
      if (req.cursor) await held;
      return real(req);
    });
    await controller.open('block:hub');
    const page = controller.open('block:x').then(() => undefined);
    const more = controller.showMore(groupKey('block:hub', 'in', 'calls'));
    await page;
    release();
    await more;
    expect(Object.keys(controller.getSnapshot().model.nodes).filter((id) => id.startsWith('block:c'))).toEqual([]);
  });

  it('keeps a failed retry partial, so the next Retry reads the missing groups and not the last page', async () => {
    let down = true;
    const real = fakeExpand([...MIXED, ...callers('block:a', 15)]);
    const { controller, api } = setup(async (req) => {
      if (down && req.edgeTypes?.includes('INHERITS')) throw failure(503);
      return real(req);
    });
    await controller.open('block:a');
    await controller.showMore(groupKey('block:a', 'in', 'calls'));
    await controller.retry();
    expect(controller.getSnapshot().failure).toBe('partial');
    down = false;
    api.expand.mockClear();
    await controller.retry();
    expect(reads(api).every((r) => r.edgeTypes?.includes('INHERITS') && !r.cursor)).toBe(true);
    expect(controller.getSnapshot().failure).toBeNull();
  });

  it('puts filters back when a filtered open fails, but not when a later open took over', async () => {
    let fail = true;
    const real = fakeExpand(MIXED);
    const { controller } = setup(async (req) => {
      if (fail) throw failure(503);
      return real(req);
    });
    await controller.openWithFilters('block:a', { direction: 'inbound', edgeTypes: ['CALLS'] });
    expect(useGraphStore.getState()).toMatchObject({ direction: 'any', edgeTypes: [] });
    fail = false;
    const first = controller.openWithFilters('block:a', { direction: 'inbound', edgeTypes: ['CALLS'] });
    const later = controller.open('block:caller');
    expect(await first).toBe(false);
    await later;
    expect(useGraphStore.getState()).toMatchObject({ direction: 'inbound', edgeTypes: ['CALLS'] });
  });

  it('keeps what is on screen when every read fails, and says it failed (never an empty graph)', async () => {
    let fail = false;
    const real = fakeExpand(MIXED);
    const { controller } = setup(async (req) => {
      if (fail) throw failure(503);
      return real(req);
    });
    await controller.open('block:a');
    const before = ids(controller);
    fail = true;
    await controller.expand(['block:caller']);
    expect(controller.getSnapshot().failure).toBe('unavailable');
    expect(ids(controller)).toEqual(before);
  });

  it('forgets a node the server calls unavailable, from the trail too, whether it is hidden or missing', async () => {
    const { controller } = setup(async () => {
      throw failure(404);
    });
    await controller.open('block:secret');
    expect(controller.getSnapshot().failure).toBe('not-available');
    expect(useGraphStore.getState().trail).toEqual([]);
    expect(useGraphStore.getState().node).toBeNull();
  });

  it('sends more than 20 anchors as separate requests of at most 20, for each group', async () => {
    const { controller, api } = setup(fakeExpand([]));
    useGraphStore.getState().setFilters({ direction: 'outbound', edgeTypes: ['CALLS'] });
    await controller.expand(Array.from({ length: 45 }, (_, i) => `block:${i}`));
    expect(reads(api).map((req) => req.nodeIds.length).sort((a, b) => b - a)).toEqual([20, 20, 5]);
  });

  it('ignores an answer that arrives after the view moved on', async () => {
    let release!: () => void;
    const gate = new Promise<void>((resolve) => (release = resolve));
    const real = fakeExpand([{ from: 'block:old', to: 'block:stale' }, { from: 'block:new', to: 'block:fresh' }]);
    const { controller } = setup(async (req) => {
      if (req.nodeIds[0] === 'block:old') await gate;
      return real(req);
    });
    const first = controller.open('block:old');
    await controller.open('block:new');
    release();
    await first;
    expect(ids(controller)).toEqual(['block:fresh', 'block:new']);
  });

  it('drops revoked nodes from the model, its groups, the selection and the trail', async () => {
    const { controller } = setup(fakeExpand([{ from: 'block:a', to: 'block:b' }, { from: 'block:a', to: 'block:secret' }]));
    await controller.open('block:a');
    useGraphStore.getState().focusOn('block:secret');
    controller.revoke(controller.ids(), ['block:a', 'block:b']);
    expect(ids(controller)).toEqual(['block:a', 'block:b']);
    expect(JSON.stringify(controller.getSnapshot().model)).not.toContain('secret');
    expect(useGraphStore.getState().trail).toEqual(['block:a']);
  });

  it('clears everything when access can no longer be confirmed', async () => {
    const { controller } = setup(fakeExpand(MIXED));
    await controller.open('block:a');
    controller.clear();
    expect(controller.ids()).toEqual([]);
  });

  it('notifies subscribers and stops after unsubscribe', async () => {
    const { controller } = setup(fakeExpand([]));
    const listener = vi.fn();
    const off = controller.subscribe(listener);
    await controller.open('block:a');
    expect(listener).toHaveBeenCalled();
    off();
    listener.mockClear();
    await controller.open('block:b');
    expect(listener).not.toHaveBeenCalled();
  });
});

describe('ExplorerController.openAddress', () => {
  const resolving = (resolve: ExplorerApi['resolve'], expand: ExplorerApi['expand'] = fakeExpand([{ from: 'block:found', to: 'block:b' }])) => {
    const api = { expand: vi.fn(expand), resolve: vi.fn(resolve), revalidate: vi.fn() } as unknown as ExplorerApi;
    return { api, controller: new ExplorerController(api) };
  };

  it('turns an address into a node and opens it like any other', async () => {
    const { controller, api } = resolving(async () => ({ nodeId: 'block:found' }));
    await controller.openAddress({ source: 'code', recordId: 'rec1', includeTests: true });
    expect(api.resolve).toHaveBeenCalledWith({ source: 'code', recordId: 'rec1', includeTests: true });
    expect(useGraphStore.getState().trail).toEqual(['block:found']);
    expect(Object.keys(controller.getSnapshot().model.nodes)).toContain('block:found');
    expect(controller.getSnapshot().loading).toBe(false);
  });

  it('says "not available" for hidden and missing alike, and opens nothing', async () => {
    const { controller, api } = resolving(async () => {
      throw failure(404);
    });
    await controller.openAddress({ source: 'code', repo: 'acme/shop', filePath: 'src/a.py' });
    expect(controller.getSnapshot().failure).toBe('not-available');
    expect(useGraphStore.getState().trail).toEqual([]);
    expect(api.expand).not.toHaveBeenCalled();
    expect(controller.getSnapshot().loading).toBe(false);
  });

  it('names an ambiguous repo as its own state', async () => {
    const { controller } = resolving(async () => {
      throw { ...failure(409), message: "'shop' matches 2 repositories: A:acme/shop, B:acme/shop." };
    });
    await controller.openAddress({ source: 'code', repo: 'shop', filePath: 'a.py' });
    expect(controller.getSnapshot().failure).toBe('ambiguous');
    const { controller: other } = resolving(async () => {
      throw { ...failure(503), message: 'internal detail' };
    });
    await other.openAddress({ source: 'code', recordId: 'r' });
    expect(other.getSnapshot().failure).toBe('unavailable');
  });

  it("keeps the server's words on an ambiguous repo, and drops them for an outage and for the next answer", async () => {
    const words = "'shop' matches 2 repositories: acme/shop, beta/shop.";
    const { controller } = resolving(async () => {
      throw { ...failure(409), message: words };
    });
    await controller.openAddress({ source: 'code', repo: 'shop', filePath: 'a.py' });
    expect(controller.getSnapshot()).toMatchObject({ failure: 'ambiguous', failureDetail: words });

    const { controller: outage } = resolving(async () => {
      throw { ...failure(503), message: 'internal detail' };
    });
    await outage.openAddress({ source: 'code', recordId: 'r' });
    expect(outage.getSnapshot()).toMatchObject({ failure: 'unavailable', failureDetail: null });
  });

  it('ignores an answer for an address the person has moved on from', async () => {
    let release!: (r: { nodeId: string }) => void;
    const slow = new Promise<{ nodeId: string }>((resolve) => (release = resolve));
    let n = 0;
    const { controller } = resolving(async () => (++n === 1 ? slow : { nodeId: 'block:new' }));
    const first = controller.openAddress({ source: 'code', recordId: 'old' });
    await controller.openAddress({ source: 'code', recordId: 'new' });
    release({ nodeId: 'block:old' });
    await first;
    expect(useGraphStore.getState().trail).toEqual(['block:new']);
  });
});

describe('ExplorerController view ceiling', () => {
  it('stops asking once the view holds as many nodes as it may, and says so', async () => {
    const big = (anchor: string): ExpandResponse => ({
      nodes: Array.from({ length: MAX_MODEL_NODES }, (_, i) => ({ id: i === 0 ? anchor : `block:n${i}`, label: `n${i}` })),
      edges: [],
      anchors: [{ id: anchor, total: 0 }],
      page: { truncated: false, incomplete: false },
      graphStatus: 'ready',
    });
    const { controller, api } = setup(async (req) => big(req.nodeIds[0]));
    useGraphStore.getState().setFilters({ direction: 'outbound', edgeTypes: ['CALLS'] });
    await controller.open('block:n0');
    expect(api.expand).toHaveBeenCalledTimes(1);
    await controller.expand(['block:n1']);
    expect(api.expand).toHaveBeenCalledTimes(1);
    expect(controller.getSnapshot().failure).toBe('full');
    expect(controller.getSnapshot().loading).toBe(false);
  });
});

describe('a double click toggles: expand, then take back', () => {
  const LINKS: Link[] = [
    { from: 'block:a', to: 'block:b' },
    { from: 'block:a', to: 'block:d' },
    { from: 'block:b', to: 'block:c' },
    { from: 'block:b', to: 'block:d' },
  ];

  it('removes what expanding a node added, keeps what was already linked, and reads nothing to do it', async () => {
    const { controller, api } = setup(fakeExpand(LINKS));
    await controller.open('block:a');
    expect(ids(controller)).toEqual(['block:a', 'block:b', 'block:d']);
    await controller.toggle('block:b');
    expect(ids(controller)).toEqual(['block:a', 'block:b', 'block:c', 'block:d']);
    expect(controller.canCollapse('block:b')).toBe(true);
    api.expand.mockClear();
    await controller.toggle('block:b');
    // c was reached only through b and goes; d is also linked to a and stays.
    expect(ids(controller)).toEqual(['block:a', 'block:b', 'block:d']);
    expect(api.expand).not.toHaveBeenCalled();
    const { model } = controller.getSnapshot();
    expect(model.expanded['block:b']).toBeUndefined();
    expect(Object.values(model.groups).some((g) => g.anchor === 'block:b')).toBe(false);
    expect(model.edges['e:block:b>block:c:CALLS']).toBeUndefined();
    expect(controller.canCollapse('block:b')).toBe(false);
  });

  it('expands again after taking back, and never takes the centre out', async () => {
    const { controller, api } = setup(fakeExpand(LINKS));
    await controller.open('block:a');
    await controller.toggle('block:b');
    await controller.toggle('block:b');
    api.expand.mockClear();
    await controller.toggle('block:b');
    expect(api.expand).toHaveBeenCalled();
    expect(ids(controller)).toContain('block:c');
    // A double click on the centre only reads it again: the view itself is never taken back.
    await controller.toggle('block:a');
    expect(controller.getSnapshot().model.nodes['block:a']).toBeDefined();
  });

  it('clears the selection when the selected node is taken back', async () => {
    const { controller } = setup(fakeExpand(LINKS));
    await controller.open('block:a');
    await controller.toggle('block:b');
    useGraphStore.getState().select('block:c');
    controller.collapse('block:b');
    expect(useGraphStore.getState().selection).toBeNull();
  });
});
