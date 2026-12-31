/**
 * A connector's stored rows on MongoDB, read and removed a batch at a time.
 *
 * A row is a connector's by its `connectorId` tag or by the folder it is filed in, and many rows have only one of the
 * two: uploads and shared copies sit in other folders, web pages and files moved from the flat layout carry no tag. One
 * query for both (`$or`) follows no index to the end: it read every row of the organisation. Here the tagged rows come
 * first, by id, then each folder, by path, for the rows without the tag. Every statement stays inside one index range
 * and stops after one batch, so none grows with the connector or the organisation.
 */
import mongoose from 'mongoose';
import { DocumentModel } from '../../../../modules/storage/schema/document.schema';
import { BadRequestError } from '../../../errors/http.errors';
import { isMissingHintIndex, mapMongoError } from '../../mongo';
import type { ConnectorPage, ConnectorScope } from '../types';

type Oid = mongoose.Types.ObjectId;

export interface ConnectorRow {
  _id: Oid;
  documentPath?: string | null;
  customMetadata?: { key?: unknown; value?: unknown }[];
  [field: string]: unknown;
}

type Fields = Record<string, 1>;

// As document.schema.ts declares them.
const TAG_INDEX = {
  orgId: 1,
  'customMetadata.key': 1,
  'customMetadata.value': 1,
  _id: 1,
} as const;
const PATH_INDEX = { orgId: 1, documentPath: 1, _id: 1 } as const;

/** The most rows one statement reads or removes. */
const BATCH = 2000;
/** The fewest a page asks for at once, so one that skips many rows does not read them one by one. */
const MIN_BATCH = 100;
/** The most rows a page reads, those it skips included, before it answers with what it has. */
const READ_PER_PAGE = 10_000;
/** Below the driver's socket timeout, so the server gives a read up before its caller does. */
const READ_MAX_MS = 40_000;

const tagOf = (connectorId: string): Record<string, unknown> => ({
  customMetadata: { $elemMatch: { key: 'connectorId', value: connectorId } },
});

const isTagged = (row: ConnectorRow, connectorId: string): boolean =>
  (row.customMetadata ?? []).some(
    (m) => m.key === 'connectorId' && m.value === connectorId,
  );

// '/' is followed by '0' in ASCII: every path beneath "folder/", and no sibling.
const beneath = (folder: string): { $gte: string; $lt: string } => ({
  $gte: `${folder}/`,
  $lt: `${folder}0`,
});

const isFiledUnder = (
  path: string | null | undefined,
  folders: string[],
): boolean =>
  typeof path === 'string' &&
  folders.some((f) => path === f || path.startsWith(`${f}/`));

/**
 * The driver's own read: Mongoose trims a `documentPath` it casts, and a cursor on a path stored with a trailing space
 * would then never get past it.
 */
async function read(
  filter: Record<string, unknown>,
  sort: Record<string, 1>,
  limit: number,
  fields: Fields,
  hint?: Record<string, 1>,
): Promise<ConnectorRow[]> {
  try {
    return await DocumentModel.collection
      .find<ConnectorRow>(filter, {
        projection: fields,
        sort,
        limit,
        batchSize: limit,
        maxTimeMS: READ_MAX_MS,
        ...(hint && { hint }),
      })
      .toArray();
  } catch (error) {
    throw isMissingHintIndex(error) ? error : mapMongoError(error);
  }
}

interface Batch<P> {
  rows: ConnectorRow[];
  /** How many rows were read to find them. */
  read: number;
  /** Where the next batch starts; undefined when nothing is left. */
  next?: P;
}

/** The next rows tagged with the connector after `after`, by id. */
async function taggedBatch(
  org: Oid,
  connectorId: string,
  after: Oid | undefined,
  limit: number,
  fields: Fields,
): Promise<Batch<Oid>> {
  const range = {
    orgId: org,
    ...(after !== undefined && { _id: { $gt: after } }),
  };
  const batch = (
    found: ConnectorRow[],
    rows: ConnectorRow[] = found,
  ): Batch<Oid> => ({
    rows,
    read: found.length,
    ...(found.length === limit && { next: found[limit - 1]?._id }),
  });
  try {
    return batch(
      await read(
        { ...range, ...tagOf(connectorId) },
        { _id: 1 },
        limit,
        fields,
        TAG_INDEX,
      ),
    );
  } catch (error) {
    if (!isMissingHintIndex(error)) throw error;
  }
  // The index is still being built after an upgrade, or left to the operator (`MONGO_AUTO_INDEX=false`): the org's rows
  // are read by id instead, in the same steps. The ids are the same, so a walk may change over at any batch.
  const found = await read(range, { _id: 1 }, limit, {
    ...fields,
    customMetadata: 1,
  });
  return batch(
    found,
    found.filter((row) => isTagged(row, connectorId)),
  );
}

