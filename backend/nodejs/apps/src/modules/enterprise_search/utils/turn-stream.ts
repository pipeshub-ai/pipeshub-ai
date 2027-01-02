import type { SourcesGiven } from '../../agent-harness/domain/sources-given';
import {
  MAX_SOURCES_READ,
  readAsAgent,
  type SourcesRead,
} from '../../agent-harness/domain/sources-read';
import { Readable } from 'stream';
import { Response } from 'express';
import { Logger } from '../../../libs/services/logger.service';
import { GatewayTimeoutError } from '../../../libs/errors/http.errors';
import { classifyError, levelFor } from '../../../libs/utils/error-class';
import {
  IAIModel,
  IAIResponse,
  TurnSession,
} from '../types/conversation.interfaces';
import type { CitationDto } from '../../../libs/repositories/conversation';
import type { TurnRow } from '../services/conversation/turn/turn-extension';
import { toPlain } from '../../../libs/repositories/plain';
import { LeaseLostError } from '../services/conversation/turn/run-lease';
import { TurnGate } from '../services/conversation/turn/turn-gate';
import {
  outcomeForStatus,
  TurnOutcome,
} from '../services/conversation/turn/turn-lifecycle';
import {
  stampTurnRow,
  TurnRun,
  turnWrite,
} from '../services/conversation/turn/turn-run';
import {
  LiveAnswer,
  LiveAnswerSnapshot,
  LiveAnswerStatus,
  LiveCitation,
  LiveCitationMetadata,
  TurnStreamExtension,
} from '../services/conversation/turn/turn-extension';
import {
  conversationExtensions,
  extensionRelays,
} from '../services/conversation/conversation-extensions';
import { trackRun } from './active-runs';
import {
  AGUIEventType,
  aguiErrorCodeFromPayload,
  frameAGUI,
  readRunFrame,
  TOOL_CALL_ALLOWED,
} from './agui';
import { AIRequestRefusedError } from './ai-stream';
import { ChatStreamRun, logBadFrame, type StreamEnd } from './chat-stream-run';
import {
  CHAT_ERROR_MESSAGES,
  userFacingChatError,
} from './chat-error-messages';
import { UpstreamAbortHandle } from './stream-lifecycle';
import { storedCardForm } from '../../../libs/utils/card-options-access';
import {
  appendMessages,
  attachPopulatedCitations,
  markAgentConversationFailed,
  markConversationFailed,
  saveCompletedTurn,
  savePartialConversation,
  searchDegradedMeta,
  StreamFrame,
  turnViewerId,
} from './utils';
import { stripModelAuthoredMarkers } from './answer-markers';
import { StreamRelay } from './relay-events';
import { CheckedRelay } from './checked-relay';
import type { LiveSources } from '../../agent-harness/projection/live-sources';
import {
  withoutLabelFields,
  withoutSourcesRead,
} from '../services/conversation/privacy/label';

const logger = Logger.getInstance({ service: 'Turn stream' });

export const RUN_ID_HEADER = 'X-Run-Id';

/** `compression` middleware adds `flush`; plain Node responses do not. */
const flushResponse = (res: Response): void => {
  (res as Response & { flush?: () => void }).flush?.();
};

const messageOf = (error: unknown): string =>
  error instanceof Error ? error.message : String(error);

const stackOf = (error: unknown): string | undefined =>
  error instanceof Error ? error.stack : undefined;

/** Sends the SSE response headers; the run id, when there is one, rides in a header. */
export const writeSseHead = (res: Response, runId?: string): void => {
  res.writeHead(200, {
    'Content-Type': 'text/event-stream; charset=utf-8',
    'Cache-Control': 'no-cache',
    Connection: 'keep-alive',
    'Access-Control-Allow-Origin': '*',
    'X-Accel-Buffering': 'no',
    ...(runId && { [RUN_ID_HEADER]: runId }),
  });
};

/** What the first frame tells the browser about a conversation Node just created. */
export interface ConversationCreatedFrame {
  conversationId: string;
  title?: string;
  projectId?: string;
  runId?: string;
  /** Fields the turn extension adds. */
  [field: string]: unknown;
}

/** The `conversation_created` frame that links the stream to its conversation (and, with a lease, its run). */
export const writeConversationCreated = (
  res: Response,
  value: ConversationCreatedFrame,
): void => {
  res.write(
    frameAGUI(AGUIEventType.CUSTOM, {
      name: 'conversation_created',
      value,
    }),
  );
  flushResponse(res);
};

/** Opens the SSE response and sends the first frame; the run id rides in a header and in that frame. */
export const openTurnSse = (
  res: Response,
  conversationId: string,
  runId?: string,
  extraFields: Record<string, unknown> = {},
): void => {
  writeSseHead(res, runId);
  writeConversationCreated(res, {
    conversationId,
    ...(runId && { runId }),
    ...extraFields,
  });
};

const runErrorFrame = (message: string, code: string): string =>
  frameAGUI(AGUIEventType.RUN_ERROR, { message, code });

/** The run was stopped by the server, not failed; the browser already treats `abort` as a stop. */
export const STOPPED_FRAME = runErrorFrame(
  'This answer was stopped. Ask again.',
  'abort',
);

/** This process is shutting down: the run stopped and its partial answer was saved. */
export const SHUTDOWN_FRAME = runErrorFrame(
  'PipesHub is restarting. Your answer so far was saved.',
  'abort',
);

/** This process is shutting down during a regeneration: the answer it was to replace stays. */
export const REGENERATE_SHUTDOWN_FRAME = runErrorFrame(
  CHAT_ERROR_MESSAGES.interrupted,
  'abort',
);

export const TIMEOUT_FRAME = runErrorFrame(
  CHAT_ERROR_MESSAGES.timedOut,
  'timeout',
);

/** The answer of a run stopped before it ended: what streamed, shaped as the AI backend's own stopped answer. */
export const stoppedAnswer = (
  content: Pick<StreamedTranscript, 'getText' | 'getParts' | 'getSourcesRead'>,
): IAIResponse => {
  const parts = content.getParts();
  const sourcesRead = content.getSourcesRead();
  // The AI backend's stopped answer carries only these fields too.
  const answer: Pick<
    IAIResponse,
    'answer' | 'citations' | 'status' | 'parts' | 'sourcesRead'
  > = {
    // Only the backend appends artifact and download cards to a finished answer.
    answer: stripModelAuthoredMarkers(content.getText()),
    citations: [],
    status: 'stopped',
    ...(parts.length > 0 && { parts }),
    ...(sourcesRead && { sourcesRead }),
  };
  return answer as IAIResponse;
};

type MessagePart = NonNullable<IAIResponse['parts']>[number];

