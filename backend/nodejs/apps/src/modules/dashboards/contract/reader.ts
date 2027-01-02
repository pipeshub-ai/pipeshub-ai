import type { ZodTypeAny } from 'zod/v3';
import {
  CanonicalJsonError,
  canonicalJson,
} from '../../../libs/utils/canonical-json';
import {
  ALIASES,
  CALENDAR_DATE_FIELDS,
  CALENDAR_WORDS,
  DATE_FIELDS,
  DEAL_OUTCOMES,
  FIXED_FIELDS,
  FREE_FIELDS,
  KEY_CONDITIONS,
  MEASURE_OPS,
  MOMENT_FIELDS,
  NOT_OFFERED,
  NUMBER_FIELDS,
  PART_NAMES,
  PERSON_ROLES,
  PRIORITIES,
  RECORD_TYPES,
  STATE_CATEGORIES,
  STATUSES,
  TILE_TYPES,
  TILE_WIDTHS,
  TIME_ZONES,
  WEEK_STARTS,
  definitionSchema,
  querySchema,
  tileSchema,
  type Definition as Envelope,
  type FixedField,
  type KeyCondition,
  type RefusalCode,
  type WeekStart,
} from './generated';

// Reading a stored dashboard definition: contracts/dashboards, version 1. The Python reader
// (backend/python/app/modules/dashboards/contract.py) gives the same answers and says how the rules were divided
// between the schemas and the readers: a rule changed here changes there too, with a vector in contracts/dashboards/vectors.
// Only that reader takes a draft and cleans it. Nothing is cleaned here: two versions of Unicode compose one text in two
// ways, so what is stored is the answer of the Python reader, held to `checkStored`.

export const SCHEMA_VERSION = 1;
export const MAX_BYTES = 65_536;
/** Deeper than any definition, shallow enough that neither language runs out of stack. */
const MAX_NESTING = 32;
const MAX_CONDITIONS = 20;
const MAX_DEPTH = 3;

const VALUE_FIELDS: readonly string[] = [...FIXED_FIELDS, ...FREE_FIELDS];
const RANGE_FIELDS: readonly string[] = [...DATE_FIELDS, ...NUMBER_FIELDS];
const FIELDS: readonly string[] = [...VALUE_FIELDS, ...RANGE_FIELDS];
const FIXED_VALUES: Readonly<Record<FixedField, readonly string[]>> = {
  record_type: RECORD_TYPES,
  status: STATUSES,
  priority: PRIORITIES,
  state_category: STATE_CATEGORIES,
  deal_outcome: DEAL_OUTCOMES,
};
const ALIAS_WORDS: ReadonlyMap<string, string> = new Map(
  ALIASES.map((alias) => {
    const end = alias.lastIndexOf(':');
    return [alias.slice(0, end), alias.slice(end + 1)];
  }),
);

const NAME = /^[a-z][a-z0-9_]{0,31}$/;
const TILE_ID = /^t[1-9][0-9]{0,14}$/;
const SORT = /^(?:newest|oldest|([a-z_]+) (?:asc|desc))$/;
const DAY = /^([0-9]{4})-([0-9]{2})-([0-9]{2})$/;
const RELATIVE =
  /^(?:now(?:[+-][0-9]{1,5}[hdw])?|today(?:[+-][0-9]{1,5}[dw])?)$/;
const ZERO_OFFSET = /[+-]0+[hdw]$/;
const LEADING_ZEROS = /([+-])0+/;
/** At the start, at the end, or more than two in a row. */
const STRAY_LINE_FEEDS = /^\n|\n$|\n{3}/;
/**
 * Control characters, and the marks that turn the direction of what follows or break the line: somebody else's words
 * with one of them would change how ours around them read.
 */
const REFUSED_CHARACTERS =
  // eslint-disable-next-line no-control-regex -- control characters are what it looks for
  /[\x00-\x1f\x7f-\x9f\u2028-\u202e\u2066-\u2069]/;