interface FolderPosition {
  path: string;
  id: Oid;
}

/** The next rows filed at `folder` or beneath it after `after`, by path and id. */
async function folderBatch(
  org: Oid,
  folder: string,
  after: FolderPosition | undefined,
  limit: number,
  fields: Fields,
): Promise<Batch<FolderPosition>> {
  const filter = {
    orgId: org,
    $or:
      after === undefined
        ? [{ documentPath: folder }, { documentPath: beneath(folder) }]
        : [
            { documentPath: after.path, _id: { $gt: after.id } },
            {
              documentPath:
                after.path === folder
                  ? beneath(folder)
                  : { $gt: after.path, $lt: `${folder}0` },
            },
          ],
  };
  const sort = { documentPath: 1, _id: 1 } as const;
  const all: Fields = { ...fields, documentPath: 1 };
  let rows: ConnectorRow[];
  try {
    rows = await read(filter, sort, limit, all, PATH_INDEX);
  } catch (error) {
    if (!isMissingHintIndex(error)) throw error;
    rows = await read(filter, sort, limit, all);
  }
  const last = rows[limit - 1];
  return {
    rows,
    read: rows.length,
    ...(last && { next: { path: String(last.documentPath), id: last._id } }),
  };
}

/** Where a walk over a connector's rows stands: among the tagged rows, or in one of its folders. */
type Position =
  | { folder?: undefined; tagged?: Oid }
  | { folder: number; after?: FolderPosition };

// The path is needed: the row a page ended on may have moved to another connector's folder before the next one.
const encode = (p: Position): string =>
  Buffer.from(
    JSON.stringify(
      p.folder === undefined
        ? ['t', p.tagged]
        : ['f', p.folder, ...(p.after ? [p.after.id, p.after.path] : [])],
    ),
  ).toString('base64url');

function decode(cursor: string): Position {
  const id = (v: unknown): Oid => {
    if (typeof v !== 'string' || !/^[0-9a-f]{24}$/.test(v)) throw new Error();
    return new mongoose.Types.ObjectId(v);
  };
  try {
    const at: unknown = JSON.parse(
      Buffer.from(cursor, 'base64url').toString('utf8'),
    );
    if (Array.isArray(at) && at[0] === 't' && at.length === 2)
      return { tagged: id(at[1]) };
    if (
      Array.isArray(at) &&
      at[0] === 'f' &&
      Number.isInteger(at[1]) &&
      (at[1] as number) >= 0
    ) {
      const folder = at[1] as number;
      if (at.length === 2) return { folder };
      if (at.length === 4 && typeof at[3] === 'string')
        return { folder, after: { id: id(at[2]), path: at[3] } };
    }
  } catch {
    // Not a cursor of this walk: refused below.
  }
  // Also the document id an older release answers: it stands for another order, so rows could be missed.
  throw new BadRequestError('The listing cursor is not valid');
}