/** The frames a run's transcript is built from: a stopped run's, and what the chat's other readers see of it. */
const TRANSCRIPT_FRAMES: ReadonlySet<string> = new Set([
  AGUIEventType.TEXT_MESSAGE_CONTENT,
  AGUIEventType.TOOL_CALL_START,
  'TOOL_CALL_ARGS',
  'TOOL_CALL_RESULT',
  // The AI backend's numbered copy of the answer so far (`AGUIFormatter.answer_delta`).
  'STATE_DELTA',
  // Where each model call's text begins, and the call the AI backend discards (`message_discarded`).
  'TEXT_MESSAGE_START',
  AGUIEventType.CUSTOM,
]);

/** The AG-UI custom event that drops a model call that failed mid-stream, or a reply a hook overruled. */
const MESSAGE_DISCARDED = 'message_discarded';

/** The AI backend's numbered copy of the answer so far, and where in the streamed text it was taken. */
interface NumberedCopy {
  text: string;
  citations: readonly LiveCitation[];
  /** The length of the streamed answer (UTF-16) when it was taken: what streamed after it follows the copy. */
  from: number;
}

const NO_CITATIONS: readonly LiveCitation[] = [];

const stringOr = (value: unknown): string | undefined =>
  typeof value === 'string' ? value : undefined;
const numbersOr = (value: unknown): number[] | undefined => {
  if (!Array.isArray(value)) return undefined;
  const numbers = (value as unknown[]).filter(
    (n): n is number => typeof n === 'number',
  );
  return numbers.length === value.length ? numbers : undefined;
};
const boxesOr = (
  value: unknown,
): Array<{ x: number; y: number }> | undefined => {
  if (!Array.isArray(value)) return undefined;
  const boxes = (value as unknown[]).flatMap((box) => {
    const { x, y } = (box ?? {}) as { x?: unknown; y?: unknown };
    return typeof x === 'number' && typeof y === 'number' ? [{ x, y }] : [];
  });
  return boxes.length === value.length ? boxes : undefined;
};

/**
 * One citation of the AI backend's numbered copy, cut to the fields a citation chip draws that the saved citation also
 * keeps (`citation.schema`); anything else it carries (`virtualRecordId`, scores, raw record metadata) stays here.
 */
export function toLiveCitation(raw: unknown): LiveCitation | undefined {
  if (typeof raw !== 'object' || raw === null) return undefined;
  const { content, chunkIndex, citationType, metadata } = raw as Record<
    string,
    unknown
  >;
  if (typeof content !== 'string' || typeof chunkIndex !== 'number')
    return undefined;
  if (typeof metadata !== 'object' || metadata === null) return undefined;
  const m = metadata as Record<string, unknown>;
  if (typeof m.recordId !== 'string') return undefined;
  const fields: LiveCitationMetadata = {
    recordId: m.recordId,
    recordName: stringOr(m.recordName),
    recordType: stringOr(m.recordType),
    origin: stringOr(m.origin),
    connector: stringOr(m.connector),
    connectorId: stringOr(m.connectorId),
    connectorInstanceName: stringOr(m.connectorInstanceName),
    mimeType: stringOr(m.mimeType),
    extension: stringOr(m.extension),
    webUrl: stringOr(m.webUrl),
    previewRenderable:
      typeof m.previewRenderable === 'boolean'
        ? m.previewRenderable
        : undefined,
    hideWeburl: typeof m.hideWeburl === 'boolean' ? m.hideWeburl : undefined,
    pageNum: numbersOr(m.pageNum),
    blockNum: numbersOr(m.blockNum),
    bounding_box: boxesOr(m.bounding_box),
    updatedAt: stringOr(m.updatedAt),
  };
  // Absent fields are left out, not sent as `undefined`.
  const kept = Object.fromEntries(
    Object.entries(fields).filter(([, v]) => v !== undefined),
  ) as unknown as LiveCitationMetadata;
  return {
    content,
    chunkIndex,
    citationType: typeof citationType === 'string' ? citationType : '',
    metadata: kept,
  };
}

/**
 * What a run streamed, in the shape the AI backend saves an answer in: the text written between
 * tool calls, the tool calls, and the text after the last one as the answer so far. A run the
 * server stops saves it, so its steps stay on the answer as a finished answer's do.
 */
export class StreamedTranscript {
  private rootRunId?: string;
  private readonly parts: MessagePart[] = [];
  private readonly calls = new Map<string, MessagePart>();
  private numbered?: NumberedCopy;
  /** Numbered copies are read only for a run someone else watches (`followNumberedCopies`). */
  private followsNumbered = false;
  /** The last numbered copy that named its citations: the AI backend leaves them out of the ones after it until they change. */
  private citingFrame?: string;
  /** Where each model call's text began: the part it went into, and that part's length then. */
  private readonly callStarts = new Map<
    string,
    { index: number; offset: number }
  >();
  /** A call was discarded: numbered copies wait for the one the AI backend marks as written after it. */
  private awaitingDiscard = false;
  /**
   * Where the latest model call's text began (`TEXT_MESSAGE_START`). The asker's answer starts there: a reply the AI
   * backend asked the model again after, without discarding it, is a step before it.
   */
  private answerStart?: { index: number; offset: number };
  /** The records the run has read as a service agent, sub-agents' included; undefined when it said of none. */
  private readAsAgent?: Set<string>;

  /** Reads the AI backend's numbered copies of the answer too: for a run the chat's other readers watch. */
  followNumberedCopies(): void {
    this.followsNumbered = true;
  }

