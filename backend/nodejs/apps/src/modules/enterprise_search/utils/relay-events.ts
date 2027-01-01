import {
  DASHBOARD_PROPOSAL_PART,
  proposalIn,
} from '../../agent-harness/domain/dashboard-proposals';
import { AGUI_CUSTOM } from '../../agent-harness/projection/frames';
import { LABEL_ROW_FIELDS } from '../services/conversation/privacy/label.types';
import {
  flushAnswerDelta,
  sanitizeAnswerDelta,
  sanitizeAnswerMessage,
  sanitizePartialAnswerMarkdown,
  type AnswerDeltaState,
} from './answer-sanitizer';

/**
 * What of the AI backend's stream reaches the asker's browser. An event type, a custom event name or a field that is
 * not named here is dropped, so a field or event the AI backend adds later (a run's label among them) stays on the
 * server until it is named. A state snapshot is the asker's own run's state and goes whole, as the AI backend sent it,
 * without any label in it; the final one's answer is made safe as a stored answer is.
 */

/** Fields every forwarded event may carry. */
const BASE = ['type', 'runId', 'parentRunId', 'threadId'];

const FIELDS: Record<string, readonly string[]> = {
  RUN_STARTED: [],
  // Only a nested run's end is forwarded; the root run's carries the answer, which Node saves and sends itself.
  RUN_FINISHED: [],
  // `details` says what the asker's client can offer to fix the failure (Connect for each missing tool), as main sent it.
  RUN_ERROR: ['message', 'code', 'details'],
  STEP_STARTED: ['stepName'],
  STEP_FINISHED: ['stepName'],
  TEXT_MESSAGE_START: ['messageId', 'role'],
  TEXT_MESSAGE_CONTENT: ['messageId', 'delta'],
  TEXT_MESSAGE_END: ['messageId'],
  REASONING_START: ['messageId'],
  REASONING_MESSAGE_START: ['messageId', 'role'],
  REASONING_MESSAGE_CONTENT: ['messageId', 'delta'],
  REASONING_MESSAGE_END: ['messageId'],
  REASONING_END: ['messageId'],
  TOOL_CALL_START: [
    'toolCallId',
    'toolCallName',
    'parentMessageId',
    'displayName',
    'approved',
    'approvalAnswer',
    'approvalReason',
  ],
  TOOL_CALL_ARGS: ['toolCallId', 'delta', 'argsSummary', 'argsPreview'],
  TOOL_CALL_END: ['toolCallId'],
  TOOL_CALL_RESULT: [
    'toolCallId',
    'messageId',
    'content',
    'role',
    'status',
    'resultSummary',
    'approval',
    'resultView',
    // A failed call's reason and that it sent nothing: the live row words the failure as a reload does.
    'errorCode',
    'nothingSent',
  ],
  STATE_DELTA: ['delta'],
  STATE_SNAPSHOT: ['snapshot'],
  CUSTOM: ['name', 'value'],
  HEARTBEAT: [],
  // The classic loop's notice before it retries a model call that failed for a moment, as main passed it on.
  status: ['status', 'message'],
};

/** Each forwarded event type, with the fields it may carry. */
export const RELAYED_EVENT_FIELDS: ReadonlyMap<
  string,
  ReadonlySet<string>
> = new Map(
  Object.entries(FIELDS).map(([type, fields]) => [
    type,
    new Set([...BASE, ...fields]),
  ]),
);

/** The custom events the asker's client acts on. */
export const RELAYED_CUSTOM_EVENTS: ReadonlySet<string> = new Set([
  'ask_user_question',
  'message_discarded',
  'tool_call_allowed',
  'tool_unavailable',
  'tools_unavailable',
  'artifact',
  // A dashboard the run suggests to the asker, whose connection alone this relay writes to.
  AGUI_CUSTOM.DASHBOARD_PROPOSED,
  // Asked for by an evaluation client, for its own run.
  'retrieval_context',
  'run_usage',
]);

/** The answer-state paths the client reads: the numbered copy of the answer, its citations, and artifacts. */
const STATE_PATHS: ReadonlySet<string> = new Set([
  '/normalizedAnswer',
  '/rawLength',
  '/citations',
  '/confidence',
  '/discarded',
  '/artifacts/-',
]);

const LABEL_FIELDS: ReadonlySet<string> = new Set(LABEL_ROW_FIELDS);