/** The same but the line feed. Not a copy of the text without its line feeds: that is slow on a text of a million lines. */
const REFUSED_BESIDE_LINE_FEEDS =
  // eslint-disable-next-line no-control-regex -- as above
  /[\x00-\x09\x0b-\x1f\x7f-\x9f\u2028-\u202e\u2066-\u2069]/;
/** Spelled out, not String.trim(): Python and JavaScript disagree on what a space is. */
const SPACES: ReadonlySet<string> = new Set(
  [
    0x20,
    0xa0,
    0x1680,
    ...Array.from({ length: 11 }, (_, i) => 0x2000 + i),
    0x2028,
    0x2029,
    0x202f,
    0x205f,
    0x3000,
    0xfeff,
  ].map((code) => String.fromCharCode(code)),
);

const span = (from: number, to: number): number[] =>
  Array.from({ length: to - from + 1 }, (_, i) => from + i);
/** With the spaces and the line feed, what a person sees nothing of. Written out: the two languages know different Unicodes. */
const HIDDEN: ReadonlySet<string> = new Set([
  ...SPACES,
  '\n',
  ...[
    0xad,
    0x34f,
    0x61c,
    0x115f,
    0x1160,
    0x17b4,
    0x17b5,
    ...span(0x180b, 0x180f),
    ...span(0x200b, 0x200f),
    ...span(0x2060, 0x2064),
    ...span(0x206a, 0x206f),
    0x3164,
    ...span(0xfe00, 0xfe0f),
    0xffa0,
  ].map((code) => String.fromCharCode(code)),
]);
const HEADS: readonly string[] = [
  'field',
  ...KEY_CONDITIONS,
  'all_of',
  'any_of',
  'not',
];
const FIELD_PARTS: readonly string[] = ['in', 'from', 'to', 'missing'];

type Json = Record<string, unknown>;
type Check = (value: unknown, path: string) => unknown;
type Checks = Record<string, Check>;

/**
 * Why, and where. `path` is made of the contract's part names, positions and the names of queries; any other name reads
 * `?`, whatever it is made of. A query's name is the author's word, so a log line holds the code and the tile, never the
 * path. `use` is the word that was meant, always one of the contract's.
 */
export interface Refusal {
  readonly code: RefusalCode;
  readonly path: string;
  readonly use?: string;
}

export class DefinitionRefused extends Error {
  constructor(readonly refusal: Refusal) {
    super(refusal.code);
    this.name = 'DefinitionRefused';
  }
}

export type StoredCondition = Readonly<Json>;
export interface StoredQuery {
  readonly where: readonly StoredCondition[];
}
/** A tile that is not supported is its id and nothing else. */
export interface StoredTile extends Readonly<Json> {
  readonly id: string;
  readonly type?: string;
  readonly query?: string;
}
export interface DefinitionData extends Omit<
  Envelope,
  'queries' | 'tiles' | 'weekStartsOn'
> {
  readonly weekStartsOn: WeekStart;
  readonly queries: Readonly<Record<string, StoredQuery>>;
  readonly tiles: readonly StoredTile[];
}

/**
 * A definition that was read. `unsupported` holds the tiles this version cannot answer, by id, each with the refusal's
 * code. What else such a tile says, and what a refused query says, is unchecked text and not in `data`.
 */
export interface DashboardDefinition {
  readonly data: DefinitionData;
  readonly unsupported: ReadonlyMap<string, RefusalCode>;
}

export interface QueryKey {
  readonly kind: KeyCondition;
  readonly id: string;
}

const refuse = (
  code: RefusalCode,
  path: string,
  use?: string,
): DefinitionRefused =>
  new DefinitionRefused(
    use === undefined ? { code, path } : { code, path, use },
  );

const has = (value: object, name: string): boolean =>
  Object.prototype.hasOwnProperty.call(value, name);