  /** One AG-UI frame of the stream: its type and its JSON. */
  feed(type: string | undefined, data: string): void {
    if (type === undefined || !TRANSCRIPT_FRAMES.has(type)) return;
    // Only numbered copies of the answer, and only while someone watches: a solo run parses none of them.
    if (type === 'STATE_DELTA') {
      if (!data.includes('/normalizedAnswer')) return;
      if (data.includes('"/citations"')) this.citingFrame = data;
      if (!this.followsNumbered) return;
    }
    // Of the custom events, only a discarded model call and an action that was let through.
    if (
      type === AGUIEventType.CUSTOM &&
      !data.includes(MESSAGE_DISCARDED) &&
      !data.includes(TOOL_CALL_ALLOWED)
    ) {
      return;
    }
    let frame: Record<string, unknown>;
    try {
      frame = JSON.parse(data) as Record<string, unknown>;
    } catch {
      // Not ours to fail: the frame is still forwarded.
      return;
    }
    // Whichever run of the tree says it: a sub-agent reads for the answer too.
    this.takeRead(frame.sourcesRead);
    const { toolCallId } = frame;
    if (type === 'TEXT_MESSAGE_START') {
      if (!this.fromRoot(frame)) return;
      const start = this.markCallStart(frame.messageId);
      // A new model call (not a replay of one) starts the answer again, as the asker's browser does: its numbered copy
      // is the new reply's, and the wait for the copy written after a discard ends.
      if (start) {
        this.answerStart = start;
        this.numbered = undefined;
        this.awaitingDiscard = false;
      }
    } else if (
      type === AGUIEventType.CUSTOM &&
      frame.name === TOOL_CALL_ALLOWED
    ) {
      this.allowCall(frame.value);
    } else if (type === AGUIEventType.CUSTOM) {
      if (frame.name !== MESSAGE_DISCARDED || !this.fromRoot(frame)) return;
      this.discardCall(
        (frame.value as { messageId?: unknown } | undefined)?.messageId,
      );
    } else if (type === AGUIEventType.TEXT_MESSAGE_CONTENT) {
      if (typeof frame.delta !== 'string' || !this.fromRoot(frame)) return;
      this.markCallStart(frame.messageId);
      const last = this.parts[this.parts.length - 1];
      if (last?.type === 'text') {
        last.content = (last.content ?? '') + frame.delta;
      } else {
        this.parts.push({ type: 'text', content: frame.delta });
      }
    } else if (type === AGUIEventType.TOOL_CALL_START) {
      // A call a person approved is kept wherever it ran, so the reply is never regenerated.
      const kept = this.fromRoot(frame) || frame.approved === true;
      if (typeof toolCallId !== 'string' || !kept) return;
      const call: MessagePart = {
        type: 'tool_call',
        toolCallId,
        toolName:
          typeof frame.toolCallName === 'string' ? frame.toolCallName : 'tool',
        // Until its result arrives: a call the stop cut short is saved as stopped.
        status: 'blocked',
        ...(typeof frame.displayName === 'string' && {
          displayName: frame.displayName,
        }),
        ...(frame.approved === true && { approved: true }),
      };
      this.parts.push(call);
      this.calls.set(toolCallId, call);
      // The text before the call was a step, not the answer: so was its numbered copy.
      this.numbered = undefined;
    } else if (type === 'STATE_DELTA') {
      if (this.fromRoot(frame)) this.takeNumbered(frame.delta);
    } else if (type === 'TOOL_CALL_ARGS' || type === 'TOOL_CALL_RESULT') {
      const call = this.calls.get(String(toolCallId));
      if (!call) return;
      if (typeof frame.argsSummary === 'string') {
        call.argsSummary = frame.argsSummary;
      }
      if (typeof frame.resultSummary === 'string') {
        call.resultSummary = frame.resultSummary;
      }
      if (type === 'TOOL_CALL_RESULT') {
        call.status =
          typeof frame.status === 'string'
            ? (frame.status as MessagePart['status'])
            : 'completed';
      }
    }
  }

  /** Marks a call that acts outside the chat, and keeps a sub-agent's: its start was left out. */
  private allowCall(value: unknown): void {
    const { toolCallId, toolCallName } = (value ?? {}) as {
      toolCallId?: unknown;
      toolCallName?: unknown;
    };
    if (typeof toolCallId !== 'string') return;
    let call = this.calls.get(toolCallId);
    if (!call) {
      call = {
        type: 'tool_call',
        toolCallId,
        toolName: typeof toolCallName === 'string' ? toolCallName : 'tool',
        status: 'blocked',
      };
      this.parts.push(call);
      this.calls.set(toolCallId, call);
      this.numbered = undefined;
    }
    call.approved = true;
  }

  /** The legacy protocol's running full text, which replaces the answer so far. */
  setAccumulatedText(text: string): void {
    const last = this.parts[this.parts.length - 1];
    if (last?.type === 'text') {
      last.content = text;
    } else {
      this.parts.push({ type: 'text', content: text });
    }
  }

  /** The answer so far: the text after the last tool call. */
  getText(): string {
    const last = this.parts[this.parts.length - 1];
    return last?.type === 'text' ? (last.content ?? '') : '';
  }

  /**
   * The answer so far as the asker's browser shows it, with its steps: the AI backend's numbered copy (its citations
   * as numbered links), then everything streamed after the copy was taken. Without a copy, the text as streamed, none
   * of it numbered.
   */
  getLiveAnswer(): Required<LiveAnswerSnapshot> {
    const text = this.getText();
    const base = this.answerBase();
    const steps = [...this.getSteps(), ...this.earlierReplies(text, base)];
    const copy = this.numbered;
    if (!copy) {
      return {
        answer: text.slice(base),
        steps,
        citations: { settledLength: 0, items: NO_CITATIONS },
      };
    }
    return {
      answer: copy.text + text.slice(copy.from),
      steps,
      citations: { settledLength: copy.text.length, items: copy.citations },
    };
  }

  /** What came before the answer so far: the tool calls and the text written between them. */
  getSteps(): MessagePart[] {
    return this.parts[this.parts.length - 1]?.type === 'text'
      ? this.parts.slice(0, -1)
      : [...this.parts];
  }

  /** The transcript, its answer so far marked as the AI backend marks the answer (`isFinal`). */
  getParts(): MessagePart[] {
    if (this.parts.length === 0) return [];
    const answer: MessagePart & { isFinal: boolean } = {
      type: 'text',
      content: this.getText(),
      isFinal: true,
    };
    return [...this.getSteps(), answer];
  }

  /**
   * What the run said it had read as a service agent when it was cut off, for the answer saved without its end; never
   * complete, as it may have read more. Undefined for any other run: its answer says nothing of what it read.
   */
  getSourcesRead(): SourcesRead | undefined {
    return (
      this.readAsAgent && {
        recordIds: [...this.readAsAgent].sort(),
        complete: false,
        asAgent: true,
      }
    );
  }

  hasContent(): boolean {
    return this.parts.some(
      (part) => part.type === 'text' && part.content !== '',
    );
  }

  private takeRead(value: unknown): void {
    const read = readAsAgent(value);
    if (read === undefined) return;
    this.readAsAgent ??= new Set();
    for (const id of read) {
      if (this.readAsAgent.size >= MAX_SOURCES_READ) return;
      this.readAsAgent.add(id);
    }
  }

  /** Records where a model call's text begins; undefined for a call already recorded. */
  private markCallStart(
    messageId: unknown,
  ): { index: number; offset: number } | undefined {
    if (typeof messageId !== 'string' || this.callStarts.has(messageId)) {
      return undefined;
    }
    const last = this.parts[this.parts.length - 1];
    const start =
      last?.type === 'text'
        ? { index: this.parts.length - 1, offset: (last.content ?? '').length }
        : { index: this.parts.length, offset: 0 };
    this.callStarts.set(messageId, start);
    return start;
  }

  /** Where the asker's answer begins in the last text part: the latest model call's start, when it went there. */
  private answerBase(): number {
    const start = this.answerStart;
    const last = this.parts.length - 1;
    return start?.index === last && this.parts[last]?.type === 'text'
      ? start.offset
      : 0;
  }

