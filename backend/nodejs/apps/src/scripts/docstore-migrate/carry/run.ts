/**
 * The carriers' steps in a move (R45-CARRY): the copy after the generic one, the follower's events, the verify, the resync after
 * a lost resume token, the rollback and the reset. Every step runs a carrier's store group as one unit; the MongoDB side goes
 * through `CarryMongo`, so the same steps run against a fake in the unit tests.
 */
import { ObjectId, type Db } from 'mongodb';
import type { Tx as KernelTx } from '../../../libs/db';
import { CARRIERS, carriedSources } from './index';
import { clearKeys } from './keymap';
import { canonicalText, setOwn, sourceDoc } from './plain';
import { idFilter, idKey } from '../mongo-read';
import { writeOver, type ReplaceOp } from '../write-over';
import type {
  Carrier,
  CarryFilter,
  CarryMongo,
  Doc,
  Restored,
  SourceDoc,
  SourceRead,
} from './types';

/** How a migration step reaches PostgreSQL: a unit of the import login. */
export type CarryPg = <T>(
  fn: (k: KernelTx) => Promise<T>,
  write: boolean,
) => Promise<T>;

const BATCH = 500;

const readOf = (c: Carrier, collection: string): SourceRead =>
  c.reads?.[collection] ?? {};

const mongoId = (id: string, oid: boolean): ObjectId | string =>
  oid ? new ObjectId(id) : id;

const SCALAR = new Set(['string', 'number', 'boolean']);

/** A value of a filter's `$in` as MongoDB is sent it. */
export type FilterValue = string | number | boolean | ObjectId;

/**
 * The MongoDB query of a `CarryFilter` (null: a field has no values, so nothing matches and no query is sent). Refuses a key that
 * is not a plain top-level field name and any value that is not a scalar, so a filter can only ever be equality on fields. On `_id`
 * and the read's `idPaths`, which may hold an ObjectId that the carriers read as lower-case hex, a 24-hex value matches both the
 * text and the ObjectId.
 */
export function filterQuery(
  filter: CarryFilter,
  read: SourceRead = {},
): Record<string, { $in: FilterValue[] }> | null {
  const ids = new Set(['_id', ...(read.idPaths ?? [])]);
  const out: Record<string, { $in: FilterValue[] }> = {};
  // checked as untyped: a filter can be built from document values at run time
  for (const [field, cond] of Object.entries(
    filter as Record<string, unknown>,
  )) {
    if (!field || field.startsWith('$') || field.includes('.'))
      throw new Error(
        `a carrier filter takes top-level field names only: ${JSON.stringify(field)}`,
      );
    const keys = cond && typeof cond === 'object' ? Object.keys(cond) : [];
    const vals = (cond as { $in?: unknown } | null)?.$in;
    if (keys.length !== 1 || keys[0] !== '$in' || !Array.isArray(vals))
      throw new Error(`a carrier filter takes {$in: [values]} only: ${field}`);
    if (!vals.every((v) => SCALAR.has(typeof v)))
      throw new Error(`a carrier filter takes plain values only: ${field}`);
    if (!vals.length) return null;
    setOwn(out, field, {
      $in: (vals as Array<string | number | boolean>).flatMap((v) => {
        const oid = typeof v === 'string' && ids.has(field) ? idFilter(v) : v;
        return oid === v ? [v] : [v, oid];
      }),
    });
  }
  return out;
}

/** `CarryMongo` on a MongoDB database (or one opened at its first read, so a step that reads nothing never opens it). */
export function mongoCarry(source: Db | (() => Db)): CarryMongo {
  const db = {
    collection: (name: string) =>
      (typeof source === 'function' ? source() : source).collection(name),
  };
  async function* read(
    collection: string,
    query: Record<string, unknown>,
    r: SourceRead,
  ): AsyncIterable<SourceDoc> {
    const projection = r.pick
      ? Object.fromEntries(r.pick.map((p) => [p, 1]))
      : undefined;
    const cursor = db
      .collection(collection)
      .find(query, projection ? { projection } : {});
    if (r.order === 'id') cursor.sort({ _id: 1 });
    for await (const raw of cursor) yield sourceDoc(raw, collection, r);
  }
  return {
    scan: (collection, r = {}) => read(collection, {}, r),
    async *find(collection, filter, r = {}) {
      const query = filterQuery(filter, r);
      if (query) yield* read(collection, query, r);
    },
    async replace(collection, docs, all) {
      const opOf = (d: SourceDoc): ReplaceOp => ({
        replaceOne: {
          filter: { _id: mongoId(d.id, d.oid) },
          replacement: d.doc,
          upsert: true,
        },
      });
      const known = new Map(all.map((d) => [idKey(mongoId(d.id, d.oid)), d]));
      let removed = 0;
      for (let i = 0; i < docs.length; i += BATCH)
        removed += await writeOver(
          db.collection(collection),
          docs.slice(i, i + BATCH).map(opOf),
          {
            current: (ids) =>
              Promise.resolve(
                ids.flatMap((id) => known.get(idKey(id)) ?? []).map(opOf),
              ),
            // a carrier stops the copy at a document it refuses, so there is none to keep
            refused: () => Promise.resolve(new Set<string>()),
            // every restore compares the whole group, so the next one finds what is missing
            owe: () => Promise.resolve(),
          },
        );
      return removed;
    },
    async update(collection, ops) {
      if (!ops.length) return;
      await db.collection(collection).bulkWrite(
        ops.map((o) => ({
          updateOne: {
            filter: { _id: mongoId(o.id, o.oid) } as never,
            update: {
              ...(Object.keys(o.set).length ? { $set: o.set } : {}),
              ...(o.unset.length
                ? { $unset: Object.fromEntries(o.unset.map((p) => [p, ''])) }
                : {}),
            },
          },
        })),
        { ordered: false },
      );
    },
    async remove(collection, ids) {
      if (!ids.length) return 0;
      const r = await db.collection(collection).deleteMany({
        _id: { $in: ids.map((i) => mongoId(i.id, i.oid)) },
      } as never);
      return r.deletedCount;
    },
  };
}

