import { Request, Response } from 'express';
import { randomBytes } from 'crypto';

import {
  Collection,
  copyFilename,
  createCollection,
  deleteCollection,
  deleteFile,
  downloadFile,
  DUPLICATE_NAME,
  FileInfo,
  getCollection,
  getFile,
  isUnchanged,
  listCollectionFiles,
  listCollections,
  readContent,
  renameCollection,
  uploadFile,
} from '../utils/collections';
import {
  asString,
  isJson,
  Json,
  kbIdFromVectorStoreId,
  recordIdFromFileId,
  toFileId,
  toVectorStoreId,
} from '../utils/openai-format';
import {
  fileCounts,
  listPage,
  listParams,
  vectorStoreFileObject,
  vectorStoreObject,
} from '../utils/openai-objects';
import { ApiCaller } from '../utils/pipeshub-api';
import { ChatRunError } from '../utils/chat-run';
import { callerOf } from './files.controller';
import {
  OpenAICompatDeps,
  requestBody,
  sendError,
  sendRunError,
} from './openai_compat.controller';

type Handler = (req: Request, res: Response) => Promise<void>;

// shortcut: a batch id carries its file ids, so batches need no storage; 100 files keep it URL-sized.
const MAX_BATCH_FILES = 100;

function kbIdParam(req: Request, res: Response): string | null {
  const params = req.params as Record<string, string | undefined>;
  const kbId = kbIdFromVectorStoreId(params.vectorStoreId);
  if (kbId === null) {
    sendError(
      res,
      404,
      `No vector store found with id '${params.vectorStoreId ?? ''}'.`,
      'not_found',
      'vector_store_id',
    );
  }
  return kbId;
}

async function storeObject(caller: ApiCaller, kb: Collection): Promise<Json> {
  return vectorStoreObject(kb, await listCollectionFiles(caller, kb.id));
}

const isCopyFolder = (folder: string | undefined): boolean =>
  recordIdFromFileId(folder) !== null;

/** The collection cleans a name as it stores it, and lower-cases the extension. */
const storedName = (filename: string): string =>
  copyFilename(filename)
    // eslint-disable-next-line no-control-regex
    .replace(/[\x00-\x1f\x7f-\x9f\u2028\u2029]/g, '')
    .trim()
    .normalize('NFC')
    .toLowerCase();

/**
 * The files of a collection that can be the copy of `source`. A copy is kept in
 * a folder named after the file id it was added with, under the name of the
 * source: `named`. Copies made by an earlier version have no such folder, and a
 * person can rename a copy: `alike` are those of the same size that fit.
 * A person can put a file in any of these places, so only the content proves a copy.
 */
function possibleCopies(
  source: FileInfo,
  inStore: FileInfo[],
): { named: FileInfo[]; alike: FileInfo[] } {
  const folder = toFileId(source.recordId);
  const named = inStore.filter(
    (f) =>
      f.folder === folder &&
      storedName(f.filename) === storedName(source.filename),
  );
  const alike = inStore.filter(
    (f) =>
      !named.includes(f) &&
      f.bytes === source.bytes &&
      (f.folder === folder ||
        (f.filename === source.filename && !isCopyFolder(f.folder))),
  );
  return { named, alike };
}

/** The first of `files` that holds the same bytes as `source`, and the tag of the version that was read. */
async function sameContent(
  caller: ApiCaller,
  source: FileInfo,
  files: FileInfo[],
): Promise<{ file: FileInfo; etag: string | null } | null> {
  if (files.length === 0) return null;
  const { sha256 } = await readContent(caller, source.recordId);
  for (const file of files) {
    const content = await readContent(caller, file.recordId);
    if (content.sha256 === sha256) return { file, etag: content.etag };
  }
  return null;
}

/** The file a copy is made of, or null when it is gone or not readable by the caller. */
async function sourceOf(
  caller: ApiCaller,
  recordId: string,
): Promise<FileInfo | null> {
  try {
    return await getFile(caller, recordId);
  } catch (error) {
    if (!(error instanceof ChatRunError && [403, 404].includes(error.status)))
      throw error;
    return null;
  }
}

