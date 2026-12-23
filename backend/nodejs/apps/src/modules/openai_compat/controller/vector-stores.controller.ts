import { Request, Response } from 'express';
import { randomBytes } from 'crypto';

import {
  Collection,
  createCollection,
  deleteCollection,
  deleteFile,
  downloadFile,
  FileInfo,
  getCollection,
  getFile,
  listCollectionFiles,
  listCollections,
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

interface StoreFile {
  file: FileInfo;
  /** False when `file` may have been added under another file id. */
  certain: boolean;
}

/**
 * The file itself when it lives in this collection, else its copy. A copy is
 * kept in a folder named after the file id it was added with: a name, a size
 * or the content can be shared by two files, the id cannot.
 */
function ownFile(recordId: string, inStore: FileInfo[]): StoreFile | null {
  const direct = inStore.find((f) => f.recordId === recordId);
  if (direct !== undefined) return { file: direct, certain: true };
  const copies = inStore.filter((f) => f.folder === toFileId(recordId));
  return copies[0] === undefined
    ? null
    : { file: copies[0], certain: copies.length === 1 };
}

async function readBytes(caller: ApiCaller, recordId: string): Promise<Buffer> {
  return Buffer.from(
    await (await downloadFile(caller, recordId)).arrayBuffer(),
  );
}

/**
 * The record that holds `recordId` in this collection. Copies made before they
 * had their own folder do not say which file they came from: one with the same
 * name and content is found, but never as certain.
 */
async function resolveStoreFile(
  caller: ApiCaller,
  recordId: string,
  inStore: FileInfo[],
): Promise<StoreFile | null> {
  const own = ownFile(recordId, inStore);
  if (own !== null) return own;
  let source: FileInfo;
  try {
    source = await getFile(caller, recordId);
  } catch (error) {
    if (error instanceof ChatRunError && [403, 404].includes(error.status))
      return null;
    throw error;
  }
  const alike = inStore.filter(
    (f) =>
      f.filename === source.filename &&
      f.bytes === source.bytes &&
      recordIdFromFileId(f.folder) === null,
  );
  if (alike.length === 0) return null;
  const content = await readBytes(caller, recordId);
  for (const file of alike) {
    if (content.equals(await readBytes(caller, file.recordId)))
      return { file, certain: false };
  }
  return null;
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
  const existing = ownFile(recordId, files);
  if (existing !== null) return existing.file;
  const source = await getFile(caller, recordId);
  const download = await downloadFile(caller, recordId);
  const bytes = new Uint8Array(await download.arrayBuffer());
  const copyId = await uploadFile(
    caller,
    kbId,
    source.filename,
    bytes,
    download.headers.get('content-type') ?? 'application/octet-stream',
    toFileId(recordId),
  );
  const copy = {
    ...(await getFile(caller, copyId)),
    folder: toFileId(recordId),
  };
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
async function storeFileParam(
  deps: OpenAICompatDeps,
  req: Request,
  res: Response,
): Promise<({ kbId: string; fileId: string } & StoreFile) | null> {
  const kbId = kbIdParam(req, res);
  if (kbId === null) return null;
  const fileId = asString(
    (req.params as Record<string, string | undefined>).fileId,
  );
  const recordId = recordIdFromFileId(fileId);
  const caller = callerOf(deps, req);
  const found =
    recordId === null
      ? null
      : await resolveStoreFile(
          caller,
          recordId,
          await listCollectionFiles(caller, kbId),
        );
  if (found === null) {
    sendError(
      res,
      404,
      `No file found with id '${fileId}' in vector store '${toVectorStoreId(kbId)}'.`,
      'not_found',
      'file_id',
    );
    return null;
  }
  return { kbId, fileId, ...found };
}

export const retrieveVectorStoreFile =
  (deps: OpenAICompatDeps): Handler =>
  async (req, res) => {
    try {
      const found = await storeFileParam(deps, req, res);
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
      const found = await storeFileParam(deps, req, res);
      if (found === null) return;
      if (!found.certain) {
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
    const found = await resolveStoreFile(
      caller,
      recordIdFromFileId(fileId) ?? '',
      inStore,
    );
    if (found !== null) {
      resolved.push(found.file);
      files.push(
        vectorStoreFileObject(toVectorStoreId(kbId), found.file, fileId),
      );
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