  /** The replies before `base` in the last text part, one step each, as the asker's browser settles them. */
  private earlierReplies(text: string, base: number): MessagePart[] {
    if (base === 0) return [];
    const last = this.parts.length - 1;
    const cuts = [...this.callStarts.values()]
      .filter((s) => s.index === last && s.offset > 0 && s.offset < base)
      .map((s) => s.offset)
      .sort((a, b) => a - b);
    const bounds = [0, ...cuts, base];
    return bounds.slice(0, -1).flatMap((from, i): MessagePart[] => {
      const content = text.slice(from, bounds[i + 1]);
      return content.trim() !== '' ? [{ type: 'text', content }] : [];
    });
  }

  /**
   * A model call the AI backend discarded (it failed mid-stream and is retried, or a hook overruled the reply it
   * ended with) goes whole, as the saved answer and the asker's browser drop it: its text and every part after it.
   * Text a continued reply carried in from before it stays. Its numbered copies go too, and later ones wait for the
   * copy the AI backend writes after the discard.
   */
  private discardCall(messageId: unknown): void {
    this.numbered = undefined;
    this.awaitingDiscard = true;
    if (typeof messageId !== 'string') return;
    const start = this.callStarts.get(messageId);
    if (!start || start.index >= this.parts.length) return;
    const dropped =
      start.offset > 0
        ? this.parts.splice(start.index + 1)
        : this.parts.splice(start.index);
    const kept = this.parts[start.index];
    if (start.offset > 0 && kept?.type === 'text') {
      kept.content = (kept.content ?? '').slice(0, start.offset);
    }
    for (const part of dropped) {
      if (part.toolCallId !== undefined) this.calls.delete(part.toolCallId);
    }
    const isAfter = (other: { index: number; offset: number }): boolean =>
      other.index > start.index ||
      (other.index === start.index && other.offset >= start.offset);
    for (const [id, other] of this.callStarts) {
      if (isAfter(other)) this.callStarts.delete(id);
    }
    // The answer now starts where the discarded call did.
    if (this.answerStart && isAfter(this.answerStart)) this.answerStart = start;
  }

  /**
   * As the asker's browser takes a numbered copy: only once it covers all the answer streamed here (the AI backend
   * counts characters, not UTF-16 units), so one computed before the latest text arrived waits for the next. What
   * streams after it is appended to it. A copy may count characters the AI backend still holds back (the start of a
   * line that may become its confidence trailer): those stream later and are appended like any other text.
   */
  private takeNumbered(delta: unknown): void {
    if (!Array.isArray(delta)) return;
    // The frame is the AI backend's JSON: any element may be anything.
    const ops = delta as Array<
      { op?: unknown; path?: unknown; value?: unknown } | null | undefined
    >;
    const value = (path: string): unknown =>
      ops.find(
        (op) => (op?.op === 'replace' || op?.op === 'add') && op.path === path,
      )?.value;
    const normalized = value('/normalizedAnswer');
    const rawLength = value('/rawLength');
    if (typeof normalized !== 'string' || typeof rawLength !== 'number') return;
    if (value('/discarded') === true) {
      // The copy written after a discard ends the wait; the discarded call's text is already out (`discardCall`).
      this.awaitingDiscard = false;
    } else if (this.awaitingDiscard) {
      // Copies of the discarded call computed before it was dropped can still follow.
      return;
    }
    const text = this.getText();
    // What the AI backend counted: the latest model call's text, from where the asker's answer begins.
    if (rawLength < Array.from(text.slice(this.answerBase())).length) return;
    this.numbered = {
      text: normalized,
      citations: this.lastCitations(),
      from: text.length,
    };
  }

  /** The citations as the AI backend last named them, in this copy or in one before it. */
  private lastCitations(): readonly LiveCitation[] {
    if (this.citingFrame === undefined) return NO_CITATIONS;
    try {
      const { delta } = JSON.parse(this.citingFrame) as {
        delta: Array<{ path?: unknown; value?: unknown } | null>;
      };
      const cited = delta.find((op) => op?.path === '/citations')?.value;
      return Array.isArray(cited)
        ? cited.flatMap((raw) => toLiveCitation(raw) ?? [])
        : NO_CITATIONS;
    } catch {
      return NO_CITATIONS;
    }
  }

  // shortcut: a sub-agent's own steps are left out (the AI backend nests them under its call); add them if stopped delegations need them.
  private fromRoot(frame: Record<string, unknown>): boolean {
    if (typeof frame.parentRunId === 'string') return false;
    if (typeof frame.runId !== 'string') return true;
    this.rootRunId ??= frame.runId;
    return frame.runId === this.rootRunId;
  }
}

/**
 * When the server ends a run whose AI backend stalls; the handler's `TurnStreamExtension.runLimits` picks them. None is
 * set by default, so a stream that goes quiet is not ended for it, as on main.
 */
export interface RunLimits {
  /** No bytes at all for this long: the AI backend, or the connection to it, is gone. */
  readonly silenceMs?: number;
  /** Nothing but heartbeats for this long: a model or a tool hangs. */
  readonly idleMs?: number;
  /** Stands in for `idleMs` while a tool call is open, because a tool sends nothing until it ends. */
  readonly toolIdleMs?: number;
  /** Ends the run this long after its stream opened, however it progresses. */
  readonly maxMs?: number;
}

export type RunLimit = 'silence' | 'idle' | 'max';

/** No limit: an edition that wants one (the AI backend sends a heartbeat every 15 s) sets it in `runLimits`. */
export const DEFAULT_RUN_LIMITS: RunLimits = {};

const hasLimit = ({
  silenceMs,
  idleMs,
  toolIdleMs,
  maxMs,
}: RunLimits): boolean =>
  [silenceMs, idleMs, toolIdleMs, maxMs].some((ms) => ms !== undefined);

const WATCHDOG_TICK_MS = 5_000;

/** Holds one AI-backend stream to its limits, checking every 5 s; `onBreach` runs once. */
export class RunWatchdog {
  private readonly startedAt = Date.now();
  private lastByteAt = this.startedAt;
  private lastProgressAt = this.startedAt;
  private openToolCalls = 0;
  private partial = '';
  private readonly timer: NodeJS.Timeout;

  constructor(
    private readonly limits: RunLimits,
    onBreach: (limit: RunLimit) => void,
  ) {
    this.timer = setInterval(() => {
      const limit = this.breached(Date.now());
      if (limit === undefined) return;
      this.stop();
      onBreach(limit);
    }, WATCHDOG_TICK_MS);
    this.timer.unref();
  }

  /** Each chunk of the stream, as it arrives. */
  onChunk(chunk: Buffer | string): void {
    this.lastByteAt = Date.now();
    const frames = (this.partial + chunk.toString()).split('\n\n');
    this.partial = frames.pop() ?? '';
    for (const frame of frames) {
      const type = /^event:\s*(\S+)/m.exec(frame)?.[1];
      if (frame.trim() === '' || type === 'HEARTBEAT') continue;
      this.lastProgressAt = this.lastByteAt;
      if (type === 'TOOL_CALL_START') this.openToolCalls += 1;
      if (type === 'TOOL_CALL_END' && this.openToolCalls > 0) {
        this.openToolCalls -= 1;
      }
    }
  }

