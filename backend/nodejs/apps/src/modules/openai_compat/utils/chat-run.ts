/**
 * Runs one assistant turn by calling this server's own chat stream route, so
 * the OpenAI endpoints get the same auth, permissions, knowledge search, history
 * and persistence as the dashboard chat without a second copy of that pipeline.
 */
import {
  ChatAnswer,
  asString,
  citationsToAnnotations,
  isJson,
  Json,
} from './openai-format';
import { ChatModel } from './chat-models';
import { upstreamFetch } from '../../../libs/http/upstream-call';
import { injectRequestHeaders } from '../../../libs/context/request-context';

export interface ChatRunRequest {
  /** `appConfig.esBackend`: this Node API's own origin. */
  baseUrl: string;
  frontendUrl: string;
  authorization: string;
  model: ChatModel;
  /** Extra chat fields (projectId, filters, attachments); a follow-up keeps its conversation's project. */
  extra?: Record<string, unknown>;
  query: string;
  /** Continue this conversation instead of starting one. */
  conversationId?: string | null;
  signal?: AbortSignal;
  /** Called once the conversation id is known, before the answer. */
  onConversation?: (conversationId: string) => void;
  /** Called on every upstream frame; lets a streaming caller keep its client connection busy. */
  onFrame?: () => void;
}

export class ChatRunError extends Error {
  /**
   * @param fromAnswer true when this repeats an HTTP answer of our own API: that request already logged the failure under the
   * same request id, so the OpenAI route adds no line of its own.
   */
  constructor(
    message: string,
    public readonly status: number,
    public readonly code: string,
    public readonly fromAnswer = false,
  ) {
    super(message);
  }
}

interface SSEFrame {
  event: string;
  data: string;
}

/** Splits an SSE byte stream into frames; tolerant of CRLF and multi-line data. */
export async function* readSSE(
  body: AsyncIterable<Uint8Array>,
): AsyncGenerator<SSEFrame> {
  const decoder = new TextDecoder();
  let buffer = '';
  const parse = (block: string): SSEFrame | null => {
    let event = 'message';
    const data: string[] = [];
    for (const line of block.split('\n')) {
      if (line.startsWith('event:')) event = line.slice(6).trim();
      else if (line.startsWith('data:'))
        data.push(line.slice(5).replace(/^ /, ''));
    }
    return data.length > 0 ? { event, data: data.join('\n') } : null;
  };
  for await (const chunk of body) {
    // Normalize after appending: a chunk can end on the `\r` of a `\r\n` pair.
    buffer = (buffer + decoder.decode(chunk, { stream: true })).replace(
      /\r\n/g,
      '\n',
    );
    for (
      let cut = buffer.indexOf('\n\n');
      cut >= 0;
      cut = buffer.indexOf('\n\n')
    ) {
      const frame = parse(buffer.slice(0, cut));
      buffer = buffer.slice(cut + 2);
      if (frame) yield frame;
    }
  }
  const tail = parse((buffer + decoder.decode()).replace(/\r\n/g, '\n'));
  if (tail) yield tail;
}

export function upstreamErrorMessage(body: unknown, fallback: string): string {
  if (!isJson(body)) return fallback;
  const error = body.error;
  if (isJson(error) && asString(error.message) !== '') {
    return asString(error.message);
  }
  return asString(error) || asString(body.message) || fallback;
}

export function codeForStatus(status: number): string {
  if (status === 401) return 'invalid_api_key';
  if (status === 403) return 'permission_denied';
  if (status === 404) return 'model_not_found';
  if (status === 429) return 'rate_limit_exceeded';
  return status >= 500 ? 'server_error' : 'invalid_request';
}

export function parseJson(text: string): unknown {
  try {
    return JSON.parse(text) as unknown;
  } catch {
    return null;
  }
}

function answerFromConversation(
  conversation: Json,
  conversationId: string | null,
  frontendUrl: string,
  runId: string,
): ChatAnswer {
  const messages = Array.isArray(conversation.messages)
    ? conversation.messages.filter(isJson)
    : [];
  // A failed turn stores an `error` row, so the `bot_response` before it belongs to an earlier turn. The frame
  // carries the whole conversation: the row stamped with this run's id is its answer, and when no row names the
  // run (a run id the rows do not carry), the newest answer row is.
  const answers = messages
    .filter(
      (m) => m.messageType === 'bot_response' || m.messageType === 'error',
    )
    .reverse();
  const bot =
    (runId !== ''
      ? answers.find((m) => asString(m.runId) === runId)
      : undefined) ?? answers[0];
  if (bot === undefined) {
    throw new ChatRunError(
      'The chat stream ended without an answer',
      502,
      'server_error',
    );
  }
  if (bot.messageType === 'error') {
    throw new ChatRunError(
      asString(bot.content) || 'The chat run failed',
      502,
      asString(bot.errorCode) || 'server_error',
    );
  }
  const text = asString(bot.content);
  return {
    conversationId: conversationId ?? asString(conversation._id),
    text,
    annotations: citationsToAnnotations(bot.citations, text, frontendUrl),
  };
}

