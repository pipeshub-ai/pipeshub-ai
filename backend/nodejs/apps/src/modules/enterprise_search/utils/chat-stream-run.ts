/**
 * One `chat_stream.end` line per client chat stream: how it ended, why, and what the AI service sent.
 * The handlers keep their own parsers and persistence; they only feed this what they already see.
 * No answer or error text is logged: ids (bound once), counts, classes and codes.
 */
import type { Request, Response } from 'express';
import {
  bindLogContext,
  markRequestFailed,
} from '../../../libs/context/request-context';
import { BaseError } from '../../../libs/errors/base.error';
import { routeTemplate } from '../../../libs/middlewares/access-log.middleware';
import { Logger, SNAKE_TOKEN } from '../../../libs/services/logger.service';
import {
  classifyError,
  classifyRequestError,
  ErrorClass,
  levelFor,
} from '../../../libs/utils/error-class';
import type { IAIResponse } from '../types/conversation.interfaces';
import { AGUIEventType, frameAGUI } from './agui';
import { LeaseLostError } from '../services/conversation/turn/run-lease';
import { isClassifiedFailureAnswer } from './utils';
import type { ResponseWatchable } from './stream-lifecycle';

/**
 * The AI service takes a question in well under this. Past it the question waits there for its turn, behind the others
 * being answered (`turn_gate.py`), and its asker is told so.
 */
export const QUEUED_AFTER_MS = 3_000;

const EVENT = 'chat_stream.end';
const BAD_FRAME = 'chat_stream.bad_frame';

const logger = Logger.getInstance({ service: 'ChatStream' });

/** Classes that are our own fault: never "already reported" by the AI call's line. */
const OUR_FAULT: ReadonlySet<ErrorClass> = new Set<ErrorClass>([
  'internal',
  'misconfigured',
]);

/** How the handler finished with the client stream. */
export type StreamEnd =
  /** finalizeRun wrote its last frame: what the run saw says how. */
  | { kind: 'answered' }
  /** The stream's `'error'` (`fromStream`), the outer catch, or a failed save. */
  | { kind: 'failed'; error: unknown; fromStream?: true }
  /** The detached-run cap fired and the partial text was saved. */
  | { kind: 'abandoned' };

interface Ending {
  reason: string;
  outcome: 'success' | 'failure' | 'partial';
  level: 'error' | 'warn' | 'info';
  error_class?: ErrorClass;
  code?: string;
  error?: unknown;
  error_type?: string;
}

// An upper snake-case refusal code (`AI_MODE_AGENTS_OFF`), logged in the line's lower-case form.
const UPPER_SNAKE = /^[A-Z][A-Z0-9_]{1,63}$/;

/** A code from the AI service is logged only when it is a snake_case token: free text never reaches the line. */
export const safeCode = (code: unknown): string => {
  if (typeof code !== 'string') return 'unknown_error';
  const trimmed = code.trim();
  if (SNAKE_TOKEN.test(trimmed)) return trimmed;
  return UPPER_SNAKE.test(trimmed) ? trimmed.toLowerCase() : 'unknown_error';
};

/**
 * The HTTP status the AI service gives each answer error code (`_ERROR_CODE_STATUS` in
 * `app/agents/agent_loop/protocol/stream_collector.py`; keep the two in step). A code not listed is a 500.
 */
const CODE_STATUS: Readonly<Record<string, number>> = {
  invalid_request: 400,
  request_failed: 400,
  request_too_large: 413,
  content_filter: 422,
  selection_too_large: 422,
  selection_not_ready: 422,
  code_vector_scope_not_ready: 422,
  selection_empty: 422,
  accessible_records_not_found: 422,
  auth_error: 424,
  model_not_found: 424,
  llm_not_configured: 424,
  ai_mode_placement_refused: 424,
  llm_initialization_failed: 424,
  toolset_config_missing: 424,
  mcp_server_config_missing: 424,
  rate_limit: 429,
  quota_exceeded: 429,
  budget_exceeded: 429,
  budget_exhausted: 429,
  budget_insufficient: 429,
  needs_reconciliation: 409,
  model_access_denied: 403,
  server_error: 502,
  timeout: 504,
  model_timeout: 504,
  model_timeout_cpu: 504,
  answer_cut_off: 504,
  answer_cut_off_cpu: 504,
  model_busy: 503,
  model_busy_cpu: 503,
  model_unreachable: 502,
  client_disconnected: 499,
};

/** A failure the AI service answered in the stream: its class follows the code's status, as the service's own line. */
const upstreamFailure = (code: string): Ending => ({
  reason: 'upstream_error',
  outcome: 'failure',
  level: 'warn',
  error_class: classifyError(
    Object.prototype.hasOwnProperty.call(CODE_STATUS, code)
      ? CODE_STATUS[code]
      : 500,
  ),
  code,
});

/** A frame from the AI service that would not parse: its type and size, never its data. */
export function logBadFrame(
  frame: 'RUN_FINISHED' | 'RUN_ERROR' | 'CUSTOM',
  dataLine: string,
): void {
  // A bad CUSTOM frame changes no outcome.
  logger[frame === 'CUSTOM' ? 'debug' : 'warn'](BAD_FRAME, {
    frame,
    bytes: Buffer.byteLength(dataLine),
    event_name: BAD_FRAME,
  });
}

/** One client chat stream: its counters and its end line. */
export class ChatStreamRun {
  private readonly started = Date.now();
  private ttfbMs: number | undefined;
  private events = 0;
  private bytes = 0;
  /** A lone `\n` that ended the last chunk: the start of a terminator split across chunks. */
  private pendingNewline = false;
  private result: IAIResponse | null = null;
  private runError: { code: unknown } | undefined;
  private openError: unknown;
  private clientLeft = false;
  private ended = false;