/** Finds the record for a file id in a collection's files: the file itself when it lives there, else its copy. */
type Find<T> = (
  caller: ApiCaller,
  recordId: string,
  inStore: FileInfo[],
) => Promise<T | null>;

/** For reading: by place, name and size, with no download, so it does not prove that the content is the same. */
const findToRead: Find<FileInfo> = async (caller, recordId, inStore) => {
  const direct = inStore.find((f) => f.recordId === recordId);
  if (direct !== undefined) return direct;
  const source = await sourceOf(caller, recordId);
  if (source === null)
    return inStore.find((f) => f.folder === toFileId(recordId)) ?? null;
  const { named, alike } = possibleCopies(source, inStore);
  // A size that differs rules nothing out here: some sources report another size than their download has.
  return (
    named.find((f) => f.bytes === source.bytes) ?? named[0] ?? alike[0] ?? null
  );
};

/** For deleting: the file only when it is the one copy and holds the bytes of the source, else 'unsure'. */
const findToDelete: Find<FileInfo | 'unsure'> = async (
  caller,
  recordId,
  inStore,
) => {
  const direct = inStore.find((f) => f.recordId === recordId);
  if (direct !== undefined) return direct;
  const source = await sourceOf(caller, recordId);
  if (source === null) {
    return inStore.some((f) => f.folder === toFileId(recordId))
      ? 'unsure'
      : null;
  }
  const { named, alike } = possibleCopies(source, inStore);
  if (named.length > 1) return 'unsure';
  try {
    const same = await sameContent(caller, source, [...named, ...alike]);
    if (same === null) return named.length > 0 ? 'unsure' : null;
    // The file can be replaced while it is compared, so the version that was read must still be the current one.
    return same.file === named[0] &&
      same.etag !== null &&
      (await isUnchanged(caller, same.file.recordId, same.etag))
      ? same.file
      : 'unsure';
  } catch {
    // Not read, so not compared.
    return 'unsure';
  }
};

/** The copy of `source`, by content. A file with other content in the place of the copy is a 409. */
async function findAdded(
  caller: ApiCaller,
  source: FileInfo,
  inStore: FileInfo[],
): Promise<FileInfo | null> {
  const { named, alike } = possibleCopies(source, inStore);
  const same = await sameContent(caller, source, [...named, ...alike]);
  if (same !== null) return same.file;
  if (named[0] === undefined) return null;
  throw new ChatRunError(
    `The vector store has a file with other content in the place of this file's copy. Delete '${toFileId(named[0].recordId)}' from the vector store, then add this file again.`,
    409,
    'conflict',
  );
}

/**
 * Adds a file to a collection. A record belongs to one collection, so a file
 * from elsewhere (the files collection, another store) is copied in.
 */
async function addFile(
  caller: ApiCaller,
  kbId: string,
  recordId: string,
  files: FileInfo[],
): Promise<FileInfo> {
  const direct = files.find((f) => f.recordId === recordId);
  if (direct !== undefined) return direct;
  const source = await getFile(caller, recordId);
  const existing = await findAdded(caller, source, files);
  if (existing !== null) return existing;
  const download = await downloadFile(caller, recordId);
  const bytes = new Uint8Array(await download.arrayBuffer());
  let copy: FileInfo;
  try {
    const copyId = await uploadFile(
      caller,
      kbId,
      source.filename,
      bytes,
      download.headers.get('content-type') ?? 'application/octet-stream',
      toFileId(recordId),
    );
    copy = {
      ...(await getFile(caller, copyId)),
      filename: copyFilename(source.filename),
      folder: toFileId(recordId),
    };
  } catch (error) {
    if (!(error instanceof ChatRunError && error.code === DUPLICATE_NAME))
      throw error;
    // Another request added it after `files` was read. The listing can still be behind.
    const added = await findAdded(
      caller,
      source,
      await listCollectionFiles(caller, kbId),
    );
    if (added === null) {
      throw new ChatRunError(
        'This file is being added to the vector store by another request. Try again in a few seconds.',
        409,
        'conflict',
      );
    }
    copy = added;
  }
  files.unshift(copy);
  return copy;
}

