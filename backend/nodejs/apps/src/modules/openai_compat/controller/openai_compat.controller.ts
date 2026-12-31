import { Request, Response } from 'express';

import { AppConfig } from '../../tokens_manager/config/config';
import { isAnswerCutShort } from '../../../libs/errors/backend-error';
import { Logger } from '../../../libs/services/logger.service';
import { markRequestError } from '../../../libs/middlewares/access-log.middleware';
import { classifyError } from '../../../libs/utils/error-class';
import { safeCode } from '../../enterprise_search/utils/chat-stream-run';
import { networkCode } from '../../../libs/http/upstream-call';
import { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import { getConversationRepository } from '../../../libs/repositories/conversation';
import {
  ChatModel,
  chatModelsFrom,
  findChatModel,
  toOpenAIModel,
} from '../utils/chat-models';
import { ChatRunError, runChat } from '../utils/chat-run';
import { projectFromHeader } from './projects.controller';
import {
  asString,
  attachedFileIds,
  chatAnswerChunks,
  chatChunk,
  chatCompletion,
  chatMessagesToTurns,
  conversationIdFromResponseId,
  fileSearchStoreIds,
  isJson,
  Json,
  kbIdFromVectorStoreId,
  newChatCompletionId,
  newMessageItemId,
  newResponseId,
  newUnstoredResponseId,
  openAIError,
  recordIdFromFileId,
  responseAnswerEvents,
  responseMessageItem,
  responseObject,
  responsesInputToTurns,
  turnsToQuery,
} from '../utils/openai-format';

type Handler = (req: Request, res: Response) => Promise<void>;

const logger = Logger.getInstance({ service: 'OpenAICompat' });

const KEEPALIVE_MS = 10_000;

export interface OpenAICompatDeps {
  appConfig: AppConfig;
  /** The stored AI models config (decrypted), or null when none is saved. */
  readModels: () => Promise<unknown>;
}

function flush(res: Response): void {
  (res as Response & { flush?: () => void }).flush?.();
}

export function sendError(
  res: Response,
  status: number,
  message: string,
  code: string,
  param: string | null = null,
): void {
  const type = status >= 500 ? 'server_error' : 'invalid_request_error';
  res.status(status).json(openAIError(message, code, type, param));
}

// A connection our API dropped after it started answering (undici's `terminated`), as opposed to one it never took.
const DISCONNECT_CODES = new Set(['UND_ERR_SOCKET', 'ECONNRESET', 'EPIPE']);

/**
 * These routes answer their own failures in the OpenAI shape, so the error middleware never sees them. This says on the
 * request's lines why it failed: the access line's class, our own bug once at ERROR with its stack, and every other
 * failure no HTTP answer stands behind once at WARNING, whatever its status: an empty upload result, a 204 with no body, a
 * stream with no answer, a RUN_ERROR frame, and our API unreachable, slow or dropping the connection midway. An answered failure of our
 * own API was logged by that request, which shares this request's id; a client that went away is `cancelled`, no line.
 */
export function noteRunFailure(res: Response, error: unknown): void {
  const errorClass =
    error instanceof ChatRunError
      ? classifyError(error.status)
      : classifyError(error);
  markRequestError(res, errorClass);
  if (errorClass === 'internal' && !(error instanceof ChatRunError)) {
    logger.error('openai_compat.request.failed', {
      error_class: errorClass,
      error_type: error instanceof Error ? error.name : typeof error,
      outcome: 'failure',
      error,
    });
  } else if (!(error instanceof ChatRunError)) {
    if (errorClass === 'cancelled') return;
    // Codes only, never the message: the class, and the connection's own code (`UND_ERR_SOCKET`, `ECONNREFUSED`).
    const network = networkCode(error);
    logger.warn('openai_compat.request.failed', {
      error_class: errorClass,
      code:
        (network && DISCONNECT_CODES.has(network)) || isAnswerCutShort(error)
          ? 'upstream_disconnected'
          : errorClass,
      network_code: network,
      outcome: 'failure',
    });
  } else if (!error.fromAnswer) {
    // A snake_case code only: the message, and a code in free text, can carry the AI service's words.
    logger.warn('openai_compat.request.failed', {
      error_class: errorClass,
      code: safeCode(error.code),
      outcome: 'failure',
    });
  }
}

export function sendRunError(res: Response, error: unknown): void {
  noteRunFailure(res, error);
  if (error instanceof ChatRunError) {
    const param =
      error.code === 'model_not_found'
        ? 'model'
        : error.code === 'previous_response_not_found'
          ? 'previous_response_id'
          : null;
    sendError(res, error.status, error.message, error.code, param);
  } else {
    sendError(res, 502, 'The chat run failed', 'server_error');
  }
}

function runErrorParts(error: unknown): { code: string; message: string } {
  return error instanceof ChatRunError
    ? { code: error.code, message: error.message }
    : { code: 'server_error', message: 'The chat run failed' };
}

/** Aborts the chat run when the client goes away before the answer. */
function abortOnClose(res: Response): AbortController {
  const controller = new AbortController();
  res.on('close', () => {
    if (!res.writableEnded) controller.abort();
  });
  return controller;
}

/** Opens the SSE response; the returned function writes a throttled keepalive comment. */
function openStream(res: Response): () => void {
  res.writeHead(200, {
    'Content-Type': 'text/event-stream; charset=utf-8',
    'Cache-Control': 'no-cache',
    Connection: 'keep-alive',
    'X-Accel-Buffering': 'no',
  });
  flush(res);
  let last = Date.now();
  // The answer is only written at the end, so idle proxies would otherwise drop a long run.
  return () => {
    if (Date.now() - last < KEEPALIVE_MS) return;
    last = Date.now();
    res.write(': keepalive\n\n');
    flush(res);
  };
}

function writeData(res: Response, payload: unknown): void {
  res.write(`data: ${JSON.stringify(payload)}\n\n`);
  flush(res);
}

export function requestBody(req: Request): Json {
  const body: unknown = req.body;
  return isJson(body) ? body : {};
}

async function chatModels(deps: OpenAICompatDeps): Promise<ChatModel[]> {
  return chatModelsFrom(await deps.readModels());
}

/** The requested model, or null after answering 400/404 for a missing or unknown one. */
async function resolveModel(
  deps: OpenAICompatDeps,
  body: Json,
  res: Response,
): Promise<ChatModel | null> {
  const id = asString(body.model).trim();
  if (id === '') {
    sendError(
      res,
      400,
      'model is required: pass a model id from GET /models',
      'missing_required_parameter',
      'model',
    );
    return null;
  }
  const model = findChatModel(await chatModels(deps), id);
  if (model === undefined) {
    sendError(
      res,
      404,
      `The model '${id}' does not exist`,
      'model_not_found',
      'model',
    );
    return null;
  }
  return model;
}

export const listModels =
  (deps: OpenAICompatDeps): Handler =>
  async (_req, res) => {
    try {
      const data = (await chatModels(deps)).map(toOpenAIModel);
      res.status(200).json({ object: 'list', data });
    } catch (error) {
      sendRunError(res, error);
    }
  };

export const retrieveModel =
  (deps: OpenAICompatDeps): Handler =>
  async (req, res) => {
    const params = req.params as Record<string, string | undefined>;
    // Ids can hold a slash (`provider/name`), so the route captures the rest of the path.
    const id = params['0'] ?? params.modelId ?? '';
    try {
      const found = findChatModel(await chatModels(deps), id);
      if (found === undefined) {
        sendError(
          res,
          404,
          `The model '${id}' does not exist`,
          'model_not_found',
          'model',
        );
        return;
      }
      res.status(200).json(toOpenAIModel(found));
    } catch (error) {
      sendRunError(res, error);
    }
  };

/**
 * `store: false`: the run's conversation is deleted at once and purged on the janitor's next pass. A failure is retried
 * once, then the chat stays an ordinary stored one: the answer is never failed for it.
 */
export async function forgetConversation(
  req: Request,
  conversationId: string | null,
): Promise<void> {
  const user = (req as AuthenticatedUserRequest).user;
  if (!conversationId || !user?.orgId || !user.userId) return;
  for (let attempt = 1; ; attempt += 1) {
    try {
      const marked = await getConversationRepository().markEphemeral(
        String(user.orgId),
        conversationId,
        String(user.userId),
      );
      if (!marked)
        logger.warn('openai_compat.store_false.failed', {
          code: 'conversation_not_found',
          outcome: 'failure',
        });
      return;
    } catch (error) {
      if (attempt === 2) {
        logger.warn('openai_compat.store_false.failed', {
          error_type: error instanceof Error ? error.name : typeof error,
          outcome: 'failure',
        });
        return;
      }
    }
  }
}

const FILE_ONLY_QUERY = 'Use the attached files.';

/**
 * Chat fields beyond the query: the `OpenAI-Project` project (new conversations
 * only), message files as attachments, and `file_search` vector stores as the
 * knowledge filter. Null after answering 400 for a malformed one.
 */
function chatExtras(
  req: Request,
  res: Response,
  opts: {
    fileIds: unknown[];
    storeIds: unknown[];
    followUp: boolean;
    fileParam: string;
  },
): Record<string, unknown> | null {
  const extra: Record<string, unknown> = {};
  const projectId = projectFromHeader(req);
  if (projectId === undefined) {
    sendError(
      res,
      400,
      'OpenAI-Project must be a project id from GET /organization/projects',
      'invalid_request',
      'OpenAI-Project',
    );
    return null;
  }
  if (projectId !== null && !opts.followUp) extra.projectId = projectId;
  const recordIds = opts.fileIds.map(recordIdFromFileId);
  if (recordIds.some((id) => id === null)) {
    sendError(
      res,
      400,
      'File parts must name a file id returned by POST /files',
      'invalid_request',
      opts.fileParam,
    );
    return null;
  }
  if (recordIds.length > 0) {
    extra.attachments = [...new Set(recordIds as string[])].map((recordId) => ({
      recordId,
    }));
  }
  const kbIds = opts.storeIds.map(kbIdFromVectorStoreId);
  if (kbIds.some((id) => id === null)) {
    sendError(
      res,
      400,
      'file_search vector_store_ids must be ids from GET /vector_stores',
      'invalid_request',
      'tools',
    );
    return null;
  }
  if (kbIds.length > 0)
    extra.filters = { apps: [...new Set(kbIds as string[])] };
  return extra;
}

export const createChatCompletion =
  (deps: OpenAICompatDeps): Handler =>
  async (req, res) => {
    const body = requestBody(req);
    const fileIds = attachedFileIds(body.messages);
    const query =
      turnsToQuery(chatMessagesToTurns(body.messages)) ||
      (fileIds.length > 0 ? FILE_ONLY_QUERY : '');
    if (query === '') {
      sendError(
        res,
        400,
        'messages must include a user message with text',
        'invalid_request',
        'messages',
      );
      return;
    }
    const chatExtra = chatExtras(req, res, {
      fileIds,
      storeIds: [],
      followUp: false,
      fileParam: 'messages',
    });
    if (chatExtra === null) return;
    let chatModel: ChatModel | null;
    try {
      chatModel = await resolveModel(deps, body, res);
    } catch (error) {
      sendRunError(res, error);
      return;
    }
    if (chatModel === null) return;
    const model = chatModel.id;
    const stream = body.stream === true;
    const id = newChatCompletionId();
    const store = body.store !== false;
    const controller = abortOnClose(res);
    let keepalive: (() => void) | null = null;
    let conversationId: string | null = null;

    try {
      const answer = await runChat({
        baseUrl: deps.appConfig.esBackend,
        frontendUrl: deps.appConfig.frontendUrl,
        authorization: req.headers.authorization ?? '',
        model: chatModel,
        extra: chatExtra,
        query,
        signal: controller.signal,
        onFrame: () => keepalive?.(),
        onConversation: (conversation) => {
          conversationId = conversation;
          if (!stream) return;
          keepalive = openStream(res);
          writeData(
            res,
            chatChunk(id, model, { role: 'assistant', content: '' }),
          );
        },
      });
      conversationId ??= answer.conversationId;
      if (!stream) {
        res.status(200).json(chatCompletion(id, model, answer));
        return;
      }
      // shortcut: the answer is sent as one delta when the run finishes, because the
      // assistant rewrites streamed text (citations, narration before tool calls);
      // stream tokens live once the chat stream exposes a final-text-only channel.
      for (const chunk of chatAnswerChunks(id, model, answer)) {
        writeData(res, chunk);
      }
      res.write('data: [DONE]\n\n');
      res.end();
    } catch (error) {
      if (!res.headersSent) {
        sendRunError(res, error);
      } else if (!res.writableEnded) {
        noteRunFailure(res, error);
        const { code, message } = runErrorParts(error);
        writeData(res, openAIError(message, code, 'server_error'));
        res.end();
      }
    } finally {
      if (!store) await forgetConversation(req, conversationId);
    }
  };

export const createResponse =
  (deps: OpenAICompatDeps): Handler =>
  async (req, res) => {
    const body = requestBody(req);
    const previousResponseId = asString(body.previous_response_id) || null;
    const store = body.store !== false;
    if (!store && previousResponseId !== null) {
      sendError(
        res,
        400,
        'previous_response_id requires store',
        'invalid_request',
        'previous_response_id',
      );
      return;
    }
    const conversationId =
      previousResponseId === null
        ? null
        : conversationIdFromResponseId(previousResponseId);
    if (previousResponseId !== null && conversationId === null) {
      sendError(
        res,
        400,
        `Previous response '${previousResponseId}' was not created by this server`,
        'invalid_request',
        'previous_response_id',
      );
      return;
    }
    const instructions = asString(body.instructions) || null;
    const inputFileIds = attachedFileIds(
      Array.isArray(body.input) ? body.input : [],
    );
    const query =
      turnsToQuery(
        responsesInputToTurns(body.input),
        instructions ?? undefined,
      ) || (inputFileIds.length > 0 ? FILE_ONLY_QUERY : '');
    if (query === '') {
      sendError(
        res,
        400,
        'input must include a user message with text',
        'invalid_request',
        'input',
      );
      return;
    }
    const chatExtra = chatExtras(req, res, {
      fileIds: inputFileIds,
      storeIds: fileSearchStoreIds(body.tools),
      followUp: conversationId !== null,
      fileParam: 'input',
    });
    if (chatExtra === null) return;
    let chatModel: ChatModel | null;
    try {
      chatModel = await resolveModel(deps, body, res);
    } catch (error) {
      sendRunError(res, error);
      return;
    }
    if (chatModel === null) return;
    const model = chatModel.id;

    const stream = body.stream === true;
    const createdAt = Math.floor(Date.now() / 1000);
    const itemId = newMessageItemId();
    const extra = { instructions, previousResponseId };
    const controller = abortOnClose(res);
    let responseId = '';
    let runConversationId: string | null = null;
    let sequence = 0;
    let keepalive: (() => void) | null = null;
    const emit = (event: Json): void => {
      const payload = JSON.stringify({ ...event, sequence_number: sequence++ });
      res.write(`event: ${asString(event.type)}\ndata: ${payload}\n\n`);
      flush(res);
    };

    try {
      const answer = await runChat({
        baseUrl: deps.appConfig.esBackend,
        frontendUrl: deps.appConfig.frontendUrl,
        authorization: req.headers.authorization ?? '',
        model: chatModel,
        extra: chatExtra,
        query,
        conversationId,
        signal: controller.signal,
        onFrame: () => keepalive?.(),
        onConversation: (id) => {
          runConversationId = id;
          responseId = store ? newResponseId(id) : newUnstoredResponseId();
          if (!stream) return;
          keepalive = openStream(res);
          const response = responseObject(
            responseId,
            model,
            createdAt,
            'in_progress',
            [],
            extra,
          );
          emit({ type: 'response.created', response });
          emit({ type: 'response.in_progress', response });
        },
      });
      runConversationId ??= answer.conversationId;
      if (responseId === '')
        responseId = store
          ? newResponseId(answer.conversationId)
          : newUnstoredResponseId();
      const done = responseObject(
        responseId,
        model,
        createdAt,
        'completed',
        [responseMessageItem(itemId, answer)],
        extra,
      );
      if (!stream) {
        res.status(200).json({ ...done, output_text: answer.text });
        return;
      }
      for (const event of responseAnswerEvents(itemId, answer)) emit(event);
      emit({ type: 'response.completed', response: done });
      res.end();
    } catch (error) {
      if (!res.headersSent) {
        sendRunError(res, error);
      } else if (!res.writableEnded) {
        noteRunFailure(res, error);
        emit({
          type: 'response.failed',
          response: responseObject(responseId, model, createdAt, 'failed', [], {
            ...extra,
            error: runErrorParts(error),
          }),
        });
        res.end();
      }
    } finally {
      if (!store) await forgetConversation(req, runConversationId);
    }
  };