/**
 * The documents the copy refused whole, out of `ids`: a refusal names its document by the document's id (lower case); the refusal of a
 * part of one (a member, `<id>.members[i]`) is not the document's. The one rule writeWithDocuments, the resync's rewrite and the verify
 * share, so a refused document never has carried fields and is never expected to.
 */
export const refusedWhole = (
  ids: Iterable<string>,
  refusals: ReadonlySet<string>,
): Set<string> =>
  new Set([...ids].filter((id) => refusals.has(id.toLowerCase())));

/** The source ids (lower case) of the collection's refusals as the copy recorded them (`platform.docstore_refused`). */
async function refusalsOf(
  k: KernelTx,
  collection: string,
): Promise<Set<string>> {
  const { rows } = await k.query<{ s: string }>(
    `/* pipeshub:migrate.carry_refusals */ SELECT source_id AS s FROM platform.docstore_refused WHERE collection = $1`,
    [collection],
  );
  return new Set(rows.map((r) => r.s.toLowerCase()));
}

/** The collection's fields are written with its documents (`withDocument`), not by the carrier's own step. */
const withDocument = (c: Carrier, collection: string): boolean =>
  c.withDocument === true && !c.collections.includes(collection);

/**
 * In the unit that wrote these documents of a mapped collection: the fields `withDocument` carriers keep of them. `skipped`: ids
 * (lower-case) of documents the importer did not take, whose fields have no row to hang on.
 */
export async function writeWithDocuments(
  k: KernelTx,
  mongo: CarryMongo,
  collection: string,
  raw: readonly Doc[],
  skipped: ReadonlySet<string> = new Set(),
  carriers: readonly Carrier[] = CARRIERS,
): Promise<void> {
  for (const c of carriers) {
    if (!withDocument(c, collection) || !(c.fields[collection] ?? []).length)
      continue;
    const read = raw.map((d) =>
      sourceDoc(d, collection, readOf(c, collection)),
    );
    const out = refusedWhole(
      read.map((d) => d.id),
      skipped,
    );
    const docs = read.filter((d) => !out.has(d.id));
    // a document the importer skips has no rows now (the follower and a repair removed them in this unit): its fields go too. A
    // skip of part of a document (a member, reported as `<id>.members[i]`) is not one of these ids and removes nothing.
    const gone = [
      ...refusedWhole(
        read.map((d) => d.id),
        skipped,
      ),
    ];
    const bad = docs.find((d) => d.refused);
    if (bad)
      throw new Error(
        `${bad.refused ?? ''}: nothing of this batch was written; correct the document, then run again`,
      );
    if (gone.length) await c.remove(k, collection, gone, mongo);
    if (docs.length) await c.write(k, collection, docs, mongo);
  }
}

/** In the unit that removed these documents' rows: the fields `withDocument` carriers keep of them go too. */
export async function removeWithDocuments(
  k: KernelTx,
  mongo: CarryMongo,
  collection: string,
  ids: readonly string[],
  carriers: readonly Carrier[] = CARRIERS,
): Promise<void> {
  if (!ids.length) return;
  for (const c of carriers)
    if (withDocument(c, collection) && (c.fields[collection] ?? []).length)
      await c.remove(k, collection, [...ids], mongo);
}

/** Carriers that read any of the collections named (all of them without a list). */
export const carriersFor = (only?: readonly string[]): Carrier[] =>
  only
    ? CARRIERS.filter((c) => carriedSources(c).some((s) => only.includes(s)))
    : [...CARRIERS];

