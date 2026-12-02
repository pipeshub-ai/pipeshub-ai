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
  linkWordKey,
  onlyFamily,
  SIDES,
  toggleFamily,
  typesFor,
} from '../model/families';
import { displayLabels } from '../model/labels';

// The server's ALLOWED_EDGE_TYPES (CODE_RELATIONS in backend/python/app/agents/actions/code_graph/ops.py).
const SERVER_TYPES = ['CONTAINS', 'DEFINES', 'METHOD', 'CALLS', 'INDIRECT_CALL', 'IMPORTS', 'IMPORTS_FROM', 'RE_EXPORTS', 'EXPORTS', 'INHERITS', 'IMPLEMENTS', 'OVERRIDES'];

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
    expect(enabledFamilies(withMembers)).toEqual(['calls', 'types', 'imports', 'members']);
    expect(toggleFamily(withMembers, 'members')).toEqual([]);
    expect(enabledFamilies(toggleFamily([], 'imports'))).toEqual(['calls', 'types']);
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