function fileIdsOf(value: unknown): string[] | null {
  if (value === undefined) return [];
  if (!Array.isArray(value)) return null;
  const ids = value.map(recordIdFromFileId);
  return ids.every((id): id is string => id !== null) ? ids : null;
}

export const createVectorStore =
  (deps: OpenAICompatDeps): Handler =>
  async (req, res) => {
    const body = requestBody(req);
    const recordIds = fileIdsOf(body.file_ids);
    if (recordIds === null) {
      sendError(
        res,
        400,
        'file_ids must be file ids returned by POST /files',
        'invalid_request',
        'file_ids',
      );
      return;
    }
    try {
      const caller = callerOf(deps, req);
      const name =
        asString(body.name).trim() ||
        `Vector store ${new Date().toISOString().slice(0, 10)}`;
      const kb = await createCollection(caller, name);
      const files: FileInfo[] = [];
      for (const recordId of recordIds)
        await addFile(caller, kb.id, recordId, files);
      res.status(200).json(vectorStoreObject(kb, files));
    } catch (error) {
      sendRunError(res, error);
    }
  };

export const listVectorStores =
  (deps: OpenAICompatDeps): Handler =>
  async (req, res) => {
    try {
      const caller = callerOf(deps, req);
      const params = listParams(req.query, 20, 100);
      const kbs = await listCollections(caller);
      const page = listPage(
        kbs.map((kb) => ({ id: toVectorStoreId(kb.id), kb })),
        params,
      );
      const data = await Promise.all(
        (page.data as Array<{ kb: Collection }>).map((item) =>
          storeObject(caller, item.kb),
        ),
      );
      res.status(200).json({ ...page, data });
    } catch (error) {
      sendRunError(res, error);
    }
  };

export const retrieveVectorStore =
  (deps: OpenAICompatDeps): Handler =>
  async (req, res) => {
    const kbId = kbIdParam(req, res);
    if (kbId === null) return;
    try {
      const caller = callerOf(deps, req);
      res
        .status(200)
        .json(await storeObject(caller, await getCollection(caller, kbId)));
    } catch (error) {
      sendRunError(res, error);
    }
  };

export const modifyVectorStore =
  (deps: OpenAICompatDeps): Handler =>
  async (req, res) => {
    const kbId = kbIdParam(req, res);
    if (kbId === null) return;
    try {
      const caller = callerOf(deps, req);
      const name = asString(requestBody(req).name).trim();
      if (name !== '') await renameCollection(caller, kbId, name);
      res
        .status(200)
        .json(await storeObject(caller, await getCollection(caller, kbId)));
    } catch (error) {
      sendRunError(res, error);
    }
  };

export const removeVectorStore =
  (deps: OpenAICompatDeps): Handler =>
  async (req, res) => {
    const kbId = kbIdParam(req, res);
    if (kbId === null) return;
    try {
      await deleteCollection(callerOf(deps, req), kbId);
      res.status(200).json({
        id: toVectorStoreId(kbId),
        object: 'vector_store.deleted',
        deleted: true,
      });
    } catch (error) {
      sendRunError(res, error);
    }
  };

export const createVectorStoreFile =
  (deps: OpenAICompatDeps): Handler =>
  async (req, res) => {
    const kbId = kbIdParam(req, res);
    if (kbId === null) return;
    const fileId = asString(requestBody(req).file_id);
    const recordId = recordIdFromFileId(fileId);
    if (recordId === null) {
      sendError(
        res,
        400,
        'file_id must be a file id returned by POST /files',
        'invalid_request',
        'file_id',
      );
      return;
    }
    try {
      const caller = callerOf(deps, req);
      const files = await listCollectionFiles(caller, kbId);
      const file = await addFile(caller, kbId, recordId, files);
      res
        .status(200)
        .json(vectorStoreFileObject(toVectorStoreId(kbId), file, fileId));
    } catch (error) {
      sendRunError(res, error);
    }
  };