/** Deeper than any value an event carries today: a subtree past it is dropped, not sent unread. */
const MAX_DEPTH = 32;

type Frame = Record<string, unknown>;

/** An id field of a frame as key text: the protocol's ids are strings, and a frame without one keys as ''. */
const idText = (value: unknown): string =>
  typeof value === 'string' ? value : '';

const isPlain = (value: unknown): value is Frame =>
  value !== null && typeof value === 'object' && !Array.isArray(value);

const frameOf = (type: string, frame: Frame): string =>
  `event: ${type}\ndata: ${JSON.stringify(frame)}\n\n`;

/**
 * `value` without any label held under one of the label fields' names; a plain value of the same name is kept, but for
 * `carriedThread`, which is one itself.
 */
function withoutNestedLabels(value: unknown, depth: number): unknown {
  if (value === null || typeof value !== 'object') return value;
  if (depth >= MAX_DEPTH) return null;
  if (Array.isArray(value)) {
    return value.map((item) => withoutNestedLabels(item, depth + 1));
  }
  // A dashboard may name a query as a label field is named: it goes whole, by its own fields.
  if ((value as Frame).type === DASHBOARD_PROPOSAL_PART)
    return { type: DASHBOARD_PROPOSAL_PART, ...proposalIn(value) };
  const out: Frame = {};
  for (const [key, item] of Object.entries(value as Frame)) {
    if (
      key === 'carriedThread' ||
      (LABEL_FIELDS.has(key) && item !== null && typeof item === 'object')
    ) {
      continue;
    }
    out[key] = withoutNestedLabels(item, depth + 1);
  }
  return out;
}

function snapshotFrame(frame: Frame): Frame {
  const { snapshot, ...rest } = frame;
  if (!isPlain(snapshot)) return rest;
  // What the run's tools read stays on the server, as its label does.
  const {
    sourcesRead: _read,
    sourcesGiven: _given,
    ...whole
  } = withoutNestedLabels(snapshot, 0) as Frame;
  if (whole.final !== true) return { ...rest, snapshot: whole };
  // The answer and its text parts as the saved answer has them.
  const safe = sanitizeAnswerMessage({
    messageType: 'bot_response',
    content: whole.answer,
    parts: whole.parts,
  });
  return {
    ...rest,
    snapshot: {
      ...whole,
      ...(typeof whole.answer === 'string' && { answer: safe.content }),
      ...(Array.isArray(whole.parts) && { parts: safe.parts }),
    },
  };
}

/**
 * The classic loop's retry notice (`{status: 'retrying', message}`), so the asker's client shows the retry instead of a
 * stream that seems to hang: its two fields alone, as main sent them; '' when either is not text.
 */
function statusFrame(frame: Frame): string {
  const { status, message } = frame;
  if (typeof status !== 'string' || typeof message !== 'string') return '';
  return frameOf('status', { status, message });
}

const CONTENT_OF: Record<string, string> = {
  TEXT_MESSAGE_END: 'TEXT_MESSAGE_CONTENT',
  REASONING_MESSAGE_END: 'REASONING_MESSAGE_CONTENT',
};

/**
 * One relay per stream: it keeps the answer sanitiser's state for each text message the stream writes.
 * `forwardsToo` names the custom events the turn extension forwards besides the shared list: those it stores as cards and
 * those its client acts on, drawn as they come.
 */
export class StreamRelay {
  private readonly deltas = new Map<string, AnswerDeltaState>();
  /** What the last closing state said its run read (`sourcesRead`), which no frame carries on. */
  read: unknown;
  /** What a frame before it said the run read so far (`sourcesRead` beside its fields), which none carries on either. */
  readSoFar: unknown;
  /** The run reads as a service agent, which its answer's frames say and none carries on. */
  asAgent = false;

  constructor(
    private readonly forwardsToo: (eventName: string) => boolean = () => false,
  ) {}