const isObject = (value: unknown): value is Json =>
  value !== null && typeof value === 'object' && !Array.isArray(value);
const isText = (value: unknown): value is string => typeof value === 'string';

function join(path: string, name: string): string {
  const shown = (PART_NAMES as readonly string[]).includes(name) ? name : '?';
  return path === '' ? shown : `${path}.${shown}`;
}

const item = (path: string, place: number): string =>
  `${path}[${String(place)}]`;

function checkOf(checks: Checks, name: string): Check {
  const check = checks[name];
  if (check === undefined) throw new Error('a part without a check');
  return check;
}

/** What `read` refused, or null; any other error is not ours to answer. */
function refusalOf(read: () => void): Refusal | null {
  try {
    read();
    return null;
  } catch (error) {
    if (error instanceof DefinitionRefused) return error.refusal;
    throw error;
  }
}

/** A definition about to be stored: ids on every tile, and every part known. */
export function checkStored(raw: unknown): DashboardDefinition {
  const { definition, refusals } = read(raw);
  const [first] = refusals;
  if (first) throw new DefinitionRefused(first);
  return definition;
}

/** A stored definition, to show: refused as a whole, or read with the tiles this version does not support. */
export function readStored(raw: unknown): DashboardDefinition {
  return read(raw).definition;
}

/** The definition, and why each tile that is not supported was refused, in their order. */
function read(raw: unknown): {
  definition: DashboardDefinition;
  refusals: Refusal[];
} {
  const { data, text } = normal(raw);
  if (!isObject(data)) throw refuse('wrong_value', '');
  if (Buffer.byteLength(text, 'utf8') > MAX_BYTES)
    throw refuse('too_large', '');
  const definition = definitionOf(data);
  const queries = definition.queries as Record<string, Json>;
  const tiles = definition.tiles as Json[];
  const ids = idsOf(tiles);

  const refusedQueries = new Map<string, Refusal>();
  for (const [name, query] of Object.entries(queries)) {
    const path = `queries.${name}`;
    const refusal = refusalOf(() => {
      const kept = queryOf(query, path);
      queries[name] = kept;
      // The schema takes conditions one at a time, so each nested one is held to it as an item of `where`.
      assertFits(
        querySchema,
        { where: queryConditions(kept as unknown as StoredQuery) },
        path,
      );
    });
    if (refusal) refusedQueries.set(name, refusal);
  }

  const unsupported = new Map<string, Refusal>();
  const used = new Set<string>();
  for (const [place, id] of ids.entries()) {
    const path = item('tiles', place);
    const tile = tiles[place] as Json;
    if (isText(tile.query)) used.add(tile.query);
    const refusal = refusalOf(() => {
      const kept = tileOf(tile, path);
      tiles[place] = kept;
      assertFits(tileSchema, kept, path);
      if (isText(kept.query) && !has(queries, kept.query))
        throw refuse('unknown_query', `${path}.query`);
    });
    if (refusal) {
      unsupported.set(id, refusal);
      continue;
    }
    const inQuery = isText(tile.query)
      ? refusedQueries.get(tile.query)
      : undefined;
    if (inQuery) unsupported.set(id, inQuery);
  }

  // A part that is not understood may use a query in a way this version cannot see, and nothing is shown from one that no
  // supported tile names. So a query nobody uses stops the whole only when every tile is understood.
  for (const name of unsupported.size > 0 ? [] : Object.keys(queries)) {
    const refusal = refusedQueries.get(name);
    if (refusal) throw new DefinitionRefused(refusal);
    if (!used.has(name)) throw refuse('unused_query', `queries.${name}`);
  }
  assertFits(definitionSchema, definition, '');
  const kept = {
    ...definition,
    queries: Object.fromEntries(
      Object.entries(queries).filter(([name]) => !refusedQueries.has(name)),
    ),
    tiles: tiles.map((tile, place) => {
      const id = ids[place] as string;
      return unsupported.has(id) ? { id } : tile;
    }),
  };
  return {
    definition: {
      data: kept as unknown as DefinitionData,
      unsupported: new Map(
        [...unsupported].map(([id, { code }]) => [id, code]),
      ),
    },
    refusals: [...unsupported.values()],
  };
}

