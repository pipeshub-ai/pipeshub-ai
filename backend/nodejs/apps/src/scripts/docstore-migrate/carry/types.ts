/**
 * Carriers (R45-CARRY, ADR-DOCMIG-01 amendment): the copy of data whose PostgreSQL form is not one row per document in the
 * generic mapping's sense. A carrier owns one store group as a unit (copy, follow with deletes, verify, rollback, reset) and
 * says which held collections and held fields it carries; a held collection a carrier carries is no longer held.
 *
 * A carrier sees documents as `SourceDoc`s (the `_id` apart, the rest as plain values: `plain.ts`), writes its rows inside a
 * unit of the import login, and compares by keys of its own: what PostgreSQL must hold for each document (`expected`) against
 * what it holds (`actual`), as canonical text, so a field it drops is a difference and never a silent loss.
 */
import type { Tx as KernelTx } from '../../../libs/db';

export type Doc = Record<string, unknown>;

/** A source document: its `_id` as text (an ObjectId as lower-case hex, `oid` set) and the rest of it as plain values. */
export interface SourceDoc {
  id: string;
  oid: boolean;
  doc: Doc;
  /** Set when the document cannot be carried as it is (a BSON value the store does not keep): why, with the path. */
  refused?: string;
  /** With `oids` read: where the document held an ObjectId (now its lower-case hex), as path segments. */
  oidPaths?: DocPath[];
}

/** A place in a document: keys and array positions. */
export type DocPath = Array<string | number>;

/**
 * A filtered read: top-level fields, each equal to one of its values, all fields together (AND). Values are plain scalars; a field
 * with no values matches nothing. Operator-shaped keys or values are refused (`filterQuery`).
 */
export type CarryFilter = Readonly<
  Record<string, { $in: ReadonlyArray<string | number | boolean> }>
>;

/** The MongoDB side a carrier reads and, at a rollback, writes. A fake implements it in the unit tests. */
export interface CarryMongo {
  /** Every document of the collection, read as `sourceDoc` reads it (with `pick`: only those fields and `_id`). */
  scan(collection: string, read?: SourceRead): AsyncIterable<SourceDoc>;
  /** The documents of the collection that match `filter`, read as `scan` reads them (for carriers whose rows depend on other documents). */
  find(
    collection: string,
    filter: CarryFilter,
    read?: SourceRead,
  ): AsyncIterable<SourceDoc>;
  /**
   * Writes whole documents by `_id` (insert or replace). `all`: every document the collection is to hold; `docs` may be only
   * those that changed. One that holds a unique value of `docs` in MongoDB is written as it stands there, or removed when it is not among them;
   * returns how many were removed.
   */
  replace(
    collection: string,
    docs: SourceDoc[],
    all: readonly SourceDoc[],
  ): Promise<number>;
  /** Sets and removes fields of the documents named. */
  update(
    collection: string,
    ops: Array<{ id: string; oid: boolean; set: Doc; unset: string[] }>,
  ): Promise<void>;
  /** Removes the documents named; returns how many there were. */
  remove(
    collection: string,
    ids: Array<{ id: string; oid: boolean }>,
  ): Promise<number>;
}

/** How a collection is read: only `pick` paths, and `idPaths` that may hold an ObjectId (read as lower-case hex). */
export interface SourceRead {
  pick?: readonly string[];
  idPaths?: readonly string[];
  /** `id`: in `_id` order (a table numbers its rows in the order they are inserted). */
  order?: 'id';
  /**
   * Every ObjectId anywhere in the document is read as its lower-case hex and its place listed in `oidPaths`, for a carrier that
   * keeps the whole document and gives it back at a rollback with its ObjectIds (`withObjectIds`).
   */
  oids?: true;
}

export interface Restored {
  /** Documents written (MongoDB did not hold them as PostgreSQL gives them). */
  written: number;
  /** Documents MongoDB already held as PostgreSQL gives them (not written again). */
  unchanged?: number;
  removed: number;
}

export interface Carrier {
  readonly name: string;
  /** What it carries, for reports and the preflight list. */
  readonly reason: string;
  /** Collections it carries whole (held without it). */
  readonly collections: readonly string[];
  /** Fields of mapped collections it carries (held without it): collection -> document paths. */
  readonly fields: Readonly<Record<string, readonly string[]>>;
  /** How it reads a collection: only `pick` paths (a carrier of fields), and `idPaths` that may hold an ObjectId (read as hex). */
  readonly reads?: Readonly<Record<string, SourceRead>>;
  /** Tables its rows live in. */
  readonly tables: readonly string[];
  /**
   * Its fields of a mapped collection are written in the unit that writes the documents (the copy, the follower, a repair), after
   * the document's rows: a document is never in PostgreSQL without them, and a failure in either undoes both. The carrier step
   * after the copy and the follower's carrier step leave those collections to that unit (a follower delete still reaches `remove`).
   */
  readonly withDocument?: true;
  /**
   * Writes the rows of these documents (insert or replace); rows a document no longer yields are removed. `mongo` reads the other
   * documents a row depends on.
   */
  write(
    k: KernelTx,
    collection: string,
    docs: SourceDoc[],
    mongo: CarryMongo,
  ): Promise<void>;
  /** The documents with these ids are gone from MongoDB: their rows go too (an erasure during the follow must not survive). */
  remove(
    k: KernelTx,
    collection: string,
    ids: string[],
    mongo: CarryMongo,
  ): Promise<void>;
  /** The follower saw these accounts (`users` ids, lower-case hex) written or removed: rows that depend on an account follow it. */
  accountsChanged?(
    k: KernelTx,
    mongo: CarryMongo,
    userIds: string[],
  ): Promise<void>;
  /** What PostgreSQL must hold for one document, by key (none: nothing); `note` counts a listed transform it applied. */
  expected(
    collection: string,
    doc: SourceDoc,
    note?: (transform: string) => void,
  ): Array<[string, unknown]>;
  /** What PostgreSQL holds for the collection, by the same keys. */
  actual(k: KernelTx, collection: string): Promise<Map<string, unknown>>;
  /** Rollback: makes the collection in MongoDB what PostgreSQL holds (documents and fields gone there are removed). */
  restore(
    k: KernelTx,
    collection: string,
    mongo: CarryMongo,
  ): Promise<Restored>;
  /**
   * A rule over the whole store group that a document-by-document compare cannot see (the audit chain re-checked on both sides):
   * the problems found, none when it holds.
   */
  check?(k: KernelTx, mongo: CarryMongo): Promise<string[]>;
  /** Removes everything it wrote (reset, and a resync before it copies again). */
  clear(k: KernelTx): Promise<void>;
  /**
   * After a rollback has made MongoDB the store again: lets go of what only the move held in PostgreSQL (a record PostgreSQL's readers
   * would otherwise still act on). Not called while PostgreSQL may still be the store, so the verify of the reverse copy still sees it.
   * It must succeed when called again after its work has committed: a rollback run again calls it once more whenever the job could not
   * save that it let go (its work commits before that save).
   */
  released?(k: KernelTx): Promise<void>;
}
