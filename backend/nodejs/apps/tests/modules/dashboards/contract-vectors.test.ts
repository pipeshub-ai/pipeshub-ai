import { expect } from 'chai';
import { readFileSync, readdirSync } from 'fs';
import { join, resolve } from 'path';
import {
  DefinitionRefused,
  SCHEMA_VERSION,
  checkStored,
  queryKeys,
  readStored,
  type Refusal,
} from '../../../src/modules/dashboards/contract/reader';
import * as reader from '../../../src/modules/dashboards/contract/reader';
import { REFUSAL_CODES, TIME_ZONES } from '../../../src/modules/dashboards/contract/generated';
import { canonicalJson } from '../../../src/libs/utils/canonical-json';

// The dashboard definition: every shared vector but the writer's own, read as the Python reader reads it
// (test_contract_vectors.py).
const DASHBOARDS = resolve(__dirname, '..', '..', '..', '..', '..', '..', 'contracts', 'dashboards');
const STORED = join(DASHBOARDS, 'vectors', 'stored');
const SENTINEL = 'Zanzibar7731'; // letters and digits only: a name the contract could have had

type Json = Record<string, unknown>;
type Path = Array<string | number>;
interface Edit {
  at: Path;
  value?: unknown;
  json?: string;
  fill?: { from: number; lengths: Array<[number, number]> };
  remove?: true;
  repeat?: { before?: string; text: string; times: number; after?: string };
  copies?: { of: unknown; times: number };
  parts?: number;
}
interface Case {
  name: string;
  form: 'draft' | 'stored';
  base: string;
  edits: Edit[];
  writer?: true;
  refused?: Refusal;
  whole?: Refusal;
  tiles?: Record<string, Refusal | null>;
  cleaned?: Array<{ at: Path; value: unknown }>;
  keys?: Record<string, Array<[string, string]>>;
  hostile?: true;
}

const vectors = JSON.parse(readFileSync(join(DASHBOARDS, 'vectors', 'definitions.json'), 'utf8')) as {
  bases: Record<string, Json>;
  cases: Case[];
};
const copy = <T>(value: T): T => JSON.parse(JSON.stringify(value)) as T;
const at = (value: unknown, path: Path): unknown =>
  path.reduce<unknown>((node, step) => (node as Json)[step as string], value);

function filled(fill: NonNullable<Edit['fill']>): string[] {
  const lengths = fill.lengths.flatMap(([count, length]) => Array<number>(count).fill(length));
  return lengths.map((length, i) => String(fill.from + i).padStart(length, '0'));
}

function valueOf(edit: Edit, scale: number): unknown {
  if (edit.json !== undefined) return JSON.parse(edit.json);
  if (edit.fill) return filled(edit.fill);
  if (edit.repeat) {
    const { before = '', text, times, after = '' } = edit.repeat;
    return before + text.repeat(Math.floor(times * scale)) + after;
  }
  if (edit.copies) {
    const { of, times } = edit.copies;
    return Array.from({ length: Math.floor(times * scale) }, () => copy(of));
  }
  if (edit.parts !== undefined)
    return Object.fromEntries(Array.from({ length: Math.floor(edit.parts * scale) }, (_, i) => [`k${i}`, 1]));
  return copy(edit.value);
}

function built(vector: Case, scale = 1): Json {
  const definition = copy(vectors.bases[vector.base]!);
  for (const edit of vector.edits) {
    const node = at(definition, edit.at.slice(0, -1)) as Json;
    const last = edit.at[edit.at.length - 1] as string;
    if (edit.remove) {
      delete node[last];
      continue;
    }
    node[last] = valueOf(edit, scale);
  }
  return definition;
}