/** Every condition of a query that was read, groups first. */
export function queryConditions(query: StoredQuery): StoredCondition[] {
  const nested = (condition: StoredCondition): StoredCondition[] => {
    const inner =
      condition.all_of ??
      condition.any_of ??
      (has(condition, 'not') ? [condition.not] : []);
    return [condition, ...(inner as StoredCondition[]).flatMap(nested)];
  };
  return query.where.flatMap(nested);
}

/** Everything a query names by its key, in the order written. `me` is no key. */
export function queryKeys(query: StoredQuery): QueryKey[] {
  return queryConditions(query).flatMap((condition) =>
    KEY_CONDITIONS.filter((kind) => has(condition, kind)).flatMap((kind) => {
      const { ids } = condition[kind] as { ids?: string[] };
      return (ids ?? []).map((id) => ({ kind, id }));
    }),
  );
}

function assertShallow(value: unknown, depth = 0): void {
  if (depth > MAX_NESTING) throw refuse('too_deep', '');
  if (value !== null && typeof value === 'object') {
    for (const item of Object.values(value)) assertShallow(item, depth + 1);
  }
}

/** `raw` as both languages read it, and its canonical text. */
function normal(raw: unknown): { data: unknown; text: string } {
  assertShallow(raw);
  try {
    const text = canonicalJson(raw);
    return { data: JSON.parse(text), text };
  } catch (error) {
    if (error instanceof CanonicalJsonError) throw refuse('not_json', '');
    throw error;
  }
}

/** The generated schema has the last word: a rule this file forgot still refuses. */
function assertFits(schema: ZodTypeAny, value: unknown, path: string): void {
  if (!schema.safeParse(value).success) throw refuse('wrong_value', path);
}

/** The id of each tile. Without a sure one a tile cannot be named, so a wrong one refuses the whole. */
function idsOf(tiles: readonly Json[]): string[] {
  const ids: string[] = [];
  tiles.forEach((tile, place) => {
    const path = join(item('tiles', place), 'id');
    if (!has(tile, 'id')) throw refuse('missing_part', path);
    if (!isText(tile.id) || !TILE_ID.test(tile.id))
      throw refuse('wrong_value', path);
    if (ids.includes(tile.id)) throw refuse('repeated', path);
    ids.push(tile.id);
  });
  return ids;
}

function bare(text: string): string {
  let start = 0;
  let end = text.length;
  while (start < end && SPACES.has(text.charAt(start))) start++;
  while (end > start && SPACES.has(text.charAt(end - 1))) end--;
  return text.slice(start, end);
}

/** Whether `text` has more than `most` characters; no need to count the letters of a text far too long. */
function isLonger(text: string, most: number): boolean {
  return (
    text.length > most &&
    (text.length > 2 * most || Array.from(text).length > most)
  );
}

function showsSomething(text: string): boolean {
  for (const letter of text) if (!HIDDEN.has(letter)) return true;
  return false;
}

const folded = (word: string): string =>
  bare(word).toLowerCase().replace(/[ -]/g, '_');

/**
 * The word of `words` that `value` is another spelling or another name of, from the contract's own lists: a name only a
 * domain pack knows is unknown.
 */
function meant(
  kind: string,
  value: string,
  words: readonly string[],
): string | undefined {
  const name = folded(value);
  const spelled = words.find((word) => folded(word) === name);
  if (spelled !== undefined) return spelled;
  const word =
    ALIAS_WORDS.get(`${kind}:${name}`) ??
    ALIAS_WORDS.get(`${kind}:${name.toUpperCase()}`);
  return word !== undefined && words.includes(word) ? word : undefined;
}

