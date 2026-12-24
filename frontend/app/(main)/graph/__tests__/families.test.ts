import { describe, expect, it } from 'vitest';
import en from '@/lib/i18n/locales/en-US.json';
import {
  DEFAULT_FAMILIES,
  enabledFamilies,
  FAMILIES,
  FAMILY_TYPES,
  familyLabelKey,
  familyOf,
  groupTitleKey,
  kindKey,
  kindWord,
  linkWordKey,
  nodeKind,
  onlyFamily,
  SIDES,
  toggleFamily,
  typesFor,
} from '../model/families';
import { emptyModel, mergeExpand } from '../model/graph-model';
import { groupKey, layoutAnchorGroups } from '../model/group-placement';
import { displayLabels } from '../model/labels';

// The server's ALLOWED_EDGE_TYPES (CODE_RELATIONS in backend/python/app/agents/actions/code_graph/ops.py).
const SERVER_TYPES = ['CONTAINS', 'DEFINES', 'METHOD', 'CALLS', 'INDIRECT_CALL', 'IMPORTS', 'IMPORTS_FROM', 'RE_EXPORTS', 'EXPORTS', 'INHERITS', 'IMPLEMENTS', 'OVERRIDES', 'BINDS'];

const lookup = (key: string): unknown => key.split('.').reduce<unknown>((node, part) => (node as Record<string, unknown> | undefined)?.[part], en);

describe('families', () => {
  it('give every type the server may show exactly one family, and name no other type', () => {
    expect(SERVER_TYPES.map(familyOf).every(Boolean)).toBe(true);
    expect(FAMILIES.flatMap((f) => FAMILY_TYPES[f]).sort()).toEqual([...SERVER_TYPES].sort());
  });

  it('have words for every type from both ends, a title for every group and a label for every family', () => {
    for (const type of SERVER_TYPES) for (const side of SIDES) expect(typeof lookup(linkWordKey(type, side))).toBe('string');
    for (const family of FAMILIES) {
      expect(typeof lookup(familyLabelKey(family))).toBe('string');
      for (const side of SIDES) expect(typeof lookup(groupTitleKey(family, side))).toBe('string');
    }
  });

  it('read an empty filter as the default set, and a filter as the families it touches', () => {
    expect(enabledFamilies([])).toEqual([...DEFAULT_FAMILIES]);
    expect(enabledFamilies(['INHERITS', 'METHOD'])).toEqual(['types', 'members']);
    expect(typesFor('types', ['INHERITS', 'CALLS'])).toEqual(['INHERITS']);
    expect(typesFor('types', [])).toEqual(['INHERITS', 'IMPLEMENTS', 'OVERRIDES']);
  });

  it('toggle a family on and off, writing the default set as no filter at all', () => {
    const withMembers = toggleFamily([], 'members');
    expect(enabledFamilies(withMembers)).toEqual(['calls', 'types', 'binds', 'imports', 'members']);
    expect(toggleFamily(withMembers, 'members')).toEqual([]);
    expect(enabledFamilies(toggleFamily([], 'imports'))).toEqual(['calls', 'types', 'binds']);
  });

  it('keep the types a link named for a family that stays on', () => {
    expect(toggleFamily(['INHERITS'], 'calls')).toEqual(['CALLS', 'INDIRECT_CALL', 'INHERITS']);
  });

  it('never turn the last family off: an empty filter would mean the default set', () => {
    expect(toggleFamily(onlyFamily('types'), 'types')).toEqual(onlyFamily('types'));
  });
});

describe('displayLabels', () => {
  it('adds the file only to names that appear twice', () => {
    const names = displayLabels({
      a: { id: 'a', label: 'constructor', file: 'vs/base/browser/dom.ts' },
      b: { id: 'b', label: 'constructor', file: 'vs/base/common/event.ts' },
      c: { id: 'c', label: 'Emitter', file: 'vs/base/common/event.ts' },
    });
    expect(names).toEqual({ a: 'constructor · dom.ts', b: 'constructor · event.ts', c: 'Emitter' });
  });

  it('adds the line when the file cannot tell two apart, and never repeats a file the name already has', () => {
    const names = displayLabels({
      a: { id: 'a', label: 'fire', file: 'vs/base/common/event.ts', line: 1407 },
      b: { id: 'b', label: 'fire', file: 'vs/base/common/event.ts', line: 1530 },
      c: { id: 'c', label: 'dom.ts · top level', file: 'vs/base/browser/dom.ts', line: 2104 },
      d: { id: 'd', label: 'dom.ts · top level', file: 'vs/base/browser/dom.ts', line: 2107 },
    });
    expect(names).toEqual({ a: 'fire · event.ts:1407', b: 'fire · event.ts:1530', c: 'dom.ts · top level:2104', d: 'dom.ts · top level:2107' });
  });
});

