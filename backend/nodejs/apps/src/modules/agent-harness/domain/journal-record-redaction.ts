/**
 * What a deleted record leaves in the journal, pure. An event's data is sealed, so the records whose text an event
 * carries are kept beside it at append (`journalRecordIds`, the record index); once one is deleted, the events that
 * name it and the tool results of their runs are rewritten (`redactEventData`).
 *
 * - `x.pipeshub.citations.recorded`: an entry of a deleted record (a record, a block, a tool record) becomes the stub
 *   the worker's own size bound writes (`trimmed`, ids and labels only, `app/harness/citations.py`), which a restore
 *   reads as a record the run knows and cannot cite; its name in `knownRecordNames` is emptied.
 * - `x.pipeshub.citation.recorded`: a citation of a deleted record keeps its ids and position; its quote, hashes and
 *   the other verification fields go, as a stored citation's do.
 * - `x.pipeshub.answer.finalized`: the answer of a run that used a deleted record (names or cites it) is removed whole,
 *   as a stored answer is (`rowWithoutRecords`): its answer, part texts, reasoning and citations go, and
 *   `sourceRemoved: true` marks it.
 * - The tool results of a run that names a deleted record, all of them: a result cannot be split by record. A result
 *   ref becomes an inline placeholder that still decodes as a result, so a fold, a replay or a later turn reads
 *   "unavailable" instead of failing; previews, views, an engine transcript and the retrieval measurement go.
 * - The rest of such a run's model-made text, which no citation structures (`RUN_TEXT_EVENTS`): an assistant
 *   message, a reasoning block, a model response's text and its calls' arguments (raw provider state included) and a
 *   compaction summary become empty inline content that still decodes; an engine checkpoint and a sandbox snapshot
 *   name an object that is not there, which a restore reads as state gone and a carry skips, and the object they
 *   named is deleted (`droppedObjects`). What the run presented
 *   goes too: its streamed text and reasoning, its calls' arguments (what an approval card shows), an engine's
 *   progress lines and unknown native messages, its plan's step titles, the words of a dashboard it suggested, and the
 *   output file it published (an artifact intent's workspace object, deleted as an engine's state is).
 *   `model.request` and `tool.intent` hold digests only and `loop.state_saved` ids, so they stay; no writer journals
 *   `session.snapshot`. The person's own words (their messages, inputs and answers) stay.
 */
import { isChatCitation } from '../../../libs/repositories/conversation/citation-fields';
import {
  namesGraphRecord,
  withoutNotes,
} from '../../../libs/repositories/conversation/record-redaction';
import { canonicalJsonBytes } from '../contracts/canonical-json';
import { DASHBOARD_PROPOSED } from './dashboard-proposals';
import { inlineContentRef, parseContentRef } from './run-content';

type Json = Record<string, unknown>;

const isObject = (value: unknown): value is Json =>
  value !== null && typeof value === 'object' && !Array.isArray(value);

export const CITATIONS_RECORDED = 'x.pipeshub.citations.recorded';
export const CITATION_RECORDED = 'x.pipeshub.citation.recorded';
export const ANSWER_FINALIZED = 'x.pipeshub.answer.finalized';
const TOOL_OUTCOME = 'tool.outcome';
const CHILD_COMPLETED = 'child.completed';
const RESULT_PRESENTED = 'x.pipeshub.tool.result_presented';
const NATIVE_TRANSCRIPT = 'x.pipeshub.native.transcript';
const TELEMETRY_RECORDED = 'x.pipeshub.telemetry.recorded';
const MESSAGE_COMPLETED = 'message.completed';
const REASONING_COMPLETED = 'reasoning.completed';
const MODEL_RESPONSE = 'model.response';
const CONTEXT_COMPACTED = 'context.compacted';
const ENGINE_CHECKPOINTED = 'engine.checkpointed';
const ENGINE_SNAPSHOTTED = 'engine.snapshotted';
const MESSAGE_PRESENTED = 'x.pipeshub.message.presented';
const CALL_PRESENTED = 'x.pipeshub.tool.call_presented';
const ENGINE_PROGRESS = 'x.pipeshub.engine.progress';
const NATIVE_UNKNOWN = 'x.pipeshub.native.unknown';
const TASK_CREATED = 'task.created';
const TASK_UPDATED = 'task.updated';
const ARTIFACT_PUBLISH_INTENT = 'x.pipeshub.artifact.publish_intent';
/** A step's title once redacted: the contract wants one, and no word of the model's is left. */
const REDACTED_TITLE = '-';