/** What one query may hold only so many of. */
class Counter {
  private conditions = 0;
  private readonly heads = new Set<string>();

  constructor(private readonly path: string) {}

  condition(): void {
    this.conditions += 1;
    if (this.conditions > MAX_CONDITIONS) throw refuse('too_many', this.path);
  }

  onlyOne(head: string, path: string): void {
    if (this.heads.has(head)) throw refuse('too_many', path);
    this.heads.add(head);
  }
}

function definitionOf(data: Json): Json {
  if (!has(data, 'schemaVersion'))
    throw refuse('missing_part', 'schemaVersion');
  if (data.schemaVersion !== SCHEMA_VERSION)
    throw refuse('unsupported_version', 'schemaVersion');
  return objectOf(data, '', {
    schemaVersion: asIs,
    title: textOf(200),
    layout: word('layout', ['grid']),
    timezone: word('timezone', ['viewer', ...TIME_ZONES]),
    weekStartsOn: word('week_start', WEEK_STARTS),
    refreshSeconds: refresh,
    queries: (value, path) => queriesOf(value, path, data.tiles),
    tiles: tilesOf,
  });
}

function tileOf(tile: Json, path: string): Json {
  if (!has(tile, 'type')) throw refuse('missing_part', `${path}.type`);
  const kind = word('tile_type', TILE_TYPES)(tile.type, `${path}.type`);
  const required: Checks = {
    type: asIs,
    title: textOf(200),
    width: word('width', TILE_WIDTHS),
    ...(kind === 'text'
      ? { text: textOf(1000, { lines: true }) }
      : { query: queryName }),
  };
  if (kind === 'table') {
    Object.assign(required, {
      columns: listOf(field(['title', ...FIELDS], 'not_offered'), 8),
      sort,
      rows: whole(1, 50),
    });
  } else if (kind === 'bar') {
    required.group_by = oneOf({
      field: field(VALUE_FIELDS, 'not_offered'),
      person_role: word('role', PERSON_ROLES),
    });
  } else if (kind === 'line') {
    required.group_by = (value, at): Json =>
      objectOf(value, at, { month: field(DATE_FIELDS, 'not_offered') });
  }
  return objectOf(tile, path, required, {
    id: asIs,
    ...(kind === 'number' ? { measure } : {}),
  });
}

function queryOf(query: Json, path: string): Json {
  const { where } = objectOf(query, path, { where: asIs });
  if (!Array.isArray(where)) throw refuse('wrong_value', `${path}.where`);
  const count = new Counter(`${path}.where`);
  return {
    where: where.map((c: unknown, i) =>
      conditionOf(c, item(`${path}.where`, i), 1, count),
    ),
  };
}

function conditionOf(
  value: unknown,
  path: string,
  depth: number,
  count: Counter,
): Json {
  count.condition();
  if (!isObject(value)) throw refuse('wrong_value', path);
  for (const name of Object.keys(value).sort()) {
    if ((NOT_OFFERED as readonly string[]).includes(name))
      throw refuse('not_offered', `${path}.${name}`);
    if (!HEADS.includes(name) && !FIELD_PARTS.includes(name))
      throw refuse('unknown_part', join(path, name));
  }
  const [head, second] = HEADS.filter((name) => has(value, name));
  if (head === undefined) throw refuse('missing_part', `${path}.field`);
  if (second !== undefined) throw refuse('misplaced', `${path}.${second}`);
  if (head === 'field') return fieldConditionOf(value, path);
  if (head === 'container' || head === 'parent') {
    if (depth > 1) throw refuse('misplaced', `${path}.${head}`);
    count.onlyOne(head, `${path}.${head}`);
  } else if (head !== 'person' && depth >= MAX_DEPTH) {
    throw refuse('too_deep', path);
  }

  const nested: Check = (inner, at) => conditionOf(inner, at, depth + 1, count);
  const group: Check = (inner, at) => {
    if (!Array.isArray(inner) || inner.length === 0)
      throw refuse('wrong_value', at);
    return inner.map((c: unknown, i) => nested(c, item(at, i)));
  };
  const ids = listOf(textOf(200, { shows: false }), 20);
  const people: Check = (inner, at) => {
    const keys = ids(inner, at);
    // The record query reads "me" in any capitals as whoever asks: under ids it would be somebody else for each reader.
    const asker = keys.findIndex((key) => key.toLowerCase() === 'me');
    if (asker !== -1) throw refuse('misplaced', item(at, asker), 'is');
    return keys;
  };
  const checks: Checks = {
    person: keyed(
      { is: me, ids: people, missing: flag },
      { role: word('role', PERSON_ROLES) },
    ),
    container: keyed({ ids }),
    parent: keyed({ ids, missing: flag }),
    all_of: group,
    any_of: group,
    not: nested,
  };
  return objectOf(value, path, { [head]: checkOf(checks, head) });
}

