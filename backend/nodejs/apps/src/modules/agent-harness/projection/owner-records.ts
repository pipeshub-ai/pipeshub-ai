/**
 * What a run's owner reads of the records its tools read, once the run has ended (C-6 applied to the owner): a
 * conversation read hides an answer whose record its reader can no longer read, so a replay of the run's stream, and an
 * opened step, must not hand back that record's text either. A citation of such a record keeps its place and nothing
 * else, and a tool call that read one shows no result. A check that cannot be made hides them too. The owner's own live
 * items stay theirs, as on a conversation read.
 *
 * What each call read is what it added to the run's citation state (`x.pipeshub.citations.recorded`, by `callId`). The
 * journal records a record once: another call that reads it too adds nothing (its state is unchanged), and calls run
 * side by side record in the order they finish. So a record the owner cannot read counts from when the call that
 * recorded it was presented (its pre-run steps' from when they recorded it): every call whose result came after that
 * is withheld too, whatever it added. A call whose result came before it is judged by what it added alone.
 */
import {
  CitationAccess,
  placeholder,
  withheldCitation,
} from './citation-access';
import {
  CheckedSource,
  citationDataOf,
  citationSource,
  isChecked,
  LIVE_RECORD_ID_PREFIX,
} from './citation-source';
import { AGUI, AguiFrame } from './frames';

const CITATIONS_EVENT = 'x.pipeshub.citations.recorded';
const RESULT_FIELDS = ['resultPreview', 'resultSummary', 'resultView'];
// What a step keeps of a withheld call: what it did and how many, never the page, file or record it names.
const STEP_FIELDS = ['action', 'count'];
const ID_KEYS = ['recordId', 'record_id', 'id', '_key'];

type Json = Record<string, unknown>;
type RunEvent = { type: string; runId?: string; seq?: number; data?: unknown };

const RESULT_EVENT = 'x.pipeshub.tool.result_presented';
const PRESENTED_EVENT = 'x.pipeshub.tool.call_presented';

const isObject = (value: unknown): value is Json =>
  value !== null && typeof value === 'object' && !Array.isArray(value);

/** One item of the citation state as a citation, its record id where `sourcesRead` finds it (`sources-read.ts`). */
function asCitation(value: unknown): Json | null {
  // A record the search could not fetch is held as null: nothing of it reached the model.
  if (value === null || value === undefined) return null;
  if (!isObject(value)) return { metadata: {} };
  const meta = isObject(value['metadata']) ? value['metadata'] : value;
  const id = ID_KEYS.map((key) => meta[key]).find(
    (v): v is string => typeof v === 'string' && v !== '',
  );
  return { metadata: id === undefined ? meta : { ...meta, recordId: id } };
}

/** What one `x.pipeshub.citations.recorded` added, as citations. */
function itemsOf(data: Json): Json[] {
  const items: unknown[] = isObject(data['records'])
    ? Object.values(data['records'])
    : [];
  for (const field of ['toolRecords', 'finalResults']) {
    const list = data[field];
    if (Array.isArray(list)) items.push(...(list as unknown[]));
  }
  const known = data['knownRecordIds'];
  if (Array.isArray(known))
    items.push(...(known as unknown[]).map((recordId) => ({ recordId })));
  return items.flatMap((item): Json[] => {
    const citation = asCitation(item);
    return citation === null ? [] : [citation];
  });
}

const isLive = (citation: unknown): boolean => {
  const source = citationSource(citation);
  if (source.kind === 'live') return true;
  const meta = isObject(citation) ? citation['metadata'] : undefined;
  const id = isObject(meta) ? meta['recordId'] : undefined;
  return typeof id === 'string' && id.startsWith(LIVE_RECORD_ID_PREFIX);
};

/** The checked sources among `citations`, the owner's own live items left out. */
export function ownerSources(citations: readonly unknown[]): CheckedSource[] {
  return citations.flatMap((citation) => {
    if (isLive(citation)) return [];
    const source = citationSource(citation);
    return isChecked(source) ? [source] : [];
  });
}