/** The events whose data names records by the text it holds of them. */
export const RECORD_NAMING_EVENTS: ReadonlySet<string> = new Set([
  CITATIONS_RECORDED,
  CITATION_RECORDED,
  ANSWER_FINALIZED,
]);

/** The events that hold a tool's results: rewritten whole in a run that names a deleted record. */
export const TOOL_RESULT_EVENTS: ReadonlySet<string> = new Set([
  TOOL_OUTCOME,
  CHILD_COMPLETED,
  RESULT_PRESENTED,
  NATIVE_TRANSCRIPT,
  TELEMETRY_RECORDED,
]);

/** The events that hold the model's own text or state of a run: rewritten in a run that names a deleted record. */
export const RUN_TEXT_EVENTS: ReadonlySet<string> = new Set([
  MESSAGE_COMPLETED,
  REASONING_COMPLETED,
  MODEL_RESPONSE,
  CONTEXT_COMPACTED,
  ENGINE_CHECKPOINTED,
  ENGINE_SNAPSHOTTED,
  MESSAGE_PRESENTED,
  CALL_PRESENTED,
  ENGINE_PROGRESS,
  NATIVE_UNKNOWN,
  TASK_CREATED,
  TASK_UPDATED,
  ARTIFACT_PUBLISH_INTENT,
  DASHBOARD_PROPOSED,
]);

/** The object an engine checkpoint or a sandbox snapshot names once redacted: none is stored under it. */
export const REDACTED_OBJECT_ID = 'redacted';

/** What a reader of a redacted result sees. */
export const REDACTED_RESULT_TEXT =
  'This result came from a record that was deleted. Its content is no longer available.';

/** The keys a stub keeps: what names the entry and what its label is read from (`_LABEL_KEYS` in citations.py). */
const STUB_KEYS = [
  'recordId',
  'record_id',
  'id',
  '_key',
  'connector',
  'connector_name',
  'connectorName',
  'connectorId',
  'connector_id',
  'sourceKind',
  'origin',
  'externalRecordId',
  'external_record_id',
  'publicationId',
  'publication_id',
  'recordType',
  'record_type',
  'attributes',
] as const;
/** What a `citation.recorded` item keeps once its record is deleted: nothing read from the record. */
const CITATION_ID_KEYS: ReadonlySet<string> = new Set([
  'citationId',
  'recordId',
  'blockIndex',
  'virtualRecordId',
  'sourceKind',
]);
const TRIMMED = 'trimmed';
const ENTRY_LISTS = ['finalResults', 'toolRecords'] as const;

const firstText = (item: Json, keys: readonly string[]): string | undefined => {
  for (const key of keys) {
    const value = item[key];
    if (typeof value === 'string' && value !== '') return value;
  }
  return undefined;
};

/** The graph record a citation-state entry names, as `sourcesReadOfRun` reads it; undefined for web and live items. */
function entryRecordId(entry: unknown): string | undefined {
  if (!isObject(entry)) return undefined;
  const meta = isObject(entry.metadata) ? entry.metadata : entry;
  if (meta.sourceKind === 'web' || meta.sourceKind === 'live') return undefined;
  // A chat message is a conversation's, never a graph record a deletion takes away.
  if (isChatCitation(meta)) return undefined;
  if (meta.origin === 'WEB_SEARCH' || meta.origin === 'REPOSITORY')
    return undefined;
  const id = firstText(meta, ['recordId', 'record_id', 'id', '_key']);
  return id === undefined || id.startsWith('live:') ? undefined : id;
}

const citationRecordId = (citation: unknown): string | undefined => {
  if (!isObject(citation)) return undefined;
  return namesGraphRecord(citation.citationType, citation.metadata)
    ? ((citation.metadata as Json).recordId as string)
    : undefined;
};

/** The graph records whose text an event's data holds; empty for every other event. Sorted, each once. */
export function journalRecordIds(type: string, data: unknown): string[] {
  if (!isObject(data)) return [];
  const ids = new Set<string>();
  const add = (id: string | undefined): void => {
    if (id !== undefined) ids.add(id);
  };
  if (type === CITATIONS_RECORDED) {
    if (isObject(data.records))
      Object.values(data.records).forEach((r) => add(entryRecordId(r)));
    for (const field of ENTRY_LISTS) {
      const list = data[field];
      if (Array.isArray(list)) list.forEach((item) => add(entryRecordId(item)));
    }
    const names = data.knownRecordNames;
    if (Array.isArray(names))
      names.forEach((n) =>
        add(
          isObject(n) &&
            typeof n.id === 'string' &&
            n.id !== '' &&
            !n.id.startsWith('live:')
            ? n.id
            : undefined,
        ),
      );
  } else if (type === CITATION_RECORDED && Array.isArray(data.citations)) {
    data.citations.forEach((c) => add(entryRecordId(c)));
  } else if (type === ANSWER_FINALIZED && Array.isArray(data.citations)) {
    data.citations.forEach((c) => add(citationRecordId(c)));
  }
  return [...ids].sort();
}