function fieldConditionOf(value: Json, path: string): Json {
  const name = field(FIELDS, 'misplaced')(value.field, `${path}.field`);
  const said = FIELD_PARTS.filter((part) => has(value, part));
  const allowed = said.includes('missing')
    ? ['missing']
    : VALUE_FIELDS.includes(name)
      ? ['in']
      : ['from', 'to'];
  const stray = said.find((part) => !allowed.includes(part));
  if (stray !== undefined) throw refuse('misplaced', `${path}.${stray}`);
  if (said.length === 0)
    throw refuse('missing_part', join(path, allowed.at(0) ?? 'in'));
  const bound = (CALENDAR_DATE_FIELDS as readonly string[]).includes(name)
    ? dayBound
    : (MOMENT_FIELDS as readonly string[]).includes(name)
      ? momentBound
      : numberBound;
  const entry = has(FIXED_VALUES, name)
    ? word(name, FIXED_VALUES[name as FixedField])
    : textOf(200);
  const checks: Checks = {
    in: listOf(entry, 100),
    from: bound,
    to: bound,
    missing: flag,
  };
  const kept: Json = Object.fromEntries(
    said.map((part) => [
      part,
      checkOf(checks, part)(value[part], `${path}.${part}`),
    ]),
  );
  if (isReversed(kept.from, kept.to)) throw refuse('wrong_value', `${path}.to`);
  return { field: name, ...kept };
}

/**
 * Plain text of at most `most` characters, spelled as it is stored; with `lines` it may hold line feeds, one or two in a
 * row. Without `shows` it may be all characters nobody sees, as a key may.
 */
function textOf(
  most: number,
  { lines = false, shows = true } = {},
): (value: unknown, path: string) => string {
  return (value, path) => {
    if (
      !isText(value) ||
      (lines ? REFUSED_BESIDE_LINE_FEEDS : REFUSED_CHARACTERS).test(value) ||
      value === '' ||
      bare(value) !== value ||
      STRAY_LINE_FEEDS.test(value) ||
      (shows && !showsSomething(value))
    )
      throw refuse('wrong_value', path);
    if (isLonger(value, most)) throw refuse('too_long', path);
    return value;
  };
}

function objectOf(
  value: unknown,
  path: string,
  required: Checks,
  optional: Checks = {},
): Json {
  if (!isObject(value)) throw refuse('wrong_value', path);
  const checks = new Map(Object.entries({ ...required, ...optional }));
  // The order canonical JSON has, which is the order Python meets them in.
  for (const name of Object.keys(value).sort()) {
    if (!checks.has(name)) throw refuse('unknown_part', join(path, name));
  }
  for (const name of Object.keys(required)) {
    if (!has(value, name)) throw refuse('missing_part', join(path, name));
  }
  return Object.fromEntries(
    [...checks]
      .filter(([name]) => has(value, name))
      .map(([name, check]) => [name, check(value[name], join(path, name))]),
  );
}