export const listVectorStoreFiles =
  (deps: OpenAICompatDeps): Handler =>
  async (req, res) => {
    const kbId = kbIdParam(req, res);
    if (kbId === null) return;
    try {
      const files = await listCollectionFiles(callerOf(deps, req), kbId);
      const filter =
        typeof req.query.filter === 'string' ? req.query.filter : '';
      const objects = files
        .map((f) => vectorStoreFileObject(toVectorStoreId(kbId), f))
        .filter((o) => filter === '' || o.status === filter);
      res.status(200).json(listPage(objects, listParams(req.query, 20, 100)));
    } catch (error) {
      sendRunError(res, error);
    }
  };

/** `:fileId` resolved to its record in the store, or null after answering 404. */
async function storeFileParam<T>(
  deps: OpenAICompatDeps,
  req: Request,
  res: Response,
  find: Find<T>,
): Promise<{ kbId: string; fileId: string; file: T } | null> {
  const kbId = kbIdParam(req, res);
  if (kbId === null) return null;
  const fileId = asString(
    (req.params as Record<string, string | undefined>).fileId,
  );
  const recordId = recordIdFromFileId(fileId);
  const caller = callerOf(deps, req);
  const file =
    recordId === null
      ? null
      : await find(caller, recordId, await listCollectionFiles(caller, kbId));
  if (file === null) {
    sendError(
      res,
      404,
      `No file found with id '${fileId}' in vector store '${toVectorStoreId(kbId)}'.`,
      'not_found',
      'file_id',
    );
    return null;
  }
  return { kbId, fileId, file };
}

export const retrieveVectorStoreFile =
  (deps: OpenAICompatDeps): Handler =>
  async (req, res) => {
    try {
      const found = await storeFileParam(deps, req, res, findToRead);
      if (found === null) return;
      res
        .status(200)
        .json(
          vectorStoreFileObject(
            toVectorStoreId(found.kbId),
            found.file,
            found.fileId,
          ),
        );
    } catch (error) {
      sendRunError(res, error);
    }
  };

export const removeVectorStoreFile =
  (deps: OpenAICompatDeps): Handler =>
  async (req, res) => {
    try {
      const found = await storeFileParam(deps, req, res, findToDelete);
      if (found === null) return;
      if (found.file === 'unsure') {
        sendError(
          res,
          409,
          `It is not certain which file in the vector store was added as '${found.fileId}'. List the vector store's files and delete the one you mean by the id in that list.`,
          'conflict',
          'file_id',
        );
        return;
      }
      await deleteFile(callerOf(deps, req), found.file.recordId);
      res.status(200).json({
        id: found.fileId,
        object: 'vector_store.file.deleted',
        deleted: true,
      });
    } catch (error) {
      sendRunError(res, error);
    }
  };

const encodeBatchId = (fileIds: string[]): string =>
  `vsfb_${Buffer.from(JSON.stringify({ f: fileIds, n: randomBytes(3).toString('hex') })).toString('base64url')}`;

function decodeBatchId(batchId: unknown): string[] | null {
  if (typeof batchId !== 'string' || !batchId.startsWith('vsfb_')) return null;
  try {
    const parsed: unknown = JSON.parse(
      Buffer.from(batchId.slice(5), 'base64url').toString('utf8'),
    );
    const ids = isJson(parsed) && Array.isArray(parsed.f) ? parsed.f : null;
    return ids !== null && ids.every((id) => recordIdFromFileId(id) !== null)
      ? (ids as string[])
      : null;
  } catch {
    return null;
  }
}