const pickKeys = (value: Json): Json => {
  const out: Json = {};
  for (const key of STUB_KEYS)
    if (value[key] !== undefined) out[key] = value[key];
  return out;
};

/** A citation-state entry with nothing read from its record: ids and labels, marked as a trimmed stub. */
function stubOf(entry: Json): Json {
  return {
    ...pickKeys(entry),
    ...(isObject(entry.metadata) ? { metadata: pickKeys(entry.metadata) } : {}),
    [TRIMMED]: true,
  };
}

const isStub = (entry: unknown): boolean => {
  if (!isObject(entry) || entry[TRIMMED] !== true) return false;
  const kept = new Set<string>([...STUB_KEYS, 'metadata', TRIMMED]);
  return (
    Object.keys(entry).every((key) => kept.has(key)) &&
    (!isObject(entry.metadata) ||
      Object.keys(entry.metadata).every((key) => kept.has(key)))
  );
};

const deletedEntry = (
  entry: unknown,
  deleted: ReadonlySet<string>,
): boolean => {
  const id = entryRecordId(entry);
  return id !== undefined && deleted.has(id) && !isStub(entry);
};

function redactCitationState(
  data: Json,
  deleted: ReadonlySet<string>,
): Json | null {
  let changed = false;
  const out: Json = { ...data };
  if (isObject(data.records)) {
    const records: Json = {};
    for (const [key, record] of Object.entries(data.records)) {
      if (deletedEntry(record, deleted) && isObject(record)) {
        records[key] = stubOf(record);
        changed = true;
      } else records[key] = record;
    }
    out.records = records;
  }
  for (const field of ENTRY_LISTS) {
    const list = data[field];
    if (!Array.isArray(list)) continue;
    out[field] = list.map((item: unknown) => {
      if (!deletedEntry(item, deleted) || !isObject(item)) return item;
      changed = true;
      return stubOf(item);
    });
  }
  if (Array.isArray(data.knownRecordNames)) {
    out.knownRecordNames = data.knownRecordNames.map((n: unknown) => {
      if (
        !isObject(n) ||
        typeof n.id !== 'string' ||
        !deleted.has(n.id) ||
        n.name === ''
      )
        return n;
      changed = true;
      return { ...n, name: '' };
    });
  }
  return changed ? out : null;
}

function redactRecordedCitations(
  data: Json,
  deleted: ReadonlySet<string>,
): Json | null {
  if (!Array.isArray(data.citations)) return null;
  const before = data.citations as unknown[];
  const citations = before.map((citation) => {
    const id = entryRecordId(citation);
    if (id === undefined || !deleted.has(id) || !isObject(citation))
      return citation;
    const kept = Object.entries(citation).filter(([key]) =>
      CITATION_ID_KEYS.has(key),
    );
    return kept.length === Object.keys(citation).length
      ? citation
      : Object.fromEntries(kept);
  });
  return citations.some((citation, i) => citation !== before[i])
    ? { ...data, citations }
    : null;
}

/**
 * The answer of a run that used a deleted record (the run names one, `inScope`, or the answer cites one), removed whole
 * as a stored answer is (`rowWithoutRecords`): its text, part texts, reasoning, citations and notes go, and `sourceRemoved`
 * marks it. Null when it did not use one, or is already removed.
 */
function redactAnswer(
  data: Json,
  deleted: ReadonlySet<string>,
  inScope: boolean,
): Json | null {
  const citations = Array.isArray(data.citations)
    ? (data.citations as unknown[])
    : [];
  const cites = citations.some((c) => {
    const id = citationRecordId(c);
    return id !== undefined && deleted.has(id);
  });
  if (!inScope && !cites) return null;
  const out: Json = {};
  if (typeof data.answer === 'string' && data.answer !== '') out.answer = '';
  if (Array.isArray(data.partTexts) && data.partTexts.some((t) => t !== ''))
    out.partTexts = data.partTexts.map(() => '');
  if (Array.isArray(data.reasoning) && data.reasoning.length > 0)
    out.reasoning = [];
  if (citations.length > 0) out.citations = [];
  if (data.sourceRemoved !== true) out.sourceRemoved = true;
  const kept = withoutNotes(data);
  return kept !== data || Object.keys(out).length > 0
    ? { ...kept, ...out }
    : null;
}