/** Why a citation is hidden from the owner, or undefined when it is shown. */
export type SourceAccess = Pick<CitationAccess, 'reason'>;

/** What a run's calls read and when their results came, from its journal, added to as it is read. */
export class RunReads {
  private readonly byCall = new Map<string, unknown[]>();
  /** Every item the run recorded, a call's or its pre-run steps', from when its reader may have read it. */
  private readonly recorded: Array<{ item: unknown; since: number }> = [];
  private readonly resultAt = new Map<string, number>();
  private readonly presentedAt = new Map<string, number>();

  /** Adds what `events` of `runId` show; the citations they added. */
  add(events: readonly RunEvent[], runId: string): unknown[] {
    const added: unknown[] = [];
    for (const event of events) {
      if (event.runId !== runId || !isObject(event.data)) continue;
      const callId = event.data['callId'];
      const seq = typeof event.seq === 'number' ? event.seq : 0;
      if (event.type === RESULT_EVENT && typeof callId === 'string') {
        this.resultAt.set(callId, seq);
        continue;
      }
      if (event.type === PRESENTED_EVENT && typeof callId === 'string') {
        if (!this.presentedAt.has(callId)) this.presentedAt.set(callId, seq);
        continue;
      }
      if (event.type !== CITATIONS_EVENT) continue;
      const items = itemsOf(event.data);
      const since =
        typeof callId === 'string'
          ? Math.min(seq, this.presentedAt.get(callId) ?? seq)
          : seq;
      if (typeof callId === 'string')
        this.byCall.set(callId, [...(this.byCall.get(callId) ?? []), ...items]);
      for (const item of items) this.recorded.push({ item, since });
      added.push(...items);
    }
    return added;
  }

  of(callId: string): readonly unknown[] | undefined {
    return this.byCall.get(callId);
  }

  /** The seq of the call's result; undefined when it has none. */
  result(callId: string): number | undefined {
    return this.resultAt.get(callId);
  }

  /** From when the first item `hidden` holds may have been read; Infinity when none. */
  firstHidden(hidden: (item: unknown) => boolean): number {
    let first = Number.POSITIVE_INFINITY;
    for (const { item, since } of this.recorded)
      if (since < first && hidden(item)) first = since;
    return first;
  }
}

/** `value` with its `step` reduced to what it did and how many. */
function withBareStep<T extends Json>(value: T): T {
  const step = value['step'];
  if (!isObject(step)) return value;
  return {
    ...value,
    step: Object.fromEntries(
      Object.entries(step).filter(([key]) => STEP_FIELDS.includes(key)),
    ),
  };
}

export class OwnerRecords {
  constructor(
    private readonly access: SourceAccess,
    /** What the run's calls read: read live, so calls added after the check are judged too. */
    private readonly reads: RunReads,
    /** What of the calls' reads is hidden, where that is not the citations' own rule (`LiveSources.hides`). */
    private readonly readHidden?: (item: unknown) => boolean,
  ) {}

  private hidden(citation: unknown): boolean {
    return !isLive(citation) && this.access.reason(citation) !== undefined;
  }

  private hiddenRead(item: unknown): boolean {
    return this.readHidden?.(item) ?? this.hidden(item);
  }

  /**
   * Whether the call read a record the owner may not read now (or nothing could confirm they may): one it added, or,
   * for a call whose result came after such a record entered the run, one it may have read again unrecorded.
   */
  withheld(callId: unknown): boolean {
    if (typeof callId !== 'string') return false;
    if (this.reads.of(callId)?.some((item) => this.hiddenRead(item)) === true)
      return true;
    const at = this.reads.result(callId);
    return (
      at !== undefined &&
      this.reads.firstHidden((item) => this.hiddenRead(item)) < at
    );
  }

