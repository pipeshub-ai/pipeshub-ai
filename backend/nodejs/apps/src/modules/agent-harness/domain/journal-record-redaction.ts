/**
 * What a deleted record leaves in the journal, pure. An event's data is sealed, so the records whose text an event
 * carries are kept beside it at append (`journalRecordIds`, the record index); once one is deleted, the events that
 * name it and the tool results of their runs are rewritten (`redactEventData`).
 *
 * - `x.pipeshub.citations.recorded`: an entry of a deleted record (a record, a block, a tool record) becomes the stub
 *   the worker's own size bound writes (`trimmed`, ids and labels only, `app/harness/citations.py`), which a restore
 *   reads as a record the run knows and cannot cite; its name in `knownRecordNames` is emptied.
 * - `x.pipeshub.answer.finalized`: a citation of a deleted record keeps its place and ids, as a stored citation does
 *   (`redactedCitationMetadata`); the answer, its parts and its reasoning are left as they are.
 * - The tool results of a run that names a deleted record, all of them: a result cannot be split by record. A result
 *   ref becomes an inline placeholder that still decodes as a result, so a fold, a replay or a later turn reads
 *   "unavailable" instead of failing; previews, views, an engine transcript and the retrieval measurement go.
 */
import { isChatCitation } from '../../../libs/repositories/conversation/citation-fields';
import {
  namesGraphRecord,
  redactedCitationMetadata,
} from '../../../libs/repositories/conversation/record-redaction';
import { canonicalJsonBytes } from '../contracts/canonical-json';
import { inlineContentRef, parseContentRef } from './run-content';

type Json = Record<string, unknown>;

const isObject = (value: unknown): value is Json =>
  value !== null && typeof value === 'object' && !Array.isArray(value);

export const CITATIONS_RECORDED = 'x.pipeshub.citations.recorded';
export const ANSWER_FINALIZED = 'x.pipeshub.answer.finalized';
const TOOL_OUTCOME = 'tool.outcome';
const CHILD_COMPLETED = 'child.completed';
const RESULT_PRESENTED = 'x.pipeshub.tool.result_presented';
const NATIVE_TRANSCRIPT = 'x.pipeshub.native.transcript';
const TELEMETRY_RECORDED = 'x.pipeshub.telemetry.recorded';

/** The events whose data names records by the text it holds of them. */
export const RECORD_NAMING_EVENTS: ReadonlySet<string> = new Set([
  CITATIONS_RECORDED,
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

function redactAnswerCitations(
  data: Json,
  deleted: ReadonlySet<string>,
): Json | null {
  if (!Array.isArray(data.citations)) return null;
  const before = data.citations as unknown[];
  const citations = before.map((citation: unknown) => {
    const id = citationRecordId(citation);
    if (id === undefined || !deleted.has(id) || !isObject(citation))
      return citation;
    const metadata = citation.metadata as Json;
    if (metadata.recordDeleted === true && citation.content === '')
      return citation;
    return {
      ...citation,
      content: '',
      metadata: redactedCitationMetadata(metadata),
    };
  });
  return citations.some((c, i) => c !== before[i])
    ? { ...data, citations }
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
}

/**
 * `data` without the deleted records' text; null when nothing changes (a second call, or nothing of them here).
 * `inScope`: the event's run names a deleted record, so its tool results go too.
 */
export function redactEventData(
  type: string,
  data: Record<string, unknown>,
  deleted: ReadonlySet<string>,
  inScope: boolean,
): RedactedEventData | null {
  const droppedRefs: string[] = [];
  let next: Json | null = null;
  if (type === CITATIONS_RECORDED) next = redactCitationState(data, deleted);
  else if (type === ANSWER_FINALIZED)
    next = redactAnswerCitations(data, deleted);
  else if (inScope && TOOL_RESULT_EVENTS.has(type))
    next = redactToolResult(type, data, droppedRefs);
  return next === null ? null : { data: next, droppedRefs };
}