describe('knowledge folders and same-name siblings', () => {
  it('tells a folder from a file by the server flag, and names same-name siblings by their parent, then a short id', () => {
    expect(nodeKind({ kind: 'record', properties: { isFolder: true } })).toBe('folder');
    expect(nodeKind({ kind: 'record' })).toBe('file');
    expect(nodeKind({ kind: 'app' })).toBe('app');
    const uuid = (n: string) => `record:${n}-0000-4000-8000-000000000000`;
    const nodes = {
      'record_group:pa': { id: 'record_group:pa', kind: 'record_group', label: 'Level-A' },
      'record_group:pb': { id: 'record_group:pb', kind: 'record_group', label: 'Level-B' },
      [uuid('43bd7de6')]: { id: uuid('43bd7de6'), kind: 'record', label: 'Docs' },
      [uuid('9f21c0aa')]: { id: uuid('9f21c0aa'), kind: 'record', label: 'Docs' },
      [uuid('9f22c0aa')]: { id: uuid('9f22c0aa'), kind: 'record', label: 'Docs' },
      [uuid('9f23c0aa')]: { id: uuid('9f23c0aa'), kind: 'record', label: 'Docs' },
    };
    const edges = {
      e1: { id: 'e1', from: 'record_group:pa', to: uuid('43bd7de6'), type: 'PARENT_CHILD' },
      e2: { id: 'e2', from: 'record_group:pb', to: uuid('9f21c0aa'), type: 'PARENT_CHILD' },
    };
    const names = displayLabels(nodes, edges);
    expect(names[uuid('43bd7de6')]).toBe('Docs · Level-A');
    expect(names[uuid('9f21c0aa')]).toBe('Docs · Level-B');
    expect(names[uuid('9f22c0aa')]).toBe('Docs · #9f22');
    expect(names[uuid('9f23c0aa')]).toBe('Docs · #9f23');
  });
});

describe('edge cases', () => {
  it('keeps a narrower pick within the default families as written, rather than widening it to every type', () => {
    expect(toggleFamily(['CALLS', 'INHERITS'], 'imports')).toEqual(['CALLS', 'INHERITS', ...FAMILY_TYPES.imports]);
    expect(toggleFamily(DEFAULT_FAMILIES.filter((f) => f !== 'imports').flatMap((f) => FAMILY_TYPES[f]), 'imports')).toEqual([]);
  });

  it('tells apart two nodes whose name, file and line all match, by path and then by id', () => {
    const names = displayLabels({
      a: { id: 'a', label: 'init', file: 'packages/a/index.ts', line: 1 },
      b: { id: 'b', label: 'init', file: 'packages/b/index.ts', line: 1 },
      c: { id: 'c', label: 'x' },
      d: { id: 'd', label: 'x', file: 'f.ts', line: 1 },
      e: { id: 'e', label: 'x', file: 'f.ts', line: 1 },
    });
    expect(names.a).toBe('init · packages/a/index.ts:1');
    expect(names.b).toBe('init · packages/b/index.ts:1');
    expect(new Set(Object.values(names)).size).toBe(5);
  });

  it('never places a group over drawn nodes, even when nothing is free within its search', () => {
    const positions: Record<string, { c: number; r: number }> = { hub: { c: 0, r: 0 } };
    for (let c = -2; c <= 2; c++) for (let r = -900; r <= 900; r++) if (c || r) positions[`n${c}:${r}`] = { c, r };
    const groups = { g: { anchor: 'hub', side: 'in' as const, family: 'calls' as const, members: ['new'], total: 1, exact: true, owns: [] } };
    const out = layoutAnchorGroups(positions, groups, 'hub', 'hub');
    const taken = new Set(Object.entries(positions).map(([, p]) => `${p.c}:${p.r}`));
    for (const cell of [out.positions.new, out.groups.g.head!]) expect(taken.has(`${cell.c}:${cell.r}`)).toBe(false);
  });

  it('takes the exact count from the last page, not a bound an earlier page gave', () => {
    const page = (total: number, truncated: boolean, far: string[]) => ({
      nodes: [{ id: 'a' }, ...far.map((id) => ({ id }))],
      edges: far.map((id) => ({ id: `e${id}`, from: id, to: 'a', type: 'CALLS' })),
      anchors: [{ id: 'a', total }],
      page: { truncated, incomplete: false, ...(truncated ? { nextCursor: 'c' } : {}) },
      graphStatus: 'ready' as const,
    });
    const spec = { side: 'in' as const, family: 'calls' as const };
    const first = mergeExpand(emptyModel(), { source: 'code', nodeIds: ['a'] }, page(11, true, ['b', 'c']), spec);
    const last = mergeExpand(first, { source: 'code', nodeIds: ['a'], cursor: 'c' }, page(1, false, ['d']), spec);
    expect(last.groups[groupKey('a', 'in', 'calls')]).toMatchObject({ total: 3, exact: true });
  });
});

describe('knowledge items read as what they are in their own system', () => {
  const t = ((key: string, options?: { defaultValue?: string }) => options?.defaultValue ?? key) as never;

  it('names a space, a ticket and a web page, and a folder stays a folder', () => {
    expect(kindWord(t, { kind: 'record_group', properties: { subType: 'CONFLUENCE_SPACES' } })).toBe('Confluence space');
    expect(kindWord(t, { kind: 'record', properties: { subType: 'TICKET' } })).toBe('ticket');
    expect(kindWord(t, { kind: 'record', properties: { subType: 'WEBPAGE' } })).toBe('web page');
    expect(kindWord(t, { kind: 'app', properties: { subType: 'GITHUB' } })).toBe('GitHub connector');
    expect(kindWord(t, { kind: 'record', properties: { isFolder: true, subType: 'FILE' } })).toBe('graph.knowledge.folder');
  });

  it('reads a type it does not know in words, and says "group" for a container with no type', () => {
    expect(kindWord(t, { kind: 'record', properties: { subType: 'SOME_NEW_THING' } })).toBe('some new thing');
    expect(kindWord(t, { kind: 'record_group' })).toBe('group');
  });

  it('colours items by type, so a ticket and a page are not the same disc', () => {
    expect(kindKey({ kind: 'record', properties: { subType: 'TICKET' } })).toBe('record:TICKET');
    expect(kindKey({ kind: 'record', properties: { subType: 'FILE' } })).toBe('file');
    expect(kindKey({ kind: 'record' })).toBe('file');
    expect(kindKey({ kind: 'app', properties: { subType: 'GITHUB' } })).toBe('app');
  });
});
