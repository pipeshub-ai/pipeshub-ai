import { AIServiceCommand } from '../../../libs/commands/ai_service/ai.service.command';
import { HttpMethod } from '../../../libs/enums/http-methods.enum';
import {
  unansweredCallError,
  unansweredKind,
} from '../../../libs/errors/backend-error';
import {
  BadGatewayError,
  GatewayTimeoutError,
  HttpError,
  InternalServerError,
  NotImplementedError,
  ServiceUnavailableError,
} from '../../../libs/errors/http.errors';
import { isReaderWritten } from '../../../libs/errors/reader-friendly';
import { Logger } from '../../../libs/services/logger.service';
import {
  getConversationRepository,
  type MessageDto,
  type NewSession,
} from '../../../libs/repositories/conversation';
import {
  AIServiceResponse,
  IAIModel,
  IAIResponse,
  TurnSession,
  IMessage,
} from '../types/conversation.interfaces';
import { RunLostError } from '../services/conversation/domain/errors';
import { LeaseLostError } from '../services/conversation/turn/run-lease';
import type { TurnAnswerHooks } from '../services/conversation/turn/turn-extension';
import {
  inShortTransaction,
  TurnRun,
} from '../services/conversation/turn/turn-run';
import { AiChatRequest, ChatTarget } from './ai-chat-payload';
import { refusalFrom } from './ai-stream';
import {
  CHAT_ERROR_MESSAGES,
  userFacingAIResponseError,
  userFacingChatError,
  userFacingStatusError,
} from './chat-error-messages';
import {
  aliveDuring,
  appendMessages,
  asTurnSession,
  isClassifiedFailureAnswer,
  markAgentConversationFailed,
  markConversationFailed,
  saveCompleteConversation,
  searchDegradedMeta,
} from './utils';

/**
 * A non-streaming chat turn runs in three separate units of work:
 *   1. persist the user's message — one short transaction on a replica set;
 *   2. call the AI backend's non-streaming route, outside any transaction,
 *      because an LLM run can outlive MongoDB's 60 s transaction limit;
 *   3. persist the answer or the failure with the helpers the streaming
 *      routes use, so both paths leave identical conversations behind.
 * A crash between phases leaves an `Inprogress` conversation holding the
 * user's message — the same state a crashed streaming turn leaves.
 */

const logger = Logger.getInstance({ service: 'Non-streaming chat' });

/** Set on success and failure so a caller can find the conversation a failed turn left behind. */
export const CONVERSATION_ID_HEADER = 'X-Conversation-Id';

const DEFAULT_RUN_DEADLINE_S = 90;

/**
 * How long a non-streaming turn waits for its answer. Below the ~100 s a proxy
 * in front of the API (Cloudflare) holds a request, so the client gets our 504
 * and a failed turn instead of the proxy's HTML page and a turn left running.
 */
export const nonStreamingRunDeadlineMs = (): number => {
  // AbortSignal.timeout() takes whole milliseconds and throws on a fraction.
  const ms = Math.round(
    Number(process.env.NON_STREAMING_RUN_DEADLINE_S) * 1000,
  );
  return Number.isSafeInteger(ms) && ms > 0
    ? ms
    : DEFAULT_RUN_DEADLINE_S * 1000;
};

/** Creates the session and its first message in one short unit of work. */
export const openConversation = (
  // A first turn starts a conversation: it never copies one.
  fields: Omit<NewSession, 'copyOf'>,
  userMessage: IMessage,
): Promise<{
  conversation: TurnSession;
  userRow: MessageDto;
}> =>
  inShortTransaction(async (tx) => {
    const session = await getConversationRepository().createSession(fields, tx);
    const [userRow] = await appendMessages(
      session._id,
      session.orgId,
      [userMessage],
      tx,
    );
    if (!userRow) {
      throw new InternalServerError('Failed to save the question');
    }
    return { conversation: asTurnSession(session), userRow };
  });

/** Who is asking. */
export interface TurnViewer {
  userId: string;
  orgId: string;
}

const STATUS_CODE_NAMES: Record<number, string> = {
  400: 'BAD_REQUEST',
  401: 'UNAUTHORIZED',
  403: 'FORBIDDEN',
  404: 'NOT_FOUND',
  409: 'CONFLICT',
  413: 'PAYLOAD_TOO_LARGE',
  422: 'UNPROCESSABLE_ENTITY',
  424: 'FAILED_DEPENDENCY',
  429: 'TOO_MANY_REQUESTS',
};

