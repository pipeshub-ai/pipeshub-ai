/**
 * The write of the way back to MongoDB (the reverse copy, the reverse follower and the carriers' restore): documents rebuilt from
 * PostgreSQL written over the ones with their ids.
 *
 * A unique value may have changed hands in PostgreSQL (somebody took the e-mail address another person gave up, a group was deleted and
 * made again), and MongoDB still holds it under the document that had it: deleted since, or alive with another value. No order of the
 * writes avoids that (two documents may have exchanged values), so a write that is refused is settled: the document in the way is read
 * again together with the refused one, taken out, and both are written as PostgreSQL has them now.
 */
import {
  MongoBulkWriteError,
  type Collection,
  type Document,
  type ObjectId,
} from 'mongodb';
import { idKey, idString } from './mongo-read';

type Id = ObjectId | string;

export interface ReplaceOp {
  replaceOne: { filter: { _id: Id }; replacement: Document; upsert: true };
}

export interface RowsNow {
  /** These documents as PostgreSQL has them, all read at one moment; one that is gone is left out. */
  current(ids: Id[]): Promise<ReplaceOp[]>;
  /** Ids (`idString`) of the documents the copy left out: PostgreSQL never held them, so they stay whatever they hold. */
  refused(): Promise<ReadonlySet<string>>;
  /**
   * Called before these documents are taken out of MongoDB. When this write then fails or is killed they may be missing there, so
   * whoever writes again must write them too, though nothing about them has changed.
   */
  owe(ids: Id[]): Promise<void>;
}

const DUPLICATE_KEY = 11000;
/** The server also says the index's key by itself, but the driver keeps only this sentence of a bulk write's error. */
const REFUSING_INDEX = / index: (.+?)(?: collation: \{.*\})? dup key: /;

interface Refused {
  op: ReplaceOp;
  index: string;
}

const idOf = (op: ReplaceOp): Id => op.replaceOne.filter._id;

/** Writes them all and returns the ones a unique index refused. Any other error is thrown. */
async function tryWrite(col: Collection, ops: ReplaceOp[]): Promise<Refused[]> {
  try {
    await col.bulkWrite(ops as never[], { ordered: false });
    return [];
  } catch (e) {
    if (!(e instanceof MongoBulkWriteError) || e.result.getWriteConcernError())
      throw e;
    const refused: Refused[] = [];
    for (const w of [e.writeErrors].flat()) {
      const op = ops[w.index];
      const index = REFUSING_INDEX.exec(w.errmsg ?? '')?.[1];
      if (w.code !== DUPLICATE_KEY || !op || !index) throw e;
      refused.push({ op, index });
    }
    if (!refused.length) throw e;
    return refused;
  }
}

const valueAt = (doc: unknown, path: string): unknown =>
  path
    .split('.')
    .reduce<unknown>(
      (v, key) => (v as Record<string, unknown> | null | undefined)?.[key],
      doc,
    );

/** The document that holds what `op` was refused for (none: it has been written over since). */
async function holderOf(
  col: Collection,
  indexes: Document[],
  { op, index }: Refused,
): Promise<Id | null> {
  const ix = indexes.find((i) => i.name === index);
  if (!ix) return null;
  const same = Object.keys(ix.key as object).map((field) => ({
    // a unique index counts a missing field as null, and so does this query
    [field]: { $eq: valueAt(op.replaceOne.replacement, field) ?? null },
  }));
  const holder = await col.findOne(
    {
      $and: [
        ...same,
        { _id: { $ne: idOf(op) } },
        (ix.partialFilterExpression as Document | undefined) ?? {},
      ],
    } as never,
    {
      projection: { _id: 1 },
      ...(ix.collation ? { collation: ix.collation as never } : {}),
    },
  );
  return holder?._id ?? null;
}

/** Writes them all. Returns how many documents were in the way that PostgreSQL no longer has: they are gone from MongoDB. */
export async function writeOver(
  col: Collection,
  ops: ReplaceOp[],
  rows: RowsNow,
): Promise<number> {
  if (!ops.length) return 0;
  let refused = await tryWrite(col, ops);
  if (!refused.length) return 0;
  const indexes = await col.indexes();
  const stay = await rows.refused();
  let written = new Set<string>();
  let unexplained = 0;
  let removed = 0;
  while (refused.length) {
    const inTheWay = new Map<string, Id>();
    for (const r of refused) {
      const holder = await holderOf(col, indexes, r);
      if (holder === null) continue;
      const id = idString(holder);
      const what = `${col.collectionName}: ${id} holds the value of the unique index ${r.index} that ${idString(idOf(r.op))} has in PostgreSQL`;
      // the list of the copy has the text of an id alone
      if (stay.has(id.toLowerCase()))
        throw new Error(
          `${what}, and stays in MongoDB because the copy left it out: change or remove it there, then run this again`,
        );
      // it was written from the same read that this one was refused in: PostgreSQL itself holds the value twice
      if (written.has(idKey(holder)))
        throw new Error(
          `${what}, where both have it: MongoDB can hold only one. Change one of them, then run this again`,
        );
      inTheWay.set(idKey(holder), holder);
    }
    // written over between the refusal and the look for it: once more, but not for ever
    if (!inTheWay.size && ++unexplained > 5)
      throw new Error(
        `${col.collectionName}: a unique index (${refused[0]?.index ?? ''}) refuses a document, and no document was found in its way`,
      );
    const now = await rows.current([
      ...refused.map((r) => idOf(r.op)),
      ...inTheWay.values(),
    ]);
    const keys = now.map((op) => idKey(idOf(op)));
    if (inTheWay.size) {
      await rows.owe([...inTheWay.values()]);
      await col.deleteMany({ _id: { $in: [...inTheWay.values()] } } as never);
      const kept = new Set(keys);
      for (const key of inTheWay.keys()) if (!kept.has(key)) removed += 1;
    }
    refused = now.length ? await tryWrite(col, now) : [];
    const again = new Set(refused.map((r) => idKey(idOf(r.op))));
    written = new Set(keys.filter((key) => !again.has(key)));
  }
  return removed;
}