  stop(): void {
    clearInterval(this.timer);
  }

  private breached(now: number): RunLimit | undefined {
    const { silenceMs, idleMs, toolIdleMs, maxMs } = this.limits;
    const idle = this.openToolCalls > 0 ? (toolIdleMs ?? idleMs) : idleMs;
    if (maxMs !== undefined && now - this.startedAt >= maxMs) return 'max';
    if (silenceMs !== undefined && now - this.lastByteAt >= silenceMs)
      return 'silence';
    if (idle !== undefined && now - this.lastProgressAt >= idle) return 'idle';
    return undefined;
  }
}

export interface TurnStreamOptions {
  /** The stream's `chat_stream.end` line: fed the AI service's frames, ended once by whichever way the turn ends. */
  streamRun?: ChatStreamRun;
  res: Response;
  requestId?: string;
  startTime: number;
  orgId: { toString(): string } | string;
  conversation: TurnSession;
  run: TurnRun;
  gate: TurnGate;
  modelInfo: IAIModel;
  agent: boolean;
  upstreamAbort: UpstreamAbortHandle;
  /** Which custom events are stored as cards, and how the answering agent is named on the final frame. */
  extension?: TurnStreamExtension;
  /** The question this turn answers, the first row of a turn-only final frame. */
  question: TurnRow;
  /** Which rows the final frame carries, as the request asked (`streamFrameOf`). */
  frame: StreamFrame;
  /**
   * Whether the final frame counts the records the answer used (`recordsUsed`, beside `meta` and in it), as a
   * follow-up's does; a new conversation's final frame carries the conversation and `meta` alone.
   */
  countRecordsUsed?: boolean;
  /** What the asker can open of the sources the frames name; absent, the frames name them unchecked. */
  liveSources?: LiveSources;
  /** The saved conversation as the final frame shows it to the caller, given the new answer's id; absent, as saved. */
  finalView?: (
    conversation: Record<string, unknown>,
    answerId: unknown,
  ) => Promise<Record<string, unknown>>;
}

interface Finish {
  outcome: TurnOutcome;
  /** Last frame to send before ending the response; empty when the browser already has it. */
  frame: string;
}

type Frame = Record<string, unknown>;

const LIVE_STATUS: Record<TurnOutcome, LiveAnswerStatus> = {
  completed: 'complete',
  failed: 'failed',
  stopped: 'stopped',
  cancelled: 'stopped',
  duplicate: 'stopped',
  unstarted: 'stopped',
};

/**
 * The answer so far, for whoever else follows it: told in the order of the frames, so a copy is taken when it is queued
 * and holds nothing that came while it waited. What the asker lost by then goes from it when it is told.
 */
export class LiveCopies {
  private isQueued = false;
  /** More was streamed than the queued copy holds: another one is taken after it, so no more than one waits. */
  private isBehind = false;
  private hasEnded = false;

  constructor(
    private readonly live: LiveAnswer,
    private readonly content: StreamedTranscript,
    private readonly checked: CheckedRelay,
    private readonly conversationId: unknown,
  ) {}

  /** The answer changed. */
  tell(): void {
    if (this.hasEnded) return;
    this.isBehind = this.isQueued;
    if (this.isQueued) return;
    const copy = this.copy();
    this.isQueued = true;
    this.checked.after(() => {
      this.isQueued = false;
      this.pass(() => {
        if (copy) this.live.text(this.checked.shown(copy));
      });
      if (this.isBehind) this.tell();
    });
  }

  /** How the run ended, once its last frame's sources are settled. */
  end(outcome: TurnOutcome): void {
    if (this.hasEnded) return;
    this.hasEnded = true;
    const copy = this.copy();
    this.checked.after(() => {
      this.pass(() => {
        const shown = copy && this.checked.shown(copy);
        // The end repeats what was last told: a source closed since then is taken back first.
        if (shown && (shown !== copy || this.isBehind)) this.live.text(shown);
        this.live.done(LIVE_STATUS[outcome]);
      });
    });
  }

  /** The transcript goes on changing the parts it gave. */
  private copy(): LiveAnswerSnapshot | undefined {
    let copy: LiveAnswerSnapshot | undefined;
    this.pass(() => {
      const now = this.content.getLiveAnswer();
      copy = this.checked.isWaiting ? structuredClone(now) : now;
    });
    return copy;
  }

  /** Telling other readers never fails or holds up the turn. */
  private pass(tell: () => void): void {
    try {
      tell();
    } catch (error: unknown) {
      logger.warn('Failed to pass on the answer as it is written', {
        conversationId: this.conversationId,
        error: messageOf(error),
      });
    }
  }
}

/**
 * `gate`, telling `copies` how the run ended just before the lease goes. For a turn not relayed by
 * `TurnStreamPump` (a regeneration): every way it ends settles its gate, and only the first settle acts.
 */
export function gateTellingLive(gate: TurnGate, copies: LiveCopies): TurnGate {
  return {
    get lease() {
      return gate.lease;
    },
    settle: (outcome) => {
      copies.end(outcome);
      return gate.settle(outcome);
    },
  };
}

/**
 * Relays one AI-backend stream to the browser and finishes the turn: forwards frames, persists
 * `ask_user_question` cards as they appear, saves the answer or the failure, and settles the lease.
 * Every way the turn can end (stream end, stream error, client close, lost lease, a time limit,
 * a shutdown) goes through `claim()`, so exactly one of them writes the terminal state and settles.
 */
export class TurnStreamPump {
  private completeData: IAIResponse | null = null;
  private buffer = '';
  private upstreamErrorForwarded = false;
  private finished = false;
  private readonly content = new StreamedTranscript();
  private writes: Promise<void> = Promise.resolve();
  private disconnectSave: Promise<void> = Promise.resolve();
  private untrack?: () => void;
  private watchdog?: RunWatchdog;
  /** Cards this turn stored, for a turn-only final frame. */
  private readonly cards: TurnRow[] = [];
  /** The question card the turn asked last, stamped on its answer as well as saved as its own row. */
  private turnCard: unknown;
  /** Set once the answer's write committed: from then on the turn is never marked failed. */
  private saved?: { answer: Frame; citations: CitationDto[] };
  private copies?: LiveCopies;
  /** Decides what of each AI-backend frame the browser gets. */
  private readonly relay = new StreamRelay(extensionRelays);
  private readonly checked: CheckedRelay;
  /** The frames being read changed the answer `copies` last told. */
  private liveChanged = false;

  constructor(private readonly o: TurnStreamOptions) {
    this.checked = new CheckedRelay(
      (text) => {
        o.res.write(text);
        flushResponse(o.res);
      },
      o.liveSources,
      () => {
        if (!this.finished) this.copies?.tell();
      },
    );
    const live = o.extension?.liveAnswer?.(o.run, o.conversation);
    if (live === undefined) return;
    this.content.followNumberedCopies();
    this.copies = new LiveCopies(
      live,
      this.content,
      this.checked,
      o.conversation._id,
    );
  }