/** An object with exactly one of `choices`, beside `fixed`. */
function oneOf(
  choices: Checks,
  fixed: Checks = {},
): (value: unknown, path: string) => Json {
  const names = Object.keys(choices);
  const [first = ''] = names;
  return (value, path) => {
    const kept = objectOf(
      value,
      path,
      fixed,
      Object.fromEntries(names.map((name) => [name, asIs])),
    );
    const [said, second] = names.filter((name) => has(kept, name));
    if (said === undefined) throw refuse('missing_part', join(path, first));
    if (second !== undefined) throw refuse('misplaced', join(path, second));
    return {
      ...kept,
      [said]: checkOf(choices, said)(kept[said], join(path, said)),
    };
  };
}

/** Exactly one of `choices`; or, where a key was taken out, the mark of that and whichever keys stayed. */
function keyed(
  choices: Checks,
  fixed: Checks = {},
): (value: unknown, path: string) => Json {
  const whole = oneOf(choices, fixed);
  return (value, path) => {
    if (!isObject(value) || !has(value, 'removed')) return whole(value, path);
    if (Object.keys(choices).some((name) => name !== 'ids' && has(value, name)))
      throw refuse('misplaced', join(path, 'removed'));
    return objectOf(
      value,
      path,
      { ...fixed, removed: takenOut },
      { ids: checkOf(choices, 'ids') },
    );
  };
}

function takenOut(value: unknown, path: string): true {
  if (value !== true) throw refuse('wrong_value', path);
  return true;
}

function listOf(
  entryOf: (value: unknown, path: string) => string,
  most: number,
): (value: unknown, path: string) => string[] {
  return (value, path) => {
    if (!Array.isArray(value) || value.length === 0)
      throw refuse('wrong_value', path);
    if (value.length > most) throw refuse('too_many', path);
    const kept = new Set<string>();
    value.forEach((raw: unknown, place) => {
      const entry = entryOf(raw, item(path, place));
      if (kept.has(entry)) throw refuse('repeated', item(path, place));
      kept.add(entry);
    });
    return [...kept];
  };
}

function queriesOf(value: unknown, path: string, tiles: unknown): Json {
  // Whatever is written here: a page of notes needs a tile that shows records, not a query nothing uses.
  if (
    Array.isArray(tiles) &&
    tiles.length > 0 &&
    tiles.every(
      (tile) => isObject(tile) && has(tile, 'type') && tile.type === 'text',
    )
  )
    throw refuse('missing_part', path);
  if (!isObject(value) || Object.keys(value).length === 0)
    throw refuse('wrong_value', path);
  const names = Object.keys(value).sort();
  if (!names.every((name) => NAME.test(name)))
    throw refuse('wrong_value', `${path}.?`);
  if (names.length > 12) throw refuse('too_many', path);
  for (const name of names) {
    if (!isObject(value[name])) throw refuse('wrong_value', `${path}.${name}`);
  }
  return { ...value };
}

function tilesOf(value: unknown, path: string): unknown[] {
  if (!Array.isArray(value) || value.length === 0)
    throw refuse('wrong_value', path);
  if (value.length > 12) throw refuse('too_many', path);
  value.forEach((tile, place) => {
    if (!isObject(tile)) throw refuse('wrong_value', item(path, place));
  });
  return [...(value as unknown[])];
}

/** Checked elsewhere. */
function asIs(value: unknown): unknown {
  return value;
}

function word(
  kind: string,
  words: readonly string[],
): (value: unknown, path: string) => string {
  return (value, path) => {
    if (!isText(value)) throw refuse('wrong_value', path);
    if (words.includes(value)) return value;
    const use = meant(kind, value, words);
    throw refuse(
      use === undefined ? 'wrong_value' : 'not_canonical',
      path,
      use,
    );
  };
}