/** The root run's answer from the frames of one chat stream. */
export async function answerFromFrames(
  frames: AsyncIterable<SSEFrame>,
  frontendUrl: string,
  knownConversationId: string | null,
  onConversation?: (conversationId: string) => void,
  onFrame?: () => void,
): Promise<ChatAnswer> {
  let conversationId = knownConversationId;
  let runId = '';
  if (conversationId !== null) onConversation?.(conversationId);
  for await (const frame of frames) {
    onFrame?.();
    const data = parseJson(frame.data);
    // Sub-agent runs carry `parentRunId`; only the root run's frames end the turn.
    if (!isJson(data) || asString(data.parentRunId) !== '') continue;
    const type = asString(data.type) || frame.event;
    if (type === 'RUN_STARTED' && runId === '') {
      runId = asString(data.runId);
    } else if (
      type === 'CUSTOM' &&
      data.name === 'conversation_created' &&
      conversationId === null
    ) {
      const id = isJson(data.value) ? asString(data.value.conversationId) : '';
      if (id !== '') {
        conversationId = id;
        onConversation?.(id);
      }
    } else if (type === 'RUN_ERROR') {
      throw new ChatRunError(
        asString(data.message) || 'The chat run failed',
        502,
        asString(data.code) || 'server_error',
      );
    } else if (
      type === 'RUN_FINISHED' &&
      isJson(data.result) &&
      isJson(data.result.conversation)
    ) {
      return answerFromConversation(
        data.result.conversation,
        conversationId,
        frontendUrl,
        runId,
      );
    }
  }
  throw new ChatRunError(
    'The chat stream ended without an answer',
    502,
    'server_error',
  );
}

export async function runChat(req: ChatRunRequest): Promise<ChatAnswer> {
  const base = req.baseUrl.replace(/\/$/, '');
  const path =
    req.conversationId != null && req.conversationId !== ''
      ? `/api/v1/conversations/${encodeURIComponent(req.conversationId)}/messages/stream`
      : '/api/v1/conversations/stream';
  const { model } = req;
  // Through upstreamFetch: the inner request carries this request's id, and the call gets its line.
  const response = await upstreamFetch(`${base}${path}`, {
    method: 'POST',
    headers: injectRequestHeaders({
      Authorization: req.authorization,
      'Content-Type': 'application/json',
      Accept: 'text/event-stream',
    }),
    body: JSON.stringify({
      query: req.query,
      // The dashboard's default mode: the assistant searches the caller's knowledge and uses tools.
      chatMode: 'agent',
      modelKey: model.modelKey,
      modelName: model.modelName,
      ...(model.provider !== '' ? { modelProvider: model.provider } : {}),
      ...(model.friendlyName !== ''
        ? { modelFriendlyName: model.friendlyName }
        : {}),
      ...req.extra,
    }),
    signal: req.signal,
  });
  if (!response.ok || response.body === null) {
    const raw = await response.text().catch(() => '');
    // Errors before the stream opens are JSON; the stream route's own catch answers 500 with one SSE frame.
    const jsonText = raw.trimStart().startsWith('{')
      ? raw
      : (/^data: ?(.*)$/m.exec(raw)?.[1] ?? '');
    const status = response.status === 0 ? 502 : response.status;
    throw new ChatRunError(
      upstreamErrorMessage(
        parseJson(jsonText),
        `Chat request failed (${String(status)})`,
      ),
      status,
      // The model is resolved before the run, so a 404 on a follow-up is the conversation.
      status === 404 && path !== '/api/v1/conversations/stream'
        ? 'previous_response_not_found'
        : codeForStatus(status),
      // A 2xx with no body was answered, but not as a failure: nothing else logs it.
      !response.ok,
    );
  }
  return answerFromFrames(
    readSSE(response.body as unknown as AsyncIterable<Uint8Array>),
    req.frontendUrl,
    req.conversationId ?? null,
    req.onConversation,
    req.onFrame,
  );
}