/** One page of the walk: at most `limit` rows of the connector that `keep` accepts (`DocumentRepository.pageByConnector`). */
export async function connectorPage(
  orgId: string,
  scope: ConnectorScope,
  after: string | undefined,
  limit: number,
  fields: Fields,
  keep: (row: ConnectorRow) => boolean = () => true,
): Promise<ConnectorPage<ConnectorRow>> {
  const org = new mongoose.Types.ObjectId(orgId);
  const rows: ConnectorRow[] = [];
  let position: Position = after === undefined ? {} : decode(after);
  for (let done = 0; done < READ_PER_PAGE;) {
    const size = Math.min(BATCH, Math.max(MIN_BATCH, limit - rows.length));
    if (position.folder === undefined) {
      const batch = await taggedBatch(
        org,
        scope.connectorId,
        position.tagged,
        size,
        fields,
      );
      for (const row of batch.rows) {
        if (!keep(row)) continue;
        rows.push(row);
        if (rows.length === limit)
          return { rows, next: encode({ tagged: row._id }) };
      }
      done += batch.read;
      position = batch.next ? { tagged: batch.next } : { folder: 0 };
      continue;
    }
    const { folder } = position;
    const prefix = scope.prefixes[folder];
    if (prefix === undefined) return { rows, next: null };
    const batch = await folderBatch(org, prefix, position.after, size, {
      ...fields,
      customMetadata: 1,
    });
    for (const row of batch.rows) {
      // Listed among the tagged rows already.
      if (isTagged(row, scope.connectorId) || !keep(row)) continue;
      rows.push(row);
      if (rows.length === limit) {
        const at = { path: String(row.documentPath), id: row._id };
        return { rows, next: encode({ folder, after: at }) };
      }
    }
    done += batch.read;
    position = batch.next
      ? { folder, after: batch.next }
      : { folder: folder + 1 };
  }
  return { rows, next: encode(position) };
}

/** The connector's rows filed outside its folders: only their tag says whose they are. */
export async function* taggedElsewhere(
  orgId: string,
  scope: ConnectorScope,
): AsyncGenerator<ConnectorRow> {
  const org = new mongoose.Types.ObjectId(orgId);
  let after: Oid | undefined;
  do {
    const batch = await taggedBatch(org, scope.connectorId, after, BATCH, {
      documentPath: 1,
    });
    for (const row of batch.rows)
      if (!isFiledUnder(row.documentPath, scope.prefixes)) yield row;
    after = batch.next;
  } while (after !== undefined);
}

/** Removes the connector's rows; how many went. */
export async function removeConnectorRows(
  orgId: string,
  scope: ConnectorScope,
): Promise<number> {
  const org = new mongoose.Types.ObjectId(orgId);
  const mine = [
    tagOf(scope.connectorId),
    ...scope.prefixes.flatMap((p) => [
      { documentPath: p },
      { documentPath: beneath(p) },
    ]),
  ];
  let removed = 0;
  const remove = async (rows: ConnectorRow[]): Promise<void> => {
    if (rows.length === 0) return;
    try {
      const result = await DocumentModel.collection.deleteMany({
        // No org beside the ids: with it, MongoDB may walk an index of the org's or the connector's rows instead.
        _id: { $in: rows.map((r) => r._id) },
        // Asked again: a row handed over to another connector since it was read stays.
        $or: mine,
      });
      removed += result.deletedCount;
    } catch (error) {
      throw mapMongoError(error);
    }
  };
  let after: Oid | undefined;
  do {
    const batch = await taggedBatch(org, scope.connectorId, after, BATCH, {
      _id: 1,
    });
    await remove(batch.rows);
    after = batch.next;
  } while (after !== undefined);
  for (const folder of scope.prefixes) {
    let from: FolderPosition | undefined;
    do {
      const batch = await folderBatch(org, folder, from, BATCH, { _id: 1 });
      await remove(batch.rows);
      from = batch.next;
    } while (from !== undefined);
  }
  return removed;
}

/** One page, by id, of the connector's live rows filed in exactly `folder`. */
export async function connectorFolderPage(
  orgId: string,
  scope: ConnectorScope,
  folder: string,
  after: string | undefined,
  limit: number,
  fields: Fields,
): Promise<ConnectorPage<ConnectorRow>> {
  if (after !== undefined && !/^[0-9a-f]{24}$/i.test(after))
    throw new BadRequestError('The listing cursor is not valid');
  const filter = {
    orgId: new mongoose.Types.ObjectId(orgId),
    documentPath: folder,
    ...(after !== undefined && {
      _id: { $gt: new mongoose.Types.ObjectId(after) },
    }),
    isDeleted: { $ne: true },
    // Any other folder can hold several connectors' rows.
    ...(!isFiledUnder(folder, scope.prefixes) && tagOf(scope.connectorId)),
  };
  let rows: ConnectorRow[];
  try {
    rows = await read(filter, { _id: 1 }, limit, fields, PATH_INDEX);
  } catch (error) {
    if (!isMissingHintIndex(error)) throw error;
    rows = await read(filter, { _id: 1 }, limit, fields);
  }
  const last = rows[limit - 1];
  return { rows, next: last ? String(last._id) : null };
}