  /** Finalizer-shaped citations, each hidden one reduced to its place. */
  citations(citations: unknown): unknown {
    if (!Array.isArray(citations)) return citations;
    return (citations as unknown[]).map((citation) =>
      this.hidden(citation) ? placeholder(citation) : citation,
    );
  }

  /** The parts without the results of withheld calls or hidden citations, sub-agents' included. */
  parts(parts: unknown): unknown {
    if (!Array.isArray(parts)) return parts;
    return (parts as unknown[]).map((part) => {
      if (!isObject(part)) return part;
      const kept: Json = this.withheld(part['toolCallId'])
        ? Object.fromEntries(
            Object.entries(part).filter(
              ([key]) => !RESULT_FIELDS.includes(key),
            ),
          )
        : { ...part };
      if ('citations' in part)
        kept['citations'] = this.citations(part['citations']);
      if ('parts' in part) kept['parts'] = this.parts(part['parts']);
      return kept;
    });
  }

  /** Conversation rows: each hidden citation reduced to its place (`withheldCitation`), withheld calls' results gone. */
  messages(messages: unknown): unknown {
    if (!Array.isArray(messages)) return messages;
    return (messages as unknown[]).map((message) => {
      if (!isObject(message)) return message;
      const data = citationDataOf(message);
      return {
        ...message,
        ...(Array.isArray(message['citations'])
          ? {
              citations: (message['citations'] as unknown[]).map(
                (entry, index) =>
                  this.hidden(data[index])
                    ? withheldCitation(index, data[index])
                    : entry,
              ),
            }
          : {}),
        ...('parts' in message ? { parts: this.parts(message['parts']) } : {}),
      };
    });
  }

  /** The owner's frame with what they can no longer read left out. */
  frame(frame: AguiFrame): AguiFrame {
    switch (frame.type) {
      case AGUI.TOOL_CALL_ARGS:
        return this.withheld(frame['toolCallId']) ? withBareStep(frame) : frame;
      case AGUI.TOOL_CALL_RESULT: {
        if (!this.withheld(frame['toolCallId'])) return frame;
        const { resultView: _view, ...kept } = withBareStep(frame);
        return { ...kept, content: '', resultSummary: null };
      }
      case AGUI.STATE_DELTA: {
        if (!Array.isArray(frame['delta'])) return frame;
        return {
          ...frame,
          delta: (frame['delta'] as Json[]).map((op) =>
            op['path'] === '/citations'
              ? { ...op, value: this.citations(op['value']) }
              : op,
          ),
        };
      }
      case AGUI.STATE_SNAPSHOT: {
        const snapshot = frame['snapshot'];
        if (!isObject(snapshot) || snapshot['final'] !== true) return frame;
        return {
          ...frame,
          snapshot: {
            ...snapshot,
            ...('citations' in snapshot
              ? { citations: this.citations(snapshot['citations']) }
              : {}),
            ...('parts' in snapshot
              ? { parts: this.parts(snapshot['parts']) }
              : {}),
          },
        };
      }
      default:
        return frame;
    }
  }

  /**
   * A tool's line in the activity panel: a withheld call keeps its name and status, and loses its outcome line,
   * its failure's detail and what its step names.
   */
  tool<T extends { toolCallId: string }>(tool: T): T {
    if (!this.withheld(tool.toolCallId)) return tool;
    const { outcome: _outcome, ...kept }: Json = withBareStep(
      tool as unknown as Json,
    );
    const failure = kept['failure'];
    if (isObject(failure)) kept['failure'] = { code: failure['code'] };
    return kept as unknown as T;
  }

  /** A step's detail without its result when its call read what the owner may no longer read. */
  step<T extends object>(callId: string, detail: T): T {
    if (!this.withheld(callId)) return detail;
    return Object.fromEntries(
      Object.entries(detail).filter(([key]) => !RESULT_FIELDS.includes(key)),
    ) as T;
  }
}