/**
 * A 4xx from the AI backend carries a message written for the user, so its status is kept. A 5xx is the
 * failure of the service behind us: 502, with 503 and 504 kept because they say "try again" and 501 kept
 * as 501, as `handleBackendError` (libs/errors/backend-error.ts) maps a relayed 5xx.
 */
const rejectionFor = (statusCode: number, failReason: string): HttpError => {
  if (statusCode >= 400 && statusCode < 500) {
    return new HttpError(
      STATUS_CODE_NAMES[statusCode] ?? 'AI_REQUEST_REJECTED',
      failReason,
      statusCode,
    );
  }
  if (statusCode === 503) return new ServiceUnavailableError(failReason);
  if (statusCode === 504) return new GatewayTimeoutError(failReason);
  if (statusCode === 501) return new NotImplementedError(failReason);
  return statusCode >= 500
    ? new BadGatewayError(failReason)
    : new InternalServerError(failReason);
};

/**
 * The error a thrown AI call sends back. A deliberate 4xx keeps its own
 * status and message; an AI service that never answered is the shared 503
 * (504 on a timeout); anything else carries only the user-facing reason.
 */
const clientErrorFor = (error: unknown, failReason: string): HttpError => {
  const unanswered = unansweredCallError(error);
  if (unanswered) {
    return unanswered;
  }
  if (error instanceof HttpError && error.statusCode < 500) {
    return error;
  }
  return new InternalServerError(failReason);
};

/**
 * Thrown once the turn's client has left and its AI call was aborted for that. Named as an abort, so the log
 * taxonomy classes it `cancelled`; the route then answers nobody instead of passing it to the error middleware.
 */
export class ClientLeftError extends Error {
  override readonly name = 'AbortError';

  constructor() {
    super('The client left before the answer was ready');
  }
}

const errorCodeOf = (data: unknown): string => {
  const code = (data as { code?: unknown } | null)?.code;
  return typeof code === 'string' && code.trim()
    ? code.trim()
    : 'ai_service_error';
};

const hasAnswer = (data: IAIResponse | undefined): data is IAIResponse =>
  !!data &&
  typeof data === 'object' &&
  ((typeof data.answer === 'string' && data.answer.trim() !== '') ||
    data.status === 'stopped');

export interface CompleteTurnOptions {
  target: ChatTarget;
  conversation: TurnSession;
  aiBackend: string;
  request: AiChatRequest;
  headers: Record<string, string>;
  /** What Node says of the schedule's connections (`answeredConnectionHeaders`). */
  scheduledTurnHeaders?: Record<string, string>;
  modelInfo: IAIModel;
  requestId?: string;
  /** Present for a follow-up turn: stamps the answer and fences its write on the lease. */
  run?: TurnRun;
  answer?: TurnAnswerHooks;
  /** Aborts the AI call once the client stops waiting, so its run does not go on unread. */
  signal?: AbortSignal;
}

export interface CompletedTurn {
  conversation: Record<string, unknown>;
  recordsUsed: number;
  /** The answer's search was served with less than the full search (see `searchDegradedMeta`). */
  searchDegraded?: true;
  accessNotices?: NonNullable<IAIResponse['accessNotices']>;
}

