import { randomUUID } from 'crypto';
import { Request, Response } from 'express';
import { Readable } from 'stream';

import { releaseOnClientClose } from '../../../libs/utils/release-on-close';
import { ChatRunError } from '../utils/chat-run';
import {
  deleteFile,
  downloadFile,
  filesCollection,
  getFile,
  listCollectionFiles,
  uploadFile,
} from '../utils/collections';
import { asString, recordIdFromFileId, toFileId } from '../utils/openai-format';
import { fileObject, listPage, listParams } from '../utils/openai-objects';
import { ApiCaller } from '../utils/pipeshub-api';
import {
  noteRunFailure,
  OpenAICompatDeps,
  requestBody,
  sendError,
  sendRunError,
} from './openai_compat.controller';

type Handler = (req: Request, res: Response) => Promise<void>;

export function callerOf(deps: OpenAICompatDeps, req: Request): ApiCaller {
  return {
    baseUrl: deps.appConfig.esBackend,
    authorization: req.headers.authorization ?? '',
  };
}

/** The record behind `:fileId`, or null after answering 404 for an id we did not issue. */
export function recordIdParam(
  req: Request,
  res: Response,
  name = 'fileId',
): string | null {
  const params = req.params as Record<string, string | undefined>;
  const recordId = recordIdFromFileId(params[name]);
  if (recordId === null) {
    sendError(
      res,
      404,
      `No such File object: ${params[name] ?? ''}`,
      'not_found',
      name === 'fileId' ? 'file_id' : name,
    );
  }
  return recordId;
}

export const createFile =
  (deps: OpenAICompatDeps): Handler =>
  async (req, res) => {
    const file = (req as Request & { file?: Express.Multer.File }).file;
    if (file === undefined) {
      sendError(
        res,
        400,
        "'file' is a required property",
        'missing_required_parameter',
        'file',
      );
      return;
    }
    const purpose = asString(requestBody(req).purpose) || 'user_data';
    try {
      const caller = callerOf(deps, req);
      const kb = await filesCollection(caller, true);
      if (kb === null)
        throw new ChatRunError('No files collection', 502, 'server_error');
      const recordId = await uploadFile(
        caller,
        kb.id,
        file.originalname,
        new Uint8Array(file.buffer),
        file.mimetype,
        // A folder of its own, as one place takes a name once. The record id is not known
        // yet; a random one keeps the folder in the form a vector store never reads as an old copy.
        toFileId(randomUUID()),
      );
      const info = await getFile(caller, recordId);
      res
        .status(200)
        .json(fileObject({ ...info, filename: file.originalname }, purpose));
    } catch (error) {
      sendRunError(res, error);
    }
  };

export const listFiles =
  (deps: OpenAICompatDeps): Handler =>
  async (req, res) => {
    try {
      const caller = callerOf(deps, req);
      const kb = await filesCollection(caller, false);
      const files = kb === null ? [] : await listCollectionFiles(caller, kb.id);
      res.status(200).json(
        listPage(
          files.map((f) => fileObject(f)),
          listParams(req.query, 10000, 10000),
        ),
      );
    } catch (error) {
      sendRunError(res, error);
    }
  };

export const retrieveFile =
  (deps: OpenAICompatDeps): Handler =>
  async (req, res) => {
    const recordId = recordIdParam(req, res);
    if (recordId === null) return;
    try {
      res
        .status(200)
        .json(fileObject(await getFile(callerOf(deps, req), recordId)));
    } catch (error) {
      sendRunError(res, error);
    }
  };

/** The headers of a file's content that are passed on with it. */
const CONTENT_HEADERS = [
  'content-type',
  'content-length',
  'content-disposition',
];

export const fileContent =
  (deps: OpenAICompatDeps): Handler =>
  async (req, res) => {
    const recordId = recordIdParam(req, res);
    if (recordId === null) return;
    try {
      const upstream = await downloadFile(callerOf(deps, req), recordId);
      res.status(200);
      for (const header of CONTENT_HEADERS) {
        const value = upstream.headers.get(header);
        if (value !== null) res.setHeader(header, value);
      }
      if (upstream.body === null) {
        res.end();
        return;
      }
      const body = Readable.fromWeb(
        upstream.body as Parameters<typeof Readable.fromWeb>[0],
      );
      // pipe() does not handle the source's error: without a listener it is an uncaught exception.
      body.on('error', (error) => {
        // The client left: there is nobody to answer, and it is not a failure.
        if (res.destroyed) return;
        if (!res.headersSent) {
          // Nothing was sent yet, so the failure can still be answered, without the file's headers.
          for (const header of CONTENT_HEADERS) res.removeHeader(header);
          sendRunError(res, error);
          return;
        }
        // Noted before the response closes, as the access line is written then.
        noteRunFailure(res, error);
        // Cut the connection, so that the client does not take a partial file for a complete one.
        res.destroy();
      });
      body.pipe(res);
      // A client that leaves must not leave the upstream read open.
      releaseOnClientClose(res, body);
    } catch (error) {
      sendRunError(res, error);
    }
  };

export const removeFile =
  (deps: OpenAICompatDeps): Handler =>
  async (req, res) => {
    const recordId = recordIdParam(req, res);
    if (recordId === null) return;
    try {
      await deleteFile(callerOf(deps, req), recordId);
      res
        .status(200)
        .json({ id: `file-${recordId}`, object: 'file', deleted: true });
    } catch (error) {
      sendRunError(res, error);
    }
  };