async function batchObject(
  caller: ApiCaller,
  kbId: string,
  batchId: string,
  fileIds: string[],
  inStore: FileInfo[],
): Promise<{ batch: Json; files: Json[] }> {
  const resolved: FileInfo[] = [];
  const files: Json[] = [];
  for (const fileId of fileIds) {
    const file = await findToRead(
      caller,
      recordIdFromFileId(fileId) ?? '',
      inStore,
    );
    if (file !== null) {
      resolved.push(file);
      files.push(vectorStoreFileObject(toVectorStoreId(kbId), file, fileId));
    }
  }
  const counts = fileCounts(resolved);
  counts.failed += fileIds.length - resolved.length;
  counts.total = fileIds.length;
  return {
    batch: {
      id: batchId,
      object: 'vector_store.files_batch',
      created_at: Math.floor(Date.now() / 1000),
      vector_store_id: toVectorStoreId(kbId),
      status:
        counts.in_progress > 0
          ? 'in_progress'
          : counts.failed > 0 && counts.completed === 0
            ? 'failed'
            : 'completed',
      file_counts: counts,
    },
    files,
  };
}

export const createFileBatch =
  (deps: OpenAICompatDeps): Handler =>
  async (req, res) => {
    const kbId = kbIdParam(req, res);
    if (kbId === null) return;
    const body = requestBody(req);
    const fileIds = Array.isArray(body.file_ids)
      ? body.file_ids.map(asString)
      : [];
    const recordIds = fileIdsOf(fileIds);
    if (
      recordIds === null ||
      recordIds.length === 0 ||
      recordIds.length > MAX_BATCH_FILES
    ) {
      sendError(
        res,
        400,
        `file_ids must hold 1 to ${String(MAX_BATCH_FILES)} file ids returned by POST /files`,
        'invalid_request',
        'file_ids',
      );
      return;
    }
    try {
      const caller = callerOf(deps, req);
      const files = await listCollectionFiles(caller, kbId);
      for (const recordId of recordIds)
        await addFile(caller, kbId, recordId, files);
      const batchId = encodeBatchId(fileIds);
      res
        .status(200)
        .json((await batchObject(caller, kbId, batchId, fileIds, files)).batch);
    } catch (error) {
      sendRunError(res, error);
    }
  };

function batchParam(req: Request, res: Response): string[] | null {
  const batchId = (req.params as Record<string, string | undefined>).batchId;
  const fileIds = decodeBatchId(batchId);
  if (fileIds === null) {
    sendError(
      res,
      404,
      `No file batch found with id '${batchId ?? ''}'.`,
      'not_found',
      'batch_id',
    );
  }
  return fileIds;
}

export const retrieveFileBatch =
  (deps: OpenAICompatDeps): Handler =>
  async (req, res) => {
    const kbId = kbIdParam(req, res);
    if (kbId === null) return;
    const fileIds = batchParam(req, res);
    if (fileIds === null) return;
    try {
      const caller = callerOf(deps, req);
      const { batch } = await batchObject(
        caller,
        kbId,
        asString(req.params.batchId),
        fileIds,
        await listCollectionFiles(caller, kbId),
      );
      res.status(200).json(batch);
    } catch (error) {
      sendRunError(res, error);
    }
  };

/** Files are added when the batch is created, so there is nothing left to cancel. */
export const cancelFileBatch = retrieveFileBatch;

export const listFileBatchFiles =
  (deps: OpenAICompatDeps): Handler =>
  async (req, res) => {
    const kbId = kbIdParam(req, res);
    if (kbId === null) return;
    const fileIds = batchParam(req, res);
    if (fileIds === null) return;
    try {
      const caller = callerOf(deps, req);
      const { files } = await batchObject(
        caller,
        kbId,
        asString(req.params.batchId),
        fileIds,
        await listCollectionFiles(caller, kbId),
      );
      const filter =
        typeof req.query.filter === 'string' ? req.query.filter : '';
      res.status(200).json(
        listPage(
          files.filter((o) => filter === '' || o.status === filter),
          listParams(req.query, 20, 100),
        ),
      );
    } catch (error) {
      sendRunError(res, error);
    }
  };