/** Phases 2 and 3. Throws the error the client should see once the failure is saved. */
export const completeTurn = async (
  options: CompleteTurnOptions,
): Promise<CompletedTurn> => {
  const { target, conversation, requestId } = options;
  const fail = async (
    failReason: string,
    errorType: string,
    clientError: Error,
    stack?: string,
  ): Promise<never> => {
    const markFailed =
      target.kind === 'agent'
        ? markAgentConversationFailed
        : markConversationFailed;
    try {
      await markFailed(
        conversation,
        failReason,
        null,
        errorType,
        stack,
        undefined,
        undefined,
        undefined,
        options.run,
      );
    } catch (markError: unknown) {
      logger.error('Failed to record a failed non-streaming turn', {
        requestId,
        conversationId: String(conversation._id),
        error:
          markError instanceof Error ? markError.message : String(markError),
      });
    }
    throw clientError;
  };

  let response: AIServiceResponse<IAIResponse>;
  try {
    const call = new AIServiceCommand<IAIResponse>({
      uri: `${options.aiBackend}${options.request.path}`,
      method: HttpMethod.POST,
      headers: { ...options.headers, 'Content-Type': 'application/json' },
      scheduledTurnHeaders: options.scheduledTurnHeaders,
      body: options.request.payload,
      // An LLM run is not idempotent: a retried request would answer twice
      // and repeat any tool side effects.
      maxAttempts: 1,
      signal: options.signal,
      // Aborting the call also stops the run: the AI service checks for a gone client between frames.
      timeoutMs: nonStreamingRunDeadlineMs(),
    });
    // Beside another run, a sign of life would be taken for that run's.
    response = await (options.run?.beside
      ? call.execute()
      : aliveDuring(
          call.execute(),
          conversation._id,
          options.run?.hold?.runId,
          options.run?.lease,
        ));
  } catch (error: unknown) {
    // Our own signal stopped the call because the client left: nobody is waiting, and nothing failed on our side.
    const clientLeft = options.signal?.aborted === true;
    logger[clientLeft ? 'info' : 'error']('AI backend call failed', {
      requestId,
      conversationId: String(conversation._id),
      error: error instanceof Error ? error.message : String(error),
      ...(clientLeft && { reason: 'client_disconnect' }),
    });
    if (clientLeft) {
      return fail(
        userFacingChatError(error),
        'internal_error',
        new ClientLeftError(),
      );
    }
    if (unansweredKind(error) === 'timeout') {
      return fail(
        CHAT_ERROR_MESSAGES.timedOut,
        'timeout',
        new GatewayTimeoutError(CHAT_ERROR_MESSAGES.timedOut),
      );
    }
    const failReason = userFacingChatError(error);
    return fail(
      failReason,
      'internal_error',
      clientErrorFor(error, failReason),
      error instanceof Error ? error.stack : undefined,
    );
  }

  // A run that ended on an error answer: saved as the stream path saves it, then answered with its status.
  const failedAnswer =
    response.statusCode !== 200 &&
    hasAnswer(response.data) &&
    isClassifiedFailureAnswer(response.data);
  if (response.statusCode !== 200 && !failedAnswer) {
    // A coded refusal reaches the client as its code, as a stream's does.
    const refusal = refusalFrom(response.statusCode, response.data);
    const failReason = refusal?.message ?? userFacingAIResponseError(response);
    return fail(
      failReason,
      refusal?.code ?? errorCodeOf(response.data),
      refusal ?? rejectionFor(response.statusCode, failReason),
    );
  }
  if (!hasAnswer(response.data)) {
    return fail(
      CHAT_ERROR_MESSAGES.failed,
      'no_response',
      new InternalServerError(CHAT_ERROR_MESSAGES.failed),
    );
  }

  // The custom events a streamed run would have passed through, collected by the AI backend.
  const { events } = response.data;
  if (Array.isArray(events)) {
    for (const event of events) {
      const { name, value } = (event ?? {}) as {
        name?: unknown;
        value?: unknown;
      };
      if (typeof name === 'string') options.answer?.observe(name, value);
    }
  }

  let saved: Record<string, unknown>;
  try {
    saved = await saveCompleteConversation(
      conversation,
      response.data,
      String(conversation.orgId),
      null,
      options.modelInfo,
      options.run,
      options.answer,
    );
  } catch (error: unknown) {
    if (error instanceof LeaseLostError) {
      throw new RunLostError();
    }
    return fail(
      CHAT_ERROR_MESSAGES.saveFailed,
      'save_error',
      new InternalServerError(CHAT_ERROR_MESSAGES.saveFailed),
      error instanceof Error ? error.stack : undefined,
    );
  }
  if (failedAnswer) {
    // A 5xx answer's words reach the client only from the reader-safety allowlist, as in `handleBackendError`. They
    // are already saved as the conversation's failReason and error row, so the log carries the code, not the text.
    const { answer } = response.data;
    const words = isReaderWritten(answer)
      ? answer
      : userFacingStatusError(response.statusCode, answer);
    if (response.statusCode >= 500 && words !== answer) {
      logger.warn('AI backend error answer replaced with a generic message', {
        requestId,
        conversationId: String(conversation._id),
        status: response.statusCode,
        code: errorCodeOf({
          code: (response.data as { errorCode?: unknown }).errorCode,
        }),
      });
    }
    throw rejectionFor(response.statusCode, words);
  }
  return {
    conversation: saved,
    // Python omits `citations` on some agent answers despite the type.
    recordsUsed: Array.isArray(response.data.citations)
      ? response.data.citations.length
      : 0,
    ...searchDegradedMeta(response.data),
  };
};