  attach(stream: Readable): void {
    this.checked.given(this.o.run.sourcesGiven);
    this.untrack = trackRun(
      (reason) =>
        reason === 'stop'
          ? this.endAsStopped()
          : this.endByServer(SHUTDOWN_FRAME),
      this.o.run.lease?.runId,
    );
    const limits =
      this.o.extension?.runLimits(this.o.run, this.o.conversation) ??
      DEFAULT_RUN_LIMITS;
    this.watchdog = hasLimit(limits)
      ? new RunWatchdog(limits, (limit) => {
          logger.warn('Run reached its time limit; stopping it', {
            requestId: this.o.requestId,
            conversationId: this.o.conversation._id,
            limit,
          });
          void this.endByServer(TIMEOUT_FRAME, true);
        })
      : undefined;
    stream.on('data', (chunk: Buffer) => {
      this.o.streamRun?.observe(chunk);
      this.watchdog?.onChunk(chunk);
      this.onData(chunk);
    });
    stream.on('end', () => void this.onEnd());
    stream.on('error', (error: Error) => void this.onError(error));
  }

  /**
   * The browser went away and the run outlived the detached-run cap (see `attachUpstreamAbort`).
   * Resolves once its terminal write is done.
   */
  onDisconnect(): Promise<void> {
    // The answer (or its error) already arrived: finish the turn as the end of the stream would.
    if (this.completeData || this.upstreamErrorForwarded) return this.onEnd();
    if (!this.claim()) return this.disconnectSave;
    this.disconnectSave = this.stopAfterDisconnect();
    return this.disconnectSave;
  }

  /** The turn failed after the stream opened: record it, release the lease, and end the stream with an error frame. */
  async fail(error: unknown): Promise<void> {
    if (!this.claim()) return;
    this.o.streamRun?.end({ kind: 'failed', error });
    const message = userFacingChatError(error);
    // A refusal the AI service named keeps its code, so the client can say what to do.
    const code =
      error instanceof AIRequestRefusedError ? error.code : 'internal_error';
    let outcome: TurnOutcome = 'failed';
    let frame = runErrorFrame(message, code);
    try {
      if (error instanceof LeaseLostError) {
        outcome = 'stopped';
        frame = STOPPED_FRAME;
      } else {
        await this.writes;
        await this.markFailed(message, code, stackOf(error));
      }
    } catch (dbError: unknown) {
      if (dbError instanceof LeaseLostError) {
        outcome = 'stopped';
        frame = STOPPED_FRAME;
      } else {
        logger.error('Failed to mark conversation as failed in catch block', {
          requestId: this.o.requestId,
          conversationId: this.o.conversation._id,
          error: messageOf(dbError),
        });
      }
    }
    await this.settle(outcome);
    this.end(frame);
  }

  /** The lease was lost: stop the upstream, drop the answer, and end the stream as stopped. */
  onLost(): Promise<void> {
    if (!this.claim()) return Promise.resolve();
    return this.endStopped();
  }

  /**
   * The server ends the run (a time limit ran out, or this process is stopping): the upstream is
   * cancelled and what streamed is saved as a stopped answer, or as an error row when a run that
   * timed out has no text.
   */
  private async endByServer(frame: string, timedOut = false): Promise<void> {
    this.o.upstreamAbort.abort();
    // The answer (or its error) already arrived: finish the turn as the end of the stream would.
    if (this.completeData || this.upstreamErrorForwarded) return this.onEnd();
    if (!this.claim()) return;
    // A run that went quiet past its limit ended upstream; a shutdown stops it as a Stop would.
    const ending: StreamEnd = timedOut
      ? {
          kind: 'failed',
          error: new GatewayTimeoutError('The run reached its time limit'),
          fromStream: true,
        }
      : this.stoppedEnding();
    await (timedOut && !this.content.hasContent()
      ? this.failTimedOut(ending)
      : this.stopAfterDisconnect(ending));
    this.end(frame);
  }

  /** The end line of a run stopped before its answer: what streamed is its stopped answer. */
  private stoppedEnding(): StreamEnd {
    this.o.streamRun?.sawResult(stoppedAnswer(this.content));
    return { kind: 'answered' };
  }

  /** Someone stopped the run: it ends as the AI backend's own stop does, with what streamed saved as a stopped answer. */
  private endAsStopped(): Promise<void> {
    this.o.upstreamAbort.abort();
    if (!this.finished && !this.upstreamErrorForwarded) {
      this.completeData ??= stoppedAnswer(this.content);
      this.o.streamRun?.sawResult(this.completeData);
    }
    return this.onEnd();
  }

  private async failTimedOut(ending: StreamEnd): Promise<void> {
    try {
      await this.writes;
      await this.markFailed(CHAT_ERROR_MESSAGES.timedOut, 'timeout');
      this.o.streamRun?.end(ending);
    } catch (error: unknown) {
      this.o.streamRun?.end({ kind: 'failed', error });
    }
    await this.settle('failed');
  }

  /** The run is over: a shutdown no longer waits for it, and its limits stop counting. */
  private stopWatching(): void {
    this.untrack?.();
    this.watchdog?.stop();
    this.checked.close();
  }

  /** The turn's single exit: whoever watched the answer is told how it ended, then the lease goes. */
  private settle(outcome: TurnOutcome): Promise<void> {
    this.copies?.end(outcome);
    return this.o.gate.settle(outcome);
  }

  /**
   * The turn's model was given what earlier turns' tools returned (`givesEarlierResults`): every row the pump writes
   * from now on says so. Called once its history is built, before the stream it pumps is attached.
   */
  markEarlierResults(): void {
    this.o.run = { ...this.o.run, earlierResults: true };
  }

  /** What the earlier answers the turn's model was given used: the answer the pump writes keeps it. Called with the above. */
  markSourcesGiven(sourcesGiven: SourcesGiven): void {
    this.o.run = { ...this.o.run, sourcesGiven };
  }

  private claim(): boolean {
    if (this.finished) return false;
    this.finished = true;
    return true;
  }

  private markFailed(
    message: string,
    errorType?: string,
    stack?: string,
    provenance?: unknown,
  ): Promise<void> {
    const mark = this.o.agent
      ? markAgentConversationFailed
      : markConversationFailed;
    return mark(
      this.o.conversation,
      message,
      null,
      errorType,
      stack,
      undefined,
      undefined,
      undefined,
      this.o.run,
      provenance,
    );
  }