/** A draft as it is stored: with an id on every tile. Only the Python reader cleans one. */
function asStored(raw: Json): Json {
  if (!Array.isArray(raw.tiles)) return raw;
  const withId = (tile: unknown, i: number): unknown =>
    tile !== null && typeof tile === 'object' && !Array.isArray(tile) ? { id: `t${i + 1}`, ...tile } : tile;
  return { ...raw, tiles: raw.tiles.map(withId) };
}

function refusalOf(read: () => unknown): Refusal | null {
  try {
    read();
  } catch (error) {
    if (error instanceof DefinitionRefused) return copy(error.refusal);
    throw error;
  }
  return null;
}

/** The tiles that are not read, or null when the whole is refused. */
function stopped(raw: unknown): Array<string | number> | null {
  try {
    return [...readStored(raw).unsupported.keys()];
  } catch (error) {
    if (error instanceof DefinitionRefused) return null;
    throw error;
  }
}

function answered(raw: Json): void {
  try {
    checkStored(asStored(raw));
  } catch (error) {
    if (!(error instanceof DefinitionRefused)) throw error;
  }
}

/** This process's own time for one answer, the best of three: what else the machine does is not counted. */
function milliseconds(vector: Case, scale: number): number {
  const raw = built(vector, scale);
  const once = (): number => {
    const start = process.cpuUsage();
    answered(raw);
    const { user, system } = process.cpuUsage(start);
    return (user + system) / 1000;
  };
  return Math.min(once(), once(), once());
}

const places = (node: unknown, path: Path = []): Path[] => [
  path,
  ...(node !== null && typeof node === 'object'
    ? Object.entries(node).flatMap(([key, child]) => places(child, [...path, key]))
    : []),
];