/** Copies every carrier's documents (insert or replace: a repeated copy converges). Returns documents read per carrier and collection. */
export async function copyCarried(
  pg: CarryPg,
  mongo: CarryMongo,
  carriers: readonly Carrier[],
  log: (event: string, data?: Record<string, unknown>) => void = () =>
    undefined,
  withDocuments = false,
): Promise<Record<string, number>> {
  const out: Record<string, number> = {};
  for (const c of carriers)
    for (const coll of carriedSources(c)) {
      // copied with the documents, except when the carrier's rows are written again on their own (a resync)
      if (withDocument(c, coll) && !withDocuments) continue;
      // fields written with their documents: a document the copy refused has none, so a rewrite leaves it out too
      const refusals = withDocument(c, coll)
        ? await pg((k) => refusalsOf(k, coll), false)
        : new Set<string>();
      let n = 0;
      let batch: SourceDoc[] = [];
      const flush = async (): Promise<void> => {
        const docs = batch;
        batch = [];
        if (docs.length) await pg((k) => c.write(k, coll, docs, mongo), true);
      };
      for await (const d of mongo.scan(coll, readOf(c, coll))) {
        // before the read's own refusal: the copy took none of a refused document, so a field it cannot read stops nothing
        if (refusedWhole([d.id], refusals).size) continue;
        if (d.refused)
          throw new Error(
            `${d.refused}: nothing more was copied; correct the document, then copy again`,
          );
        batch.push(d);
        n += 1;
        if (batch.length >= BATCH) await flush();
      }
      await flush();
      out[`${c.name}:${coll}`] = n;
      log('carried', { carrier: c.name, collection: coll, documents: n });
    }
  return out;
}

/** The follower's events for one collection: the documents written (raw, as the change stream gave them) and the ids removed. */
export async function applyCarried(
  pg: CarryPg,
  mongo: CarryMongo,
  collection: string,
  upserts: Doc[],
  deletes: string[],
  carriers: readonly Carrier[] = CARRIERS,
): Promise<void> {
  if (!upserts.length && !deletes.length) return;
  for (const c of carriers) {
    if (!carriedSources(c).includes(collection)) continue;
    const docs = withDocument(c, collection)
      ? []
      : upserts.map((raw) => sourceDoc(raw, collection, readOf(c, collection)));
    const bad = docs.find((d) => d.refused);
    if (bad)
      throw new Error(
        `${bad.refused ?? ''}: the follower stopped; correct the document, then run follow again`,
      );
    await pg(async (k) => {
      if (deletes.length) await c.remove(k, collection, deletes, mongo);
      if (docs.length) await c.write(k, collection, docs, mongo);
    }, true);
  }
}

/** The follower's accounts written or removed in one batch (`users` ids): each carrier with the hook follows them in its own unit. */
export async function accountsChangedCarried(
  pg: CarryPg,
  mongo: CarryMongo,
  userIds: string[],
  carriers: readonly Carrier[] = CARRIERS,
): Promise<void> {
  if (!userIds.length) return;
  for (const c of carriers) {
    const hook = c.accountsChanged?.bind(c);
    if (hook) await pg((k) => hook(k, mongo, userIds), true);
  }
}

export interface CarryVerify {
  carrier: string;
  collection: string;
  /** Entries the documents call for, and rows found. */
  expected: number;
  actual: number;
  /** Keys only: a carried value (a wrapped key, a sealed manifest) is never put in a report. */
  missing: string[];
  extra: string[];
  differing: Array<{ key: string; fields: string[] }>;
  /** Two documents that call for the same row. */
  duplicates: string[];
  /** Listed transforms applied, by name. */
  transforms: Record<string, number>;
  /** A document the carrier refuses (the copy would refuse it too). */
  refused: string[];
  ok: boolean;
}

const MAX_LISTED = 50;

/** The top-level fields whose canonical text differs (the names only). */
function differingFields(a: unknown, b: unknown): string[] {
  const ao = a !== null && typeof a === 'object' ? (a as Doc) : { '': a };
  const bo = b !== null && typeof b === 'object' ? (b as Doc) : { '': b };
  const keys = new Set([...Object.keys(ao), ...Object.keys(bo)]);
  return [...keys]
    .filter((k) => canonicalText(ao[k]) !== canonicalText(bo[k]))
    .sort();
}