/** A field of `words`. What names something by key is not one: `keyCode` says so. */
function field(
  words: readonly string[],
  keyCode: RefusalCode,
): (value: unknown, path: string) => string {
  const known = word('field', words);
  return (value, path) => {
    if (isText(value)) {
      if ((KEY_CONDITIONS as readonly string[]).includes(value)) {
        throw refuse(
          keyCode,
          path,
          keyCode === 'misplaced' ? value : undefined,
        );
      }
      if (
        (NOT_OFFERED as readonly string[]).includes(value) ||
        value.includes('/')
      )
        throw refuse('not_offered', path);
    }
    return known(value, path);
  };
}

function measure(value: unknown, path: string): Json {
  return objectOf(value, path, {
    op: word('op', MEASURE_OPS),
    field: field(NUMBER_FIELDS, 'not_offered'),
  });
}

function queryName(value: unknown, path: string): string {
  if (!isText(value) || !NAME.test(value)) throw refuse('wrong_value', path);
  return value;
}

function sortable(value: string): boolean {
  const found = SORT.exec(value);
  return (
    found !== null &&
    (found[1] === undefined || RANGE_FIELDS.includes(found[1]))
  );
}

function sort(value: unknown, path: string): string {
  if (!isText(value)) throw refuse('wrong_value', path);
  if (sortable(value)) return value;
  const named = SORT.exec(value)?.[1];
  if (named !== undefined && (NOT_OFFERED as readonly string[]).includes(named))
    throw refuse('not_offered', path);
  const use = value.toLowerCase().split(' ').filter(Boolean).join(' ');
  throw sortable(use)
    ? refuse('not_canonical', path, use)
    : refuse('wrong_value', path);
}

function whole(
  least: number,
  most: number,
): (value: unknown, path: string) => number {
  return (value, path) => {
    if (
      typeof value !== 'number' ||
      !Number.isInteger(value) ||
      value < least ||
      value > most
    ) {
      throw refuse('wrong_value', path);
    }
    return value;
  };
}

function refresh(value: unknown, path: string): number | null {
  return value === null ? null : whole(60, 3600)(value, path);
}

function flag(value: unknown, path: string): boolean {
  if (typeof value !== 'boolean') throw refuse('wrong_value', path);
  return value;
}

function me(value: unknown, path: string): 'me' {
  if (value !== 'me') throw refuse('wrong_value', path);
  return value;
}

function numberBound(value: unknown, path: string): number {
  if (typeof value !== 'number' || Math.abs(value) > Number.MAX_SAFE_INTEGER)
    throw refuse('wrong_value', path);
  return value;
}

/** A bound on a day of the calendar. An instant is a day off there for a person far from Greenwich. */
function dayBound(value: unknown, path: string): string {
  if (isText(value) && value.startsWith('now') && RELATIVE.test(value))
    throw refuse('not_offered', path, 'today');
  return momentBound(value, path);
}

function momentBound(value: unknown, path: string): string {
  if (isText(value) && RELATIVE.test(value)) {
    const use = value.replace(ZERO_OFFSET, '').replace(LEADING_ZEROS, '$1');
    if (use !== value) throw refuse('not_canonical', path, use);
    return value;
  }
  if (isText(value) && isDay(value)) return value;
  return word('calendar_word', CALENDAR_WORDS)(value, path);
}

/** Two numbers or two written days the wrong way round. A relative bound moves, so it is compared with nothing. */
function isReversed(low: unknown, high: unknown): boolean {
  if (typeof low === 'number' && typeof high === 'number') return low > high;
  return (
    isText(low) && isText(high) && DAY.test(low) && DAY.test(high) && low > high
  );
}

function isDay(value: string): boolean {
  const found = DAY.exec(value);
  if (found === null) return false;
  const [year, month, day] = found.slice(1).map(Number) as [
    number,
    number,
    number,
  ];
  const leap = year % 4 === 0 && (year % 100 !== 0 || year % 400 === 0);
  const days = [31, leap ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][
    month - 1
  ];
  return year >= 1 && days !== undefined && day >= 1 && day <= days;
}
