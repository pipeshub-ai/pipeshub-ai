/**
 * AG-UI protocol helpers for the Node.js proxy layer — see the AG-UI
 * migration plan. Node intercepts a handful of event names to persist
 * conversations to Mongo, keying off the AG-UI names
 * (`RUN_FINISHED`/`RUN_ERROR`/`CUSTOM{name:"ask_user_question"}`), and
 * Node's own outbound frames (the early `connected` event, the
 * re-emitted `complete`) are reframed to `CUSTOM`/`RUN_FINISHED` too.
 *
 * AG-UI is the only supported wire protocol; the legacy SSE format has
 * been removed. `LEGACY_PROTOCOL` and the (now unreachable) legacy
 * formatting branches remain in this proxy layer purely as dead code to
 * minimize churn — no caller can select them anymore. See
 * `resolveProtocol()`.
 */

import type { IAIResponse } from '../types/conversation.interfaces';

export const AGUI_PROTOCOL = 'agui' as const;
export const LEGACY_PROTOCOL = 'legacy' as const;
export type SSEProtocol = typeof AGUI_PROTOCOL | typeof LEGACY_PROTOCOL;

/**
 * AG-UI is the only supported protocol — always resolve to it regardless
 * of what the caller sends. Kept as a function (rather than inlining the
 * constant at call sites) so the protocol can be reintroduced as a real
 * negotiation later without touching every call site.
 */
export const resolveProtocol = (
  _body?: Record<string, unknown>,
  _query?: Record<string, unknown>,
): SSEProtocol => AGUI_PROTOCOL;

export const isAGUI = (protocol: SSEProtocol | undefined): boolean =>
  protocol === AGUI_PROTOCOL;

/**
 * One AG-UI event, hybrid-framed exactly like the Python side's
 * `protocol/agui.py::frame()` — `event:` line carries the AG-UI type
 * name (so this file's own line-based parsing, and the frontend's
 * `parseSSEBuffer`, keep working unchanged), `data:` carries the full
 * AG-UI JSON including `"type"`.
 */
export const frameAGUI = (
  type: string,
  fields: Record<string, unknown> = {},
): string => `event: ${type}\ndata: ${JSON.stringify({ type, ...fields })}\n\n`;

/**
 * The AG-UI custom event that names a call which acts outside the chat once every check let it through, whoever
 * allowed it: its `TOOL_CALL_START` came before the checks. Its reply is not generated again.
 */
export const TOOL_CALL_ALLOWED = 'tool_call_allowed';

/** AG-UI type names this proxy layer needs to recognize on the wire. */
export const AGUIEventType = {
  RUN_STARTED: 'RUN_STARTED',
  RUN_FINISHED: 'RUN_FINISHED',
  RUN_ERROR: 'RUN_ERROR',
  STATE_SNAPSHOT: 'STATE_SNAPSHOT',
  CUSTOM: 'CUSTOM',
  // Root-run text deltas — fed to StreamedContentAccumulator for the
  // passive-disconnect partial save; otherwise forwarded through untouched.
  TEXT_MESSAGE_CONTENT: 'TEXT_MESSAGE_CONTENT',
  // An approved call's start is kept on a stopped reply, so it isn't regenerated.
  TOOL_CALL_START: 'TOOL_CALL_START',
} as const;

/** AG-UI `RUN_ERROR.code` for Mongo; falls back to the proxy default. */
export const aguiErrorCodeFromPayload = (
  errorData: Record<string, unknown>,
): string => {
  const code = errorData.code;
  return typeof code === 'string' && code.trim()
    ? code.trim()
    : 'streaming_error';
};

/** Same `type` + `code` Node sends on the wire, stored on `conversationErrors.metadata`. */
export const aguiRunErrorMetadata = (code: string): Map<string, string> =>
  new Map([
    ['type', AGUIEventType.RUN_ERROR],
    ['code', code],
  ]);

/** What a RUN_FINISHED / RUN_ERROR frame means for the user's run. */
export type RunFrame =
  /** The root run's RUN_FINISHED: its `result` is the answer. */
  | { kind: 'answer'; result: IAIResponse }
  /** The root run's RUN_ERROR. */
  | { kind: 'error'; data: Record<string, unknown> }
  /** A sub-agent's frame, or a root RUN_FINISHED without a `result`: forwarded, no outcome. */
  | { kind: 'pass' }
  /**
   * A frame Node cannot read: data that is empty or does not parse, a payload
   * that is not an object, or a root `result` without a string `answer` or with
   * `citations` that are not a list. It is not forwarded and decides no outcome,
   * so the run ends on Node's own awaited no-answer path: the browser would
   * otherwise settle the turn from it (or show an error with no message) ahead
   * of Node's error that carries the saved text.
   */
  | { kind: 'bad' };

const isObject = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value);

/**
 * Only the root run's frames end or fail the user's run. A sub-agent's
 * (`parentRunId` set) is handed back to its parent as a tool result
 * (agui_emitter.py), the same rule the frontend applies (agui-event-handler.ts).
 */
export const readRunFrame = (
  eventType: typeof AGUIEventType.RUN_FINISHED | typeof AGUIEventType.RUN_ERROR,
  dataLine: string,
): RunFrame => {
  let data: unknown;
  try {
    data = JSON.parse(dataLine);
  } catch {
    return { kind: 'bad' };
  }
  if (!isObject(data)) return { kind: 'bad' };
  const fromSubAgent = Boolean(data.parentRunId);
  if (fromSubAgent) return { kind: 'pass' };
  if (eventType === AGUIEventType.RUN_ERROR) return { kind: 'error', data };
  const { result } = data;
  if (!isObject(result)) return { kind: 'pass' };
  // An empty answer is valid (a run waiting for the user's input).
  const readable =
    typeof result.answer === 'string' &&
    (result.citations === undefined || Array.isArray(result.citations));
  return readable
    ? { kind: 'answer', result: result as unknown as IAIResponse }
    : { kind: 'bad' };
};