  constructor(
    private readonly req: Request,
    private readonly res: ResponseWatchable &
      Partial<Pick<Response, 'headersSent' | 'write'>>,
  ) {
    res.on('close', () => {
      if (!res.writableEnded) this.clientLeft = true;
    });
    // A close that fired before this run was made (the handler awaited a check first) is not replayed.
    if (res.destroyed === true && !res.writableEnded) this.clientLeft = true;
  }

  /** Adds the conversation and agent to every later line of the request. */
  bind(ids: { conversationId: string; agentKey?: string }): void {
    bindLogContext({
      conversation_id: ids.conversationId,
      agent_id: ids.agentKey,
    });
  }

  /**
   * Opens the AI stream; remembers the error it throws, so the end line knows the call line reported it. While that
   * takes long the client is told that its question waits.
   */
  async open<T>(start: () => Promise<T>): Promise<T> {
    const waiting = setTimeout(() => {
      this.tellQueued();
    }, QUEUED_AFTER_MS);
    try {
      return await start();
    } catch (error) {
      this.openError = error;
      throw error;
    } finally {
      clearTimeout(waiting);
    }
  }

  private tellQueued(): void {
    const { res } = this;
    // Before the stream's head a failure still answers with its own status.
    if (res.headersSent !== true || res.writableEnded === true) return;
    res.write?.(
      frameAGUI(AGUIEventType.STATE_SNAPSHOT, {
        snapshot: { status: 'queued' },
      }),
    );
    // `compression` holds small writes back until told.
    (res as { flush?: () => void }).flush?.();
  }

  /** A chunk from the AI service: bytes, SSE frames (`\n\n`, also across chunks), first-byte time. */
  observe(chunk: Buffer | string): void {
    this.ttfbMs ??= Date.now() - this.started;
    this.bytes += Buffer.byteLength(chunk);
    const parts = `${this.pendingNewline ? '\n' : ''}${chunk.toString()}`.split(
      '\n\n',
    );
    this.events += parts.length - 1;
    this.pendingNewline = parts[parts.length - 1]?.endsWith('\n') ?? false;
  }

  /** The run's final answer (the last one wins, as the handlers' `completeData`). */
  sawResult(result: IAIResponse | null): void {
    this.result = result;
  }

  /** The AI service's RUN_ERROR, with its raw `code` (the first one wins). */
  sawRunError(code: unknown): void {
    this.runError ??= { code };
  }

  /** Writes the end line, once. Never throws. */
  end(how: StreamEnd): void {
    if (this.ended) return;
    this.ended = true;
    try {
      const { level, reason, ...fields } = this.ending(how);
      // On the request context, for a tracing plug-in to end the request's span in error although the stream answered 200.
      // A refusal before the stream's head is answered with its own status, which already says it.
      const refusedByStatus =
        reason === 'rejected' && this.res.headersSent !== true;
      if (fields.outcome === 'failure' && !refusedByStatus)
        markRequestFailed(fields.error_class ?? 'internal');
      logger[level](EVENT, {
        ...fields,
        reason: this.clientLeft ? 'client_disconnect' : reason,
        route: routeTemplate(this.req),
        events: this.events,
        bytes: this.bytes,
        ttfb_ms: this.ttfbMs,
        duration_ms: Date.now() - this.started,
        event_name: EVENT,
      });
    } catch {
      // A log line that cannot be written must never fail the stream it describes.
    }
  }

  /** The rows are matched in order; the first match wins. */
  private ending(how: StreamEnd): Ending {
    if (how.kind === 'abandoned') {
      return {
        reason: 'client_disconnect',
        outcome: 'partial',
        level: 'warn',
        code: 'detached_cap',
      };
    }
    return how.kind === 'answered'
      ? this.answered()
      : this.failed(how.error, how.fromStream === true);
  }

  private answered(): Ending {
    const { result } = this;
    if (result?.status === 'stopped') {
      return { reason: 'cancelled', outcome: 'partial', level: 'info' };
    }
    if (result && isClassifiedFailureAnswer(result)) {
      return upstreamFailure(safeCode(result.errorCode));
    }
    if (result)
      return { reason: 'completed', outcome: 'success', level: 'info' };
    return upstreamFailure(
      this.runError ? safeCode(this.runError.code) : 'no_response',
    );
  }

  private failed(error: unknown, fromStream: boolean): Ending {
    // A removal or Stop cleared the run's lease: the designed end, not an internal error (L6 P6).
    if (error instanceof LeaseLostError) {
      return { reason: 'fenced', outcome: 'partial', level: 'info' };
    }
    const errorClass = classifyError(error);
    // The AI call's own line already reported it at its level: say how the stream ended, at INFO.
    if (
      (fromStream || error === this.openError) &&
      !OUR_FAULT.has(errorClass)
    ) {
      return {
        reason: 'upstream_error',
        outcome: 'failure',
        level: 'info',
        error_class: errorClass,
      };
    }
    if (error instanceof BaseError && error.statusCode < 500) {
      return {
        reason: 'rejected',
        outcome: 'failure',
        level: levelFor(errorClass),
        error_class: errorClass,
        error_type: error.name,
      };
    }
    const requestClass = classifyRequestError(error, 500);
    return {
      reason: 'internal_error',
      outcome: 'failure',
      level: levelFor(requestClass),
      error_class: requestClass,
      error,
      error_type: error instanceof Error ? error.name : undefined,
    };
  }
}