type InlineRef = { ref: string; hash: string; size: number };

const inline = (document: Json): InlineRef =>
  inlineContentRef(canonicalJsonBytes(document));

/** The placeholder of a tool result (`encode_result` in harness_core/effects/results.py). */
const toolResult = (isError: boolean): InlineRef =>
  inline({ content: REDACTED_RESULT_TEXT, isError });
/** The placeholder of a child's result document (`spawn_agent.child_result_content`). */
const childResult = (success: boolean): InlineRef =>
  inline({ output: REDACTED_RESULT_TEXT, success });
const EMPTY_TRANSCRIPT = inlineContentRef(Buffer.alloc(0));
/** A message, a reasoning block, a summary or a state with nothing in it. */
const EMPTY_CONTENT = EMPTY_TRANSCRIPT;
/** A content ref that names no stored object: an empty content's hash and size. */
const noContentRef = (ref: string): InlineRef => ({
  ref,
  hash: EMPTY_TRANSCRIPT.hash,
  size: 0,
});
const REDACTED_OBJECT = {
  objectId: REDACTED_OBJECT_ID,
  contentHash: REDACTED_OBJECT_ID,
  sizeBytes: 0,
};

/** A model response's message (`encode_assistant`) without its text and its calls' arguments, the calls kept. */
function emptyResponse(data: Json): InlineRef {
  const calls = Array.isArray(data.toolCalls) ? data.toolCalls : [];
  return inline({
    text: '',
    toolCalls: calls.map((call: unknown) => {
      const c = isObject(call) ? call : {};
      return { id: c.callId ?? '', name: c.modelName ?? '', args: {} };
    }),
  });
}

/** The run's own text or state of an event in `RUN_TEXT_EVENTS` replaced; null when it already is. */
function redactRunText(
  type: string,
  data: Json,
  dropped: string[],
  objects: string[],
): Json | null {
  const drop = (value: unknown): void => {
    const ref = refOf(value);
    const sealed = ref === undefined ? null : parseContentRef(ref);
    if (sealed !== null) dropped.push(sealed.storeRef);
  };
  switch (type) {
    case MESSAGE_COMPLETED:
      // The person's own words stay; what the model wrote goes.
      return data.role === 'assistant'
        ? replaceRef(data, 'textRef', EMPTY_CONTENT, dropped)
        : null;
    case REASONING_COMPLETED: {
      if (data.textRef === undefined && data.redacted === true) return null;
      drop(data.textRef);
      const { textRef: _text, ...kept } = data;
      return { ...kept, redacted: true };
    }
    case MODEL_RESPONSE: {
      const empty = emptyResponse(data);
      if (refOf(data.messageRef) === empty.ref && data.rawRef === undefined)
        return null;
      if (refOf(data.messageRef) !== empty.ref) drop(data.messageRef);
      drop(data.rawRef);
      const { rawRef: _raw, ...kept } = data;
      return { ...kept, messageRef: empty };
    }
    case CONTEXT_COMPACTED:
      return replaceRef(data, 'summaryRef', EMPTY_CONTENT, dropped);
    case ENGINE_CHECKPOINTED:
    case ENGINE_SNAPSHOTTED: {
      const field = type === ENGINE_CHECKPOINTED ? 'blob' : 'snapshot';
      const object = data[field];
      if (isObject(object) && object.objectId === REDACTED_OBJECT_ID)
        return null;
      if (
        isObject(object) &&
        typeof object.objectId === 'string' &&
        object.objectId !== ''
      )
        objects.push(object.objectId);
      return { ...data, [field]: REDACTED_OBJECT };
    }
    case MESSAGE_PRESENTED: {
      if (data.text === '' && data.reasoning === undefined) return null;
      const { reasoning: _reasoning, ...kept } = data;
      return { ...kept, text: '' };
    }
    case CALL_PRESENTED: {
      // A call's arguments, as streamed, saved and summed up: an approval card shows them too.
      const { args, savedArgs, argsSummary, step, ...kept } = data;
      if (
        data.argsJson === '{}' &&
        [args, savedArgs, argsSummary, step].every((v) => v === undefined)
      )
        return null;
      return { ...kept, argsJson: '{}' };
    }
    case ENGINE_PROGRESS:
      if (
        data.text === '' &&
        isObject(data.data) &&
        Object.keys(data.data).length === 0
      )
        return null;
      return { ...data, text: '', data: {} };
    case NATIVE_UNKNOWN: {
      const out = replaceRef(data, 'content', EMPTY_CONTENT, dropped);
      return out === null ? null : { ...out, sizeBytes: 0, truncated: false };
    }
    case ARTIFACT_PUBLISH_INTENT: {
      // The output file the run published, in the session's workspace store: it may hold what the run read.
      const ref = isObject(data.contentRef) ? data.contentRef.ref : undefined;
      if (typeof ref !== 'string' || ref === REDACTED_OBJECT_ID) return null;
      if (ref !== '') objects.push(ref);
      return { ...data, contentRef: noContentRef(REDACTED_OBJECT_ID) };
    }
    case DASHBOARD_PROPOSED:
      return isObject(data.definition) &&
        Object.keys(data.definition).length === 0
        ? null
        : { ...data, definition: {} };
    case TASK_CREATED:
    case TASK_UPDATED:
      return data.title === REDACTED_TITLE
        ? null
        : { ...data, title: REDACTED_TITLE };
    default:
      return null;
  }
}
const PLACEHOLDER_REFS: ReadonlySet<string> = new Set(
  [
    toolResult(false),
    toolResult(true),
    childResult(false),
    childResult(true),
    EMPTY_TRANSCRIPT,
  ].map((r) => r.ref),
);