  /** Writes made while frames are still arriving run in order, and the terminal write waits for them. */
  private enqueue(label: string, task: () => Promise<void>): void {
    this.writes = this.writes.then(task).catch((error: unknown) => {
      if (error instanceof LeaseLostError) {
        void this.onLost();
        return;
      }
      logger.error(label, {
        requestId: this.o.requestId,
        conversationId: this.o.conversation._id,
        error,
      });
    });
  }

  private onData(chunk: Buffer): void {
    if (this.finished) return;
    this.buffer += chunk.toString();
    const events = this.buffer.split('\n\n');
    this.buffer = events.pop() ?? '';

    let forward = '';
    for (const event of events) {
      if (event.trim() !== '') forward += this.handleEvent(event);
    }
    this.checked.send(forward, this.relay);
    if (!this.liveChanged) return;
    this.liveChanged = false;
    this.copies?.tell();
  }

  /** What of the frame goes on to the browser: only events, names and fields the relay knows; '' for nothing. */
  private handleEvent(event: string): string {
    const lines = event.split('\n');
    const eventType = lines
      .find((line) => line.startsWith('event:'))
      ?.replace('event:', '')
      .trim();
    const data = lines
      .filter((line) => line.startsWith('data:'))
      .map((line) => line.replace(/^data: ?/, ''))
      .join('\n');
    // Only the root run's RUN_FINISHED and RUN_ERROR end or fail the user's run (`readRunFrame`). One Node
    // cannot read, an empty one included, is logged and not passed on: the run ends on Node's no-answer path.
    const runFrame =
      eventType === AGUIEventType.RUN_FINISHED ||
      eventType === AGUIEventType.RUN_ERROR
        ? readRunFrame(eventType, data)
        : undefined;
    if (runFrame?.kind === 'bad') {
      logBadFrame(eventType as 'RUN_FINISHED' | 'RUN_ERROR', data);
      return '';
    }
    if (data === '') return '';
    const forward = (): string => this.relay.relay(eventType, data);

    if (eventType === AGUIEventType.RUN_FINISHED) {
      // The root RUN_FINISHED's `result` IS `completion_data`; Node re-emits its own enriched
      // frame after saving. A sub-agent's frame, or a root one without a `result`, passes through.
      if (runFrame?.kind !== 'answer') return forward();
      this.completeData = runFrame.result;
      this.o.streamRun?.sawResult(this.completeData);
      return '';
    }
    // Feeds what a stopped run saves, and what the chat's other readers see of the run as it goes.
    this.content.feed(eventType, data);
    if (
      this.copies &&
      eventType !== undefined &&
      TRANSCRIPT_FRAMES.has(eventType)
    ) {
      this.liveChanged = true;
    }
    if (eventType === AGUIEventType.RUN_ERROR) {
      // A sub-agent's error is handed back to its parent as a tool result: passed on, and it fails nothing.
      if (runFrame?.kind !== 'error') return forward();
      const parsed = runFrame.data as Frame;
      this.o.streamRun?.sawRunError(parsed.code);
      this.upstreamErrorForwarded = true;
      const message =
        typeof parsed.message === 'string' && parsed.message !== ''
          ? parsed.message
          : CHAT_ERROR_MESSAGES.failed;
      this.enqueue(
        this.o.agent
          ? 'Failed to mark agent conversation from AI RUN_ERROR SSE'
          : 'Failed to mark conversation from AI RUN_ERROR SSE',
        () =>
          this.markFailed(
            message,
            aguiErrorCodeFromPayload(parsed),
            typeof parsed.stack === 'string' ? parsed.stack : undefined,
            parsed.provenance,
          ),
      );
      return forward();
    }
    if (eventType === AGUIEventType.CUSTOM) {
      const parsed = this.parse(data, 'CUSTOM', false);
      const value = parsed?.value as { toolData?: unknown } | undefined;
      if (typeof parsed?.name === 'string') {
        this.o.extension?.answer?.observe(parsed.name, parsed.value);
      }
      if (parsed?.name === 'ask_user_question' && value) {
        // Stored with no text taken from a record (`storedCardForm`).
        this.turnCard = storedCardForm(value.toolData ?? value);
        this.persistToolCard('ask_user_question', this.turnCard);
      } else if (typeof parsed?.name === 'string' && value) {
        const toolName = conversationExtensions().turns.toolCardFor(
          parsed.name,
        );
        if (toolName) this.persistToolCard(toolName, value);
      }
    }
    return forward();
  }

  private parse(
    data: string,
    label: 'RUN_FINISHED' | 'RUN_ERROR' | 'CUSTOM',
    logFailure = true,
  ): Frame | undefined {
    try {
      return JSON.parse(data) as Frame;
    } catch {
      // The frame's size only: its text can quote what the run read.
      if (logFailure) logBadFrame(label, data);
      return undefined;
    }
  }

  private persistToolCard(toolName: string, toolResult: unknown): void {
    const { conversation, run } = this.o;
    const card = stampTurnRow(
      {
        messageType: 'tool_call',
        content: '',
        tools: [{ toolName, toolResult }],
        createdAt: new Date(),
        updatedAt: new Date(),
      },
      run,
    );
    this.enqueue(
      `Failed to persist ${toolName} tool_call message`,
      async () => {
        const stored = await turnWrite(run, null, (dbSession) =>
          appendMessages(
            conversation._id,
            conversation.orgId,
            [card],
            dbSession,
          ),
        );
        if (this.o.frame === 'turn') this.cards.push(...stored);
      },
    );
  }

  /** What this turn stored before its answer: its question, then its cards. */
  private turnRows(): Frame[] {
    return [this.o.question, ...this.cards].map(
      (row) => row as unknown as Frame,
    );
  }

  private async onEnd(): Promise<void> {
    if (!this.claim()) return;
    const { outcome, frame } = await this.writes
      .then(() => this.finishStream())
      .then(
        (finish) => {
          this.o.streamRun?.end({ kind: 'answered' });
          return finish;
        },
        (error: unknown) => {
          this.o.streamRun?.end({ kind: 'failed', error });
          return this.finishAfterError(error);
        },
      );
    // Release before the last frame: a browser that sends again on seeing it must not meet our lease.
    await this.settle(outcome);
    this.end(frame);
  }

  private async finishStream(): Promise<Finish> {
    const { conversation, run } = this.o;
    if (this.completeData) {
      const saved = (await saveCompletedTurn(
        conversation,
        this.completeData,
        String(this.o.orgId),
        {
          modelInfo: this.o.modelInfo,
          run,
          card: this.turnCard,
          agent: this.o.agent,
          frame: this.o.frame,
          ...(this.o.frame === 'turn' && { turnRows: this.turnRows() }),
          answer: this.o.extension?.answer,
          onSaved: (answer, citations) => {
            this.saved = { answer, citations };
          },
        },
      )) as Frame;
      const guest = await this.guestAgentView();
      if (guest && Array.isArray(saved.messages)) {
        saved.messages = (saved.messages as Frame[]).map((m) =>
          m.messageType === 'bot_response' && m.respondingAgentKey === guest.key
            ? { ...m, respondingAgent: guest }
            : m,
        );
      }
      const shown = this.o.finalView
        ? await this.o.finalView(saved, this.saved?.answer._id)
        : saved;
      return {
        outcome: outcomeForStatus(saved.status as string | undefined),
        frame: this.finishedFrame(shown, guest),
      };
    }
    if (this.upstreamErrorForwarded) {
      // The RUN_ERROR frame already reached the browser and its failure row was queued.
      return { outcome: 'failed', frame: '' };
    }
    await this.markFailed(CHAT_ERROR_MESSAGES.interrupted, 'no_response');
    return {
      outcome: 'failed',
      frame: runErrorFrame(CHAT_ERROR_MESSAGES.interrupted, 'no_response'),
    };
  }