describe('dashboards: the definition contract', () => {
  describe('a hostile definition is answered in time', () => {
    for (const vector of vectors.cases.filter((c) => c.hostile)) {
      it(vector.name, () => {
        // On a machine too slow for 100 ms, four times the input may at least not take sixteen times the time. Each size is measured
        // again beside the other, as a busy moment can fall on one of them alone; what takes sixteen times the time does so each time.
        const grows = Array.from({ length: 5 }, () => () => {
          const whole = milliseconds(vector, 1);
          return whole <= 100 ? 0 : whole / milliseconds(vector, 0.25);
        });
        const seen: number[] = [];
        expect(grows.some((measured) => seen[seen.push(measured()) - 1]! <= 8), `times as long for four times the input: ${seen.join(', ')}`).to.equal(true);
      }).timeout(30000);
    }
  });

  it('nothing here cleans a definition or takes a draft', () => {
    // Two cleaners on two versions of Unicode would store one text in two forms.
    expect(Object.keys(reader).sort()).to.deep.equal([
      'DefinitionRefused',
      'MAX_BYTES',
      'SCHEMA_VERSION',
      'checkStored',
      'queryConditions',
      'queryKeys',
      'readStored',
    ]);
    const page = { ...vectors.bases.stored, title: ' a' };
    expect(refusalOf(() => checkStored(page))).to.deep.equal({ code: 'wrong_value', path: 'title' });
  });

  it('this runtime knows every time zone of the contract', () => {
    for (const timeZone of TIME_ZONES) expect(() => new Intl.DateTimeFormat('en', { timeZone }), timeZone).not.to.throw();
  });

  it('of what is not supported only an id and a code leave the reader', () => {
    const hostile = `${String.fromCharCode(0x202e)}${SENTINEL}`;
    const number = { type: 'number', title: 'N', width: 'half', query: 'b' };
    const { data, unsupported } = readStored({
      ...vectors.bases.stored,
      queries: { a: { where: [{ field: 'labels', in: [SENTINEL], later: hostile }] }, b: { where: [] }, c: { where: [{ [SENTINEL]: hostile }] } },
      tiles: [
        { id: 't1', type: 'map', title: hostile, layers: ['c'] },
        { ...number, id: 't2', title: SENTINEL, query: 'a' },
        { ...number, id: 't3' },
      ],
    });
    expect(data.tiles).to.deep.equal([{ id: 't1' }, { id: 't2' }, { ...number, id: 't3' }]);
    expect(data.queries).to.deep.equal({ b: { where: [] } });
    expect([...unsupported]).to.deep.equal([['t1', 'wrong_value'], ['t2', 'unknown_part']]);
    expect(JSON.stringify([data, [...unsupported]])).not.to.contain(SENTINEL);
  });

  it('an unknown part is never ignored and stops only what it concerns', () => {
    const base = JSON.parse(readFileSync(join(STORED, `v${SCHEMA_VERSION}.json`), 'utf8')) as Json;
    const tiles = base.tiles as Array<{ id: string; query?: string }>;
    let checked = 0;
    for (const place of places(base)) {
      const node = at(base, place);
      if (node === null || typeof node !== 'object' || Array.isArray(node)) continue;
      for (const name of ['brandnew', 'Zz-new', 'constructor', '0', 'rows']) {
        if (Object.prototype.hasOwnProperty.call(node, name)) continue;
        const raw = copy(base);
        (at(raw, place) as Json)[name] = 1;
        const [part, which] = place;
        const concerned =
          part === 'tiles'
            ? [tiles[Number(which)]!.id]
            : part === 'queries' && which !== undefined
              ? tiles.filter((tile) => tile.query === which).map((tile) => tile.id)
              : null;
        checked += 1;
        expect(stopped(raw), `${place.join('.')} ${name}`).to.deep.equal(concerned);
        expect(refusalOf(() => checkStored(raw))).not.to.equal(null);
      }
    }
    expect(checked).to.be.greaterThan(150);
  }).timeout(30000);

  it('a query that is not understood stops its own tiles, or the whole when it has none', () => {
    const tile = (id: string, query: string): Json => ({ id, type: 'number', title: 'N', width: 'half', query });
    for (const broken of [
      { where: [], limit: 1 },
      { where: [{ field: 'shoe', in: ['a'] }] },
      { where: [{ sounds_like: 'x' }] },
      { where: [{ field: 'due', to: 'start_of_quarter' }] },
      {},
    ]) {
      const of = (...of_: Json[]): Json => ({ ...vectors.bases.stored, queries: { a: broken, b: { where: [] } }, tiles: of_ });
      expect(stopped(of(tile('t1', 'a'), tile('t2', 'b')))).to.deep.equal(['t1']);
      expect(stopped(of(tile('t1', 'a'), tile('t2', 'a'), tile('t3', 'b')))).to.deep.equal(['t1', 't2']);
      expect(stopped(of(tile('t3', 'b')))).to.equal(null);
      expect(stopped(of(tile('t3', 'b'), { id: 't4', type: 'map', layers: ['a'] }))).to.deep.equal(['t4']);
      expect(stopped(of(tile('t3', 'b'), { ...tile('t4', 'b'), colour: 'red' }))).to.deep.equal(['t4']);
    }
  });

  describe('a draft that needs no cleaning is answered as it is stored', () => {
    for (const vector of vectors.cases.filter((c) => c.form === 'draft' && !c.writer)) {
      it(vector.name, () => {
        const raw = asStored(built(vector));
        const before = JSON.stringify(raw);
        if (vector.refused) {
          expect(refusalOf(() => checkStored(raw))).to.deep.equal(vector.refused);
          return;
        }
        const definition = checkStored(raw);

        expect(JSON.stringify(raw), "the caller's own object is never changed").to.equal(before);
        expect(definition.unsupported.size).to.equal(0);
        expect(canonicalJson(definition.data), 'what is stored is what was given').to.equal(canonicalJson(raw));
        for (const part of vector.cleaned ?? []) expect(at(definition.data, part.at)).to.deep.equal(part.value);
        if (vector.keys) {
          const keys = Object.entries(definition.data.queries).map(([name, query]) => [name, queryKeys(query).map((k) => [k.kind, k.id])]);
          expect(Object.fromEntries(keys)).to.deep.equal(vector.keys);
        }
      });
    }
  });

  describe('a stored definition is unsupported no further than it must be', () => {
    for (const vector of vectors.cases.filter((c) => c.form === 'stored')) {
      it(vector.name, () => {
        const raw = built(vector);
        if (vector.whole) {
          expect(refusalOf(() => readStored(raw))).to.deep.equal(vector.whole);
          expect(refusalOf(() => checkStored(raw))).not.to.equal(null);
          return;
        }
        const definition = readStored(raw);
        const refusals = definition.data.tiles.flatMap(({ id }) => (vector.tiles![id] ? [[id, vector.tiles![id]] as const] : []));
        expect([...definition.unsupported]).to.deep.equal(refusals.map(([id, { code }]) => [id, code]));
        // Whoever writes is told where the first one is; whoever shows it only gets each code.
        expect(refusalOf(() => checkStored(raw))).to.deep.equal(refusals[0]?.[1] ?? null);
      });
    }
  });

  it('every released version has a stored example that still reads', () => {
    const versions = Array.from({ length: SCHEMA_VERSION }, (_, i) => `v${i + 1}.json`);
    expect(readdirSync(STORED).sort()).to.deep.equal(versions);
    for (const file of versions) {
      const example = JSON.parse(readFileSync(join(STORED, file), 'utf8')) as Json;
      expect(canonicalJson(checkStored(example).data)).to.equal(canonicalJson(example));
    }
  });

  it('every code a refusal can carry has a vector', () => {
    const seen = vectors.cases.flatMap((c) => [c.refused, c.whole, ...Object.values(c.tiles ?? {})]).flatMap((r) => (r ? [r.code] : []));
    expect([...new Set(seen)].sort()).to.deep.equal([...REFUSAL_CODES].sort());
  });

  it('what is no object is refused', () => {
    for (const raw of [null, undefined, [], 'x', 1, true, () => 1]) {
      for (const read of [checkStored, readStored]) {
        const code = raw === undefined || typeof raw === 'function' ? 'not_json' : 'wrong_value';
        expect(refusalOf(() => read(raw))).to.deep.equal({ code, path: '' });
      }
    }
  });

  it('the words of the error hold the code and never the name the author gave a query', () => {
    const queries = { zanzibar: { where: [], limit: 5 }, q: { where: [] }, other: { where: [] } };
    try {
      checkStored({ ...vectors.bases.stored, queries });
      expect.fail('it was accepted');
    } catch (error) {
      expect(error).to.be.instanceOf(DefinitionRefused);
      const { message, refusal, stack } = error as DefinitionRefused;
      expect(refusal).to.deep.equal({ code: 'unknown_part', path: 'queries.zanzibar.?' });
      expect(message).to.equal('unknown_part');
      expect(stack).not.to.contain('zanzibar');
    }
  });

  it('a refusal never repeats what the author wrote', () => {
    const base = JSON.parse(readFileSync(join(STORED, `v${SCHEMA_VERSION}.json`), 'utf8')) as Json;
    let refused = 0;
    for (const place of places(base).slice(1)) {
      for (const broken of [`${SENTINEL}\n`, { [SENTINEL]: SENTINEL }, [SENTINEL, SENTINEL]]) {
        const raw = copy(base);
        (at(raw, place.slice(0, -1)) as Json)[place[place.length - 1] as string] = broken;
        try {
          checkStored(raw);
        } catch (error) {
          refused += 1;
          expect(error).to.be.instanceOf(DefinitionRefused);
          const { message, refusal, cause } = error as DefinitionRefused;
          expect(JSON.stringify([message, refusal, cause ?? null]).toLowerCase()).not.to.contain(SENTINEL.toLowerCase());
        }
      }
    }
    expect(refused).to.be.greaterThan(200);
  }).timeout(30000);
});