  /** The frames the browser gets for one AI-backend frame: '' when none. */
  relay(eventType: string | undefined, data: string): string {
    if (eventType === undefined || data === '') return '';
    let parsed: unknown;
    try {
      parsed = JSON.parse(data);
    } catch {
      return '';
    }
    if (!isPlain(parsed)) return '';
    const isFinal =
      eventType === 'STATE_SNAPSHOT' &&
      isPlain(parsed.snapshot) &&
      parsed.snapshot.final === true;
    // Said once, beside whatever frame came next: also one that goes no further than here.
    if (!isFinal && parsed.sourcesRead !== undefined)
      this.readSoFar = parsed.sourcesRead;
    const fields = RELAYED_EVENT_FIELDS.get(eventType);
    if (!fields) return '';
    const frame: Frame = { type: eventType };
    for (const [key, value] of Object.entries(parsed)) {
      if (key !== 'type' && fields.has(key)) frame[key] = value;
    }
    switch (eventType) {
      case 'CUSTOM':
        return this.custom(frame);
      case 'STATE_SNAPSHOT':
        if (isFinal) this.read = parsed.sourcesRead;
        return frameOf(eventType, snapshotFrame(frame));
      case 'STATE_DELTA':
        this.asAgent ||= parsed.asAgent === true;
        return this.stateDelta(frame);
      case 'status':
        return statusFrame(frame);
      case 'RUN_ERROR':
        if ('details' in frame)
          frame.details = withoutNestedLabels(frame.details, 0);
        return frameOf(eventType, frame);
      case 'TEXT_MESSAGE_CONTENT':
      case 'REASONING_MESSAGE_CONTENT':
        return this.textDelta(eventType, frame);
      case 'TEXT_MESSAGE_END':
      case 'REASONING_MESSAGE_END':
        return this.textEnd(eventType, frame);
      default:
        return frameOf(eventType, frame);
    }
  }

  private custom(frame: Frame): string {
    const { name } = frame;
    if (
      typeof name !== 'string' ||
      !(RELAYED_CUSTOM_EVENTS.has(name) || this.forwardsToo(name))
    ) {
      return '';
    }
    if (name === 'message_discarded') {
      const messageId = (frame.value as { messageId?: unknown } | undefined)
        ?.messageId;
      this.deltas.delete(
        this.keyOf('TEXT_MESSAGE_CONTENT', { ...frame, messageId }),
      );
    }
    if (name === AGUI_CUSTOM.DASHBOARD_PROPOSED) {
      const value = proposalIn(frame.value);
      return value === undefined ? '' : frameOf('CUSTOM', { ...frame, value });
    }
    if ('value' in frame) frame.value = withoutNestedLabels(frame.value, 0);
    return frameOf('CUSTOM', frame);
  }

  private stateDelta(frame: Frame): string {
    if (!Array.isArray(frame.delta)) return '';
    const ops: Frame[] = [];
    for (const op of frame.delta as unknown[]) {
      if (
        !isPlain(op) ||
        typeof op.op !== 'string' ||
        typeof op.path !== 'string' ||
        !STATE_PATHS.has(op.path)
      ) {
        continue;
      }
      let value: unknown;
      if (op.path === '/normalizedAnswer' && typeof op.value === 'string') {
        try {
          // The whole answer so far, on every chunk: a partial text, never asked for again, so nothing of it is kept.
          value = sanitizePartialAnswerMarkdown(op.value);
        } catch {
          continue;
        }
      } else {
        value = withoutNestedLabels(op.value, 0);
      }
      ops.push({ op: op.op, path: op.path, ...('value' in op && { value }) });
    }
    return ops.length > 0
      ? frameOf('STATE_DELTA', { ...frame, delta: ops })
      : '';
  }

  private textDelta(type: string, frame: Frame): string {
    if (typeof frame.delta !== 'string') return '';
    const key = this.keyOf(type, frame);
    let next: { state: AnswerDeltaState; out: string };
    try {
      next = sanitizeAnswerDelta(this.deltas.get(key), frame.delta);
    } catch {
      return '';
    }
    this.deltas.set(key, next.state);
    return frameOf(type, { ...frame, delta: next.out });
  }

  /** A message's end, after whatever the sanitiser still held back of it. */
  private textEnd(type: string, frame: Frame): string {
    const contentType = CONTENT_OF[type] as string;
    const key = this.keyOf(contentType, frame);
    const state = this.deltas.get(key);
    this.deltas.delete(key);
    let held = '';
    if (state !== undefined) {
      try {
        held = flushAnswerDelta(state).out;
      } catch {
        held = '';
      }
    }
    const { type: _type, ...ids } = frame;
    const flush =
      held === ''
        ? ''
        : frameOf(contentType, { type: contentType, ...ids, delta: held });
    return flush + frameOf(type, frame);
  }

  private keyOf(contentType: string, frame: Frame): string {
    return `${contentType}:${idText(frame.runId)}:${idText(frame.messageId)}`;
  }
}