  private async guestAgentView(): Promise<
    (Record<string, unknown> & { key?: unknown }) | undefined
  > {
    if (!this.o.run.respondingAgentKey) return undefined;
    return this.o.extension?.respondingAgentView(this.o.run);
  }

  /** The RUN_FINISHED frame Node sends once the answer is saved. */
  private finishedFrame(conversation: Frame, guest?: Frame): string {
    // Python omits `citations` on some agent answers despite the type.
    const citations = this.completeData?.citations;
    const counted =
      this.o.countRecordsUsed === true
        ? { recordsUsed: Array.isArray(citations) ? citations.length : 0 }
        : {};
    return frameAGUI(AGUIEventType.RUN_FINISHED, {
      result: {
        conversation: Array.isArray(conversation.messages)
          ? {
              ...conversation,
              messages: (conversation.messages as unknown[]).map((m) =>
                withoutSourcesRead(withoutLabelFields(m)),
              ),
            }
          : conversation,
        ...(guest && { respondingAgent: guest }),
        ...(this.completeData &&
          this.o.extension?.finalFrameFields?.(this.completeData)),
        ...counted,
        meta: {
          requestId: this.o.requestId,
          timestamp: new Date().toISOString(),
          duration: Date.now() - this.o.startTime,
          ...counted,
          ...searchDegradedMeta(this.completeData),
        },
      },
    });
  }

  /** The answer is stored but its frame failed: the turn stands, and the browser gets this turn's rows alone. */
  private async finishSaved(
    error: unknown,
    saved: { answer: Frame; citations: CitationDto[] },
  ): Promise<Finish> {
    const { conversation, run, requestId } = this.o;
    logger.error('Failed to send the saved answer; sending this turn alone', {
      requestId,
      conversationId: conversation._id,
      error: messageOf(error),
    });
    let frame = '';
    try {
      frame = this.finishedFrame(
        (await attachPopulatedCitations(
          toPlain(conversation),
          [...this.turnRows(), saved.answer],
          saved.citations,
          null,
          turnViewerId(run, conversation),
          'turn',
        )) as Frame,
      );
    } catch (frameError: unknown) {
      logger.error('Failed to build the frame of a saved answer', {
        requestId,
        conversationId: conversation._id,
        error: messageOf(frameError),
      });
    }
    return {
      outcome: outcomeForStatus(conversation.status as string | undefined),
      frame,
    };
  }

  private async finishAfterError(error: unknown): Promise<Finish> {
    const { conversation, requestId } = this.o;
    if (this.saved) return this.finishSaved(error, this.saved);
    let cause = error;
    try {
      if (error instanceof LeaseLostError) throw error;
      if (this.completeData) {
        await this.markFailed(
          userFacingChatError(error),
          'internal_error',
          stackOf(error),
        );
      }
    } catch (inner: unknown) {
      if (inner instanceof LeaseLostError) {
        logger.warn('Lease lost before the answer was saved', {
          requestId,
          conversationId: conversation._id,
        });
        return { outcome: 'stopped', frame: STOPPED_FRAME };
      }
      cause = inner;
    }
    // The end line already reported the failure; a second failure, marking it, is said here, at its class's level: a
    // chat deleted while the answer streamed refuses this write too, and that is not our fault.
    if (cause !== error) {
      logger[levelFor(classifyError(cause))](
        'Failed to mark the unsaved answer as failed',
        {
          conversationId: conversation._id,
          error: cause,
        },
      );
    }
    return {
      outcome: 'failed',
      frame: runErrorFrame(CHAT_ERROR_MESSAGES.saveFailed, 'save_error'),
    };
  }

  private async onError(error: Error): Promise<void> {
    const { upstreamAbort, requestId, conversation } = this.o;
    if (upstreamAbort.isAborted()) {
      logger.debug('Stream abandoned after the detached-run cap', {
        requestId,
      });
      return;
    }
    if (!this.claim()) return;
    this.o.streamRun?.end({ kind: 'failed', error, fromStream: true });
    let outcome: TurnOutcome = 'failed';
    let frame = runErrorFrame(userFacingChatError(error), 'stream_error');
    try {
      await this.writes;
      // The agent route never recorded a type or stack for a broken stream; keep its stored errors as they were.
      await (this.o.agent
        ? this.markFailed(userFacingChatError(error))
        : this.markFailed(
            userFacingChatError(error),
            'stream_error',
            error.stack,
          ));
    } catch (dbError: unknown) {
      if (dbError instanceof LeaseLostError) {
        outcome = 'stopped';
        frame = STOPPED_FRAME;
      } else {
        logger.error('Failed to mark conversation as failed', {
          requestId,
          conversationId: conversation._id,
          error: messageOf(dbError),
        });
      }
    }
    await this.settle(outcome);
    this.end(frame);
  }

  private async stopAfterDisconnect(
    ending: StreamEnd = { kind: 'abandoned' },
  ): Promise<void> {
    const { conversation, run } = this.o;
    try {
      await this.writes;
      const streamed = {
        text: this.content.getText(),
        parts: this.content.getParts(),
      };
      const { text, parts } =
        this.o.extension?.answer?.redactStopped?.(
          streamed.text,
          streamed.parts,
        ) ?? streamed;
      await savePartialConversation(conversation, text, null, {
        run,
        parts,
        sourcesRead: this.content.getSourcesRead(),
      });
      this.o.streamRun?.end(ending);
    } catch (error: unknown) {
      this.o.streamRun?.end({ kind: 'failed', error });
    }
    await this.settle('stopped');
    this.stopWatching();
  }

  private async endStopped(): Promise<void> {
    logger.warn('Run lost its lease; stopping the stream', {
      requestId: this.o.requestId,
      conversationId: this.o.conversation._id,
    });
    this.o.upstreamAbort.abort();
    this.o.streamRun?.end(this.stoppedEnding());
    await this.settle('stopped');
    this.end(STOPPED_FRAME);
  }

  private end(frame: string): void {
    this.stopWatching();
    this.checked.after(() => {
      if (frame !== '') this.o.res.write(frame);
      this.o.res.end();
    });
  }
}