const refOf = (value: unknown): string | undefined =>
  isObject(value) && typeof value.ref === 'string' ? value.ref : undefined;

/** A result ref replaced by `placeholder`; null when it already is one. The sealed blob it named goes too. */
function replaceRef(
  data: Json,
  field: string,
  placeholder: InlineRef,
  dropped: string[],
): Json | null {
  const ref = refOf(data[field]);
  if (ref === undefined || PLACEHOLDER_REFS.has(ref)) return null;
  const sealed = parseContentRef(ref);
  if (sealed !== null) dropped.push(sealed.storeRef);
  return { ...data, [field]: placeholder };
}

function redactToolResult(
  type: string,
  data: Json,
  dropped: string[],
): Json | null {
  switch (type) {
    case TOOL_OUTCOME:
      return replaceRef(
        data,
        'resultRef',
        toolResult(data.status !== 'ok'),
        dropped,
      );
    case CHILD_COMPLETED:
      return replaceRef(
        data,
        'resultRef',
        childResult(
          data.outcome === 'answered' || data.outcome === 'needs_input',
        ),
        dropped,
      );
    case NATIVE_TRANSCRIPT: {
      const out = replaceRef(data, 'content', EMPTY_TRANSCRIPT, dropped);
      return out === null ? null : { ...out, lines: 0, sizeBytes: 0 };
    }
    case RESULT_PRESENTED: {
      const { savedContent, resultSummary, savedSummary, resultView, ...kept } =
        data;
      if (
        data.content === REDACTED_RESULT_TEXT &&
        [savedContent, resultSummary, savedSummary, resultView].every(
          (v) => v === undefined,
        )
      )
        return null;
      return { ...kept, content: REDACTED_RESULT_TEXT };
    }
    case TELEMETRY_RECORDED:
      if (
        data.name !== 'retrieval_context' ||
        (isObject(data.value) && Object.keys(data.value).length === 0)
      )
        return null;
      return { ...data, value: {} };
    default:
      return null;
  }
}

export interface RedactedEventData {
  data: Record<string, unknown>;
  /** Payload store refs of the sealed results the event no longer names. */
  droppedRefs: string[];
  /** Stored objects (an engine's state, a sandbox snapshot) the event no longer names: deleted before it is rewritten. */
  droppedObjects?: string[];
}

/**
 * `data` without the deleted records' text; null when nothing changes (a second call, or nothing of them here).
 * `inScope`: the event's run names a deleted record, so its tool results, its own text and its answer go too.
 */
export function redactEventData(
  type: string,
  data: Record<string, unknown>,
  deleted: ReadonlySet<string>,
  inScope: boolean,
): RedactedEventData | null {
  const droppedRefs: string[] = [];
  const droppedObjects: string[] = [];
  let next: Json | null = null;
  if (type === CITATIONS_RECORDED) next = redactCitationState(data, deleted);
  else if (type === CITATION_RECORDED)
    next = redactRecordedCitations(data, deleted);
  else if (type === ANSWER_FINALIZED)
    next = redactAnswer(data, deleted, inScope);
  else if (inScope && TOOL_RESULT_EVENTS.has(type))
    next = redactToolResult(type, data, droppedRefs);
  else if (inScope && RUN_TEXT_EVENTS.has(type))
    next = redactRunText(type, data, droppedRefs, droppedObjects);
  if (next === null) return null;
  return droppedObjects.length > 0
    ? { data: next, droppedRefs, droppedObjects }
    : { data: next, droppedRefs };
}