/** Compares what the documents call for with what PostgreSQL holds, carrier by carrier and collection by collection. */
export async function verifyCarried(
  pg: CarryPg,
  mongo: CarryMongo,
  carriers: readonly Carrier[],
): Promise<CarryVerify[]> {
  const out: CarryVerify[] = [];
  for (const c of carriers)
    for (const coll of carriedSources(c)) {
      const want = new Map<string, unknown>();
      const transforms: Record<string, number> = {};
      const duplicates: string[] = [];
      const refused: string[] = [];
      const note = (t: string): void => {
        transforms[t] = (transforms[t] ?? 0) + 1;
      };
      // the fields of a document the copy refused are not expected (writeWithDocuments never writes them)
      const refusals = withDocument(c, coll)
        ? await pg((k) => refusalsOf(k, coll), false)
        : new Set<string>();
      for await (const d of mongo.scan(coll, readOf(c, coll))) {
        if (refusedWhole([d.id], refusals).size) continue;
        if (d.refused) {
          refused.push(d.refused);
          continue;
        }
        let entries: Array<[string, unknown]>;
        try {
          entries = c.expected(coll, d, note);
        } catch (e) {
          refused.push(e instanceof Error ? e.message : String(e));
          continue;
        }
        for (const [key, value] of entries) {
          if (want.has(key)) duplicates.push(key);
          want.set(key, value);
        }
      }
      const have = await pg((k) => c.actual(k, coll), false);
      const missing: string[] = [];
      const differing: Array<{ key: string; fields: string[] }> = [];
      for (const [key, value] of want) {
        if (!have.has(key)) missing.push(key);
        else if (canonicalText(value) !== canonicalText(have.get(key)))
          differing.push({
            key,
            fields: differingFields(value, have.get(key)),
          });
      }
      const extra = [...have.keys()].filter((k) => !want.has(k));
      out.push({
        carrier: c.name,
        collection: coll,
        expected: want.size,
        actual: have.size,
        missing: missing.slice(0, MAX_LISTED),
        extra: extra.slice(0, MAX_LISTED),
        differing: differing.slice(0, MAX_LISTED),
        duplicates: duplicates.slice(0, MAX_LISTED),
        transforms,
        refused: refused.slice(0, MAX_LISTED),
        ok:
          !missing.length &&
          !extra.length &&
          !differing.length &&
          !duplicates.length &&
          !refused.length,
      });
    }
  for (const c of carriers) {
    if (!c.check) continue;
    const problems = await pg(
      (k) => (c.check as NonNullable<Carrier['check']>)(k, mongo),
      false,
    );
    out.push({
      carrier: c.name,
      collection: '(check)',
      expected: 0,
      actual: 0,
      missing: [],
      extra: [],
      differing: [],
      duplicates: [],
      transforms: {},
      refused: problems.slice(0, MAX_LISTED),
      ok: problems.length === 0,
    });
  }
  return out;
}

/** Rollback: every carried collection written back from PostgreSQL. Run after the generic reverse (which rewrites whole documents). */
export async function restoreCarried(
  pg: CarryPg,
  mongo: CarryMongo,
  carriers: readonly Carrier[],
  log: (event: string, data?: Record<string, unknown>) => void = () =>
    undefined,
): Promise<Record<string, Restored>> {
  const out: Record<string, Restored> = {};
  for (const c of carriers)
    for (const coll of carriedSources(c)) {
      out[`${c.name}:${coll}`] = await pg(
        (k) => c.restore(k, coll, mongo),
        true,
      );
      log('reversed', {
        carrier: c.name,
        collection: coll,
        ...out[`${c.name}:${coll}`],
      });
    }
  return out;
}

/**
 * After a rollback has handed the store back to MongoDB: every carrier lets go of what only the move held. A carrier that fails does not
 * stop the others or undo the rollback (MongoDB is already the store); the ones that failed are returned, with why (none when all let go).
 * `fail` (tests) makes every carrier with the step fail before it runs.
 */
export async function releaseCarried(
  pg: CarryPg,
  carriers: readonly Carrier[] = CARRIERS,
  fail = false,
): Promise<Array<{ name: string; why: string }>> {
  const failed: Array<{ name: string; why: string }> = [];
  for (const c of carriers) {
    const release = c.released?.bind(c);
    if (!release) continue;
    try {
      if (fail) throw new Error('injected: the carrier did not let go');
      await pg((k) => release(k), true);
    } catch (e) {
      failed.push({
        name: c.name,
        why: e instanceof Error ? e.message : String(e),
      });
    }
  }
  return failed;
}

/** Removes everything the carriers wrote and the whole key map (reset; a resync clears its carriers before copying again). */
export async function clearCarried(
  k: KernelTx,
  carriers: readonly Carrier[] = CARRIERS,
  keys = true,
): Promise<void> {
  for (const c of [...carriers].reverse()) await c.clear(k);
  if (keys) await clearKeys(k);
}

/** After a lost resume token: the carriers' rows are written again from what MongoDB holds now (rows of removed documents go). */
export async function resyncCarried(
  pg: CarryPg,
  mongo: CarryMongo,
  carriers: readonly Carrier[] = CARRIERS,
): Promise<void> {
  for (const c of carriers) {
    await pg((k) => c.clear(k), true);
    await copyCarried(pg, mongo, [c], undefined, true);
  }
}
