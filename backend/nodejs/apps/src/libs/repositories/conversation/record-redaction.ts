/**
 * What a deleted record leaves in the conversations of its org (`redactRecordText`), store-neutral.
 *
 * A citation keeps its id, its place (`chunkIndex`, block and page numbers) and its record id, so the answer's `[N]`
 * markers still line up and the reader check still finds the record unreadable; its passage, block text, record name
 * and every other field of its metadata go, and `recordDeleted` marks it. An answer row that cites the record, read it
 * (`sourcesRead`), or has no `sourcesRead` and sits in a conversation where a row cites it, loses the results of its
 * tool calls: a preview cannot be split by record. An answer that cites or read the record is removed whole
 * (`rowWithoutRecords`).
 */
import { labelContentHash } from '../../../modules/enterprise_search/services/conversation/privacy/label';
import {
  DASHBOARD_PROPOSAL_PART,
  DASHBOARD_TOOLS,
} from '../../../modules/agent-harness/domain/dashboard-proposals';
import { citationSourceKind, isChatCitation } from './citation-fields';
import { isObj, type Obj } from './stored-shapes';

/**
 * The redaction a record's request is finished at (`finishRedaction`): what every step of a record delete removes. A
 * record requested and not finished at this version (an older release's redaction, or a run that failed part way) is
 * redacted again by the deleted-record sweep (`listUnfinishedRedactions`). Raise it when a step is added.
 */
export const CURRENT_REDACTION_VERSION = 3;

/** The most record ids one call redacts. */
export const REDACT_RECORDS_MAX = 200;

/** Citations or rows read and written per round. */
export const REDACT_PAGE = 500;

/** The metadata a redacted citation keeps: ids and position, nothing read from the record. */
const KEPT_METADATA = [
  'orgId',
  'recordId',
  'mimeType',
  'origin',
  'extension',
  'connector',
  'connectorId',
  'recordType',
  'sourceKind',
  'blockNum',
  'pageNum',
  'recordVersion',
] as const;

export function redactedCitationMetadata(m: unknown): Obj {
  const out: Obj = {};
  if (isObj(m))
    for (const k of KEPT_METADATA) if (m[k] !== undefined) out[k] = m[k];
  return {
    ...out,
    recordName: '',
    previewRenderable: false,
    hideWeburl: true,
    recordDeleted: true,
  };
}

const TOOL_RESULT_KEYS = ['resultPreview', 'resultSummary', 'resultView'];
/** The same in an engine's `tool_result` line, whose text itself is `result`. */
const FRAME_RESULT_KEYS = new Set(['result', ...TOOL_RESULT_KEYS]);

/**
 * An engine task's lines without what its tools and commands gave back: each line stays with its kind, its call and
 * what the call was asked. Null when nothing changes.
 */
function framesWithoutResults(frames: unknown): unknown[] | null {
  if (!Array.isArray(frames)) return null;
  const before = frames as unknown[];
  const out = before.map((frame): unknown => {
    if (!isObj(frame)) return frame;
    if (frame.kind === 'output' && frame.text !== '')
      return { ...frame, text: '' };
    const data = frame.data;
    if (
      frame.kind !== 'tool_result' ||
      !isObj(data) ||
      !Object.keys(data).some((k) => FRAME_RESULT_KEYS.has(k))
    )
      return frame;
    return {
      ...frame,
      data: Object.fromEntries(
        Object.entries(data).filter(([k]) => !FRAME_RESULT_KEYS.has(k)),
      ),
    };
  });
  return out.some((frame, i) => frame !== before[i]) ? out : null;
}

/** The parts without any tool result, sub-agents' included; null when there was none to remove. */
export function partsWithoutToolResults(parts: unknown): unknown[] | null {
  if (!Array.isArray(parts)) return null;
  const before = parts as unknown[];
  const out = before.map((part: unknown): unknown => {
    if (!isObj(part)) return part;
    const {
      resultPreview: _preview,
      resultSummary: _summary,
      resultView: _view,
      ...kept
    } = part;
    const nested = partsWithoutToolResults(part.parts);
    if (nested !== null) kept.parts = nested;
    const frames = framesWithoutResults(part.frames);
    if (frames !== null) kept.frames = frames;
    if (
      nested === null &&
      frames === null &&
      !('resultPreview' in part) &&
      !('resultSummary' in part) &&
      !('resultView' in part)
    )
      return part;
    return kept;
  });
  return out.some((part, i) => part !== before[i]) ? out : null;
}

/** Record ids a call may name: strings, each once. */
export const redactableRecordIds = (ids: readonly unknown[]): string[] => [
  ...new Set(
    ids.filter(
      (id): id is string =>
        typeof id === 'string' && id !== '' && id.length <= 128,
    ),
  ),
];

/**
 * Whether a stored citation names an indexed, uploaded or generated record, which a graph lookup decides: not a web
 * page, a public repository file or a live item, whose `recordId` names no record.
 */
export function namesGraphRecord(citationType: unknown, m: unknown): boolean {
  if (!isObj(m) || typeof m.recordId !== 'string' || m.recordId === '')
    return false;
  if (typeof citationType === 'string' && citationType.startsWith('web'))
    return false;
  if (m.origin === 'WEB_SEARCH' || m.origin === 'REPOSITORY') return false;
  // Trimmed and lowercased, as the Python verifier reads it (contracts/harness/vectors/citation-graph-record.json).
  const kind = citationSourceKind(m.sourceKind);
  if (kind === 'web' || kind === 'live') return false;
  // A chat citation names a conversation, not a graph record: the sweep would read it as deleted.
  if (isChatCitation(m)) return false;
  return !m.recordId.startsWith('live:');
}

/** The record ids of rows' `sourcesRead.recordIds`, each once: a live item's temporary id names no record. */
export const readRecordIds = (lists: readonly unknown[]): string[] => [
  ...new Set(
    lists.flatMap((ids) =>
      Array.isArray(ids)
        ? ids.filter(
            (id): id is string =>
              typeof id === 'string' && id !== '' && !id.startsWith('live:'),
          )
        : [],
    ),
  ),
];

/**
 * What a redaction knows of its records before it marks their citations: their ids, the ids of their citations, and
 * what a reference to one of them carries (its name and address).
 */
export interface GoneRecords {
  records: ReadonlySet<string>;
  citations: ReadonlySet<string>;
  names: ReadonlySet<string>;
}

/** The fields of an answer row its redaction reads. */
export interface RedactableFields {
  messageType?: unknown;
  content?: unknown;
  parts?: unknown;
  reasoning?: unknown;
  followUpQuestions?: unknown;
  referenceData?: unknown;
  citations?: unknown;
  sourcesRead?: unknown;
  sourceRemoved?: unknown;
  notFound?: unknown;
  limits?: unknown;
  labelVer?: unknown;
  provenance?: unknown;
}

/** The fields a row's redaction rewrites, only those that change; a note (`NOTE_KEYS`) that is null is removed. */
export type RowRedaction = Partial<
  Record<
    | 'content'
    | 'parts'
    | 'reasoning'
    | 'followUpQuestions'
    | 'referenceData'
    | 'citations'
    | 'sourceRemoved'
    | 'notFound'
    | 'limits'
    | 'provenance',
    unknown
  >
>;

/** An answer's notes on what it did not find or could not do: they name files. On its row and on its final text part. */
export const NOTE_KEYS = ['notFound', 'limits'] as const;

/** `holder` without an answer's notes; itself when it has none. */
export const withoutNotes = <T extends object>(holder: T): T =>
  NOTE_KEYS.some((k) => k in holder)
    ? (Object.fromEntries(
        Object.entries(holder).filter(
          ([k]) => !(NOTE_KEYS as readonly string[]).includes(k),
        ),
      ) as T)
    : holder;

/** A row as a read gives it: a removed answer (`sourceRemoved`) without its notes, those emptied before the notes went too. */
export const withoutRemovedNotes = <T extends object>(row: T): T => {
  const { sourceRemoved, parts } = row as RedactableFields;
  if (sourceRemoved !== true) return row;
  const kept = withoutNotes(row);
  return Array.isArray(parts)
    ? {
        ...kept,
        parts: (parts as unknown[]).map((p) =>
          isObj(p) ? withoutNotes(p) : p,
        ),
      }
    : kept;
};

/** What a step holds of what it read or was asked: the call's arguments and what it says it did. */
const STEP_KEYS = ['args', 'argsSummary', 'step', 'frames'];
/** Steps whose `content` is the model's own words about what it read. */
const WORDED_STEPS = new Set(['reasoning', 'sub_agent', 'engine_task']);
/** What an approval card holds of the call's arguments besides `args`: the person's edit of them. */
const APPROVAL_ARG_KEYS = ['editedArgs'];
/** The card's own copy of the arguments, inside its `approval` details (Python `tool_approvals._card_arguments`). */
const CARD_ARG_KEYS = new Set(['arguments', 'argumentsPreview']);

/** An approval nobody has answered yet: its card still asks, so its arguments stay unless they name a record. */
const pendingApproval = (part: Obj): boolean =>
  part.status === 'pending' || part.status === 'awaiting_approval';

/**
 * The parts without their tool results; when `reads`, without what each step was asked and said too; when `clearText`,
 * with every `text` part (a sub-agent's included) emptied and without its notes, or, for `earlier`, every one but the
 * final; when `unread`, with every `reasoning` part emptied and no notes. A dashboard it suggested, and the calls that
 * made it, lose their words when `reads` or `unread`. Null when nothing changes.
 */
function partsWithout(
  parts: unknown,
  reads: boolean,
  clearText: boolean | 'earlier',
  unread: boolean,
): unknown[] | null {
  if (!Array.isArray(parts)) return null;
  const before = parts as unknown[];
  const out = before.map((part): unknown => {
    if (!isObj(part)) return part;
    // A step of an answer that read a deleted record loses what it was asked, an approval card's included. A card
    // still asking is settled as expired, as the expiry settles it: its arguments may quote the record without naming
    // it, so nothing may approve the call as it stood (the caller refuses it in the approval's own store too).
    const clearsText =
      part.type === 'text' &&
      (clearText === true ||
        (clearText === 'earlier' && part.isFinal !== true));
    const dropped = new Set<string>([
      ...TOOL_RESULT_KEYS,
      ...(reads || (unread && DASHBOARD_TOOLS.has(String(part.toolName)))
        ? [...STEP_KEYS, ...APPROVAL_ARG_KEYS]
        : []),
      ...(clearsText || (unread && part.type === 'text') ? NOTE_KEYS : []),
    ]);
    const next: Obj = Object.fromEntries(
      Object.entries(part).filter(([k]) => !dropped.has(k)),
    );
    let touched = Object.keys(next).length < Object.keys(part).length;
    const frames = framesWithoutResults(next.frames);
    if (frames !== null) {
      next.frames = frames;
      touched = true;
    }
    if (reads && pendingApproval(part)) {
      if (part.type === 'approval') next.status = 'expired';
      else {
        next.status = 'blocked';
        next.approvalAnswer = 'expired';
      }
      // Told apart from an expiry by its deadline: the call must be refused in its own store (`redactionExpiredApprovals`).
      next.expiredBy = 'redaction';
      touched = true;
    }
    if (
      reads &&
      isObj(part.approval) &&
      Object.keys(part.approval).some((k) => CARD_ARG_KEYS.has(k))
    ) {
      next.approval = Object.fromEntries(
        Object.entries(part.approval).filter(([k]) => !CARD_ARG_KEYS.has(k)),
      );
      touched = true;
    }
    if (
      (clearsText ||
        (reads && WORDED_STEPS.has(String(part.type))) ||
        (unread && part.type === 'reasoning')) &&
      typeof part.content === 'string' &&
      part.content !== ''
    ) {
      next.content = '';
      touched = true;
    }
    if (
      (reads || unread) &&
      part.type === DASHBOARD_PROPOSAL_PART &&
      !(isObj(part.definition) && Object.keys(part.definition).length === 0)
    ) {
      next.definition = {};
      touched = true;
    }
    const nested = partsWithout(part.parts, reads, clearText, unread);
    if (nested !== null) {
      next.parts = nested;
      touched = true;
    }
    return touched ? next : part;
  });
  return out.some((part, i) => part !== before[i]) ? out : null;
}

const strings = (list: unknown): string[] =>
  Array.isArray(list)
    ? list.filter((x): x is string => typeof x === 'string')
    : [];

const nonEmpty = (list: unknown): boolean =>
  Array.isArray(list) && list.length > 0;

/** Whether a reference of the row is one of the records, by id. */
const namesByReference = (
  row: RedactableFields,
  records: ReadonlySet<string>,
): boolean =>
  Array.isArray(row.referenceData) &&
  (row.referenceData as unknown[]).some(
    (ref) =>
      isObj(ref) &&
      (records.has(String(ref.id)) ||
        (isObj(ref.metadata) && records.has(String(ref.metadata.recordId)))),
  );

/**
 * The fields of a row that change once `gone`'s records are deleted; null when none does. `reads`: the row read one of
 * them (`sourcesRead`). A row that cannot say what it read used a record it cites or references by id; naming none, it is
 * any other row, but loses its reasoning too, which may quote what it read, and its notes, which may name it: removing
 * its text could not be undone, and nothing shows that it used the record.
 *
 * - An answer that used a deleted record (cites it, or `reads`) is removed whole: a kept fragment can change what the
 *   rest means, and text the model wrote from the record without citing it cannot be told apart. Its text (`content`
 *   and every `text` part, a sub-agent's included), reasoning, follow-up questions, references and citations (but the
 *   links to the deleted records' own, which hold no text) and its notes (`NOTE_KEYS`) go, its steps lose what they were
 *   asked and returned, and `sourceRemoved: true` marks it.
 * - A failure that used one keeps its own words and loses every other `text` part: the answers its run gave before it.
 * - Any other row loses its tool results; one that `reads` loses its steps' arguments and words, its reasoning and
 *   follow-up questions, and every reference not shown to be a record it still read.
 * - A label that described the text is restamped for the new text, never one that no longer did.
 */
export function rowWithoutRecords(
  row: RedactableFields,
  gone: GoneRecords,
  reads: boolean,
): RowRedaction | null {
  const cites =
    Array.isArray(row.citations) &&
    (row.citations as unknown[]).some(
      (c) => isObj(c) && gone.citations.has(String(c.citationId)),
    );
  const names =
    row.sourcesRead === undefined && namesByReference(row, gone.records);
  const removed =
    row.messageType === 'bot_response' && (reads || cites || names);
  const out: RowRedaction = {};
  if (removed && typeof row.content === 'string' && row.content !== '')
    out.content = '';
  // A failure keeps its own words, not the answers its run gave before it.
  const failedAfter = row.messageType === 'error' && (reads || cites || names);
  // What it thought may quote what it read, which it cannot say, and its notes may name it.
  const unread =
    (row.messageType === 'bot_response' || row.messageType === 'error') &&
    row.sourcesRead === undefined;
  const parts = partsWithout(
    row.parts,
    reads || removed,
    removed || (failedAfter && 'earlier'),
    unread,
  );
  if (parts !== null) out.parts = parts;
  if ((reads || removed || unread) && nonEmpty(row.reasoning))
    out.reasoning = [];
  if ((reads || removed) && nonEmpty(row.followUpQuestions))
    out.followUpQuestions = [];
  if (removed && row.sourceRemoved !== true && Array.isArray(row.citations)) {
    // Only the links to the deleted records' citations stay (marked deleted, ids only): how the run-history pass and a
    // retried redaction still find the row. The rest of its sources list goes with the answer. A later delete of another
    // source leaves the links as the first left them.
    const linked = (row.citations as unknown[]).filter(
      (c) => isObj(c) && gone.citations.has(String(c.citationId)),
    );
    if (linked.length < row.citations.length) out.citations = linked;
  }
  if (removed || unread)
    for (const k of NOTE_KEYS) if (row[k] != null) out[k] = null;
  if (removed) {
    if (nonEmpty(row.referenceData)) out.referenceData = [];
  } else if (Array.isArray(row.referenceData)) {
    // An entry names what a tool returned by the tool's own id, name and address, rarely by the record's: in a row that
    // read a deleted record, only an entry shown to be a record it still read stays.
    const read = isObj(row.sourcesRead)
      ? strings(row.sourcesRead.recordIds)
      : [];
    const keptRead = new Set(read.filter((r) => !gone.records.has(r)));
    const kept = (row.referenceData as unknown[]).filter((ref) =>
      reads
        ? isObj(ref) &&
          (keptRead.has(String(ref.id)) ||
            (isObj(ref.metadata) &&
              keptRead.has(String(ref.metadata.recordId))))
        : !isObj(ref) ||
          !(
            gone.records.has(String(ref.id)) ||
            (isObj(ref.metadata) &&
              gone.records.has(String(ref.metadata.recordId))) ||
            gone.names.has(String(ref.name)) ||
            gone.names.has(String(ref.webUrl))
          ),
    );
    if (kept.length < row.referenceData.length) out.referenceData = kept;
  }
  if (removed && row.sourceRemoved !== true) out.sourceRemoved = true;
  if (('content' in out || 'parts' in out) && isObj(row.provenance)) {
    const label = row.provenance;
    const oldText = typeof row.content === 'string' ? row.content : undefined;
    if (
      typeof row.labelVer === 'string' &&
      label.ver === row.labelVer &&
      label.contentHash === labelContentHash(oldText, row.parts)
    ) {
      const newText = 'content' in out ? (out.content as string) : oldText;
      out.provenance = {
        ...label,
        contentHash: labelContentHash(
          newText,
          'parts' in out ? out.parts : row.parts,
        ),
      };
    }
  }
  return Object.keys(out).length > 0 ? out : null;
}

/** A card row's tools without their results (what the card showed of what its run read); null when none had one. */
export function toolsWithoutResults(tools: unknown): unknown[] | null {
  if (!Array.isArray(tools)) return null;
  const before = tools as unknown[];
  const out = before.map((t) => {
    if (!isObj(t) || !('toolResult' in t)) return t;
    const { toolResult: _result, ...kept } = t;
    return kept;
  });
  return out.some((t, i) => t !== before[i]) ? out : null;
}

/** An approval a redaction settled as expired, as its own store names it: Python's (`approvalId`) or a run's. */
export interface SettledApproval {
  approvalId?: string;
  interactionId?: string;
  runId?: string;
}

/**
 * Every approval card of `parts` a redaction expired (`expiredBy`), a sub-agent's included: reported on every redaction
 * that reaches the row, not only the one that expired it, so a caller that failed to refuse the call in its own store
 * refuses it on the retry.
 */
export function redactionExpiredApprovals(parts: unknown): SettledApproval[] {
  if (!Array.isArray(parts)) return [];
  return (parts as unknown[]).flatMap((part): SettledApproval[] => {
    if (!isObj(part)) return [];
    const nested = redactionExpiredApprovals(part.parts);
    if (part.expiredBy !== 'redaction') return nested;
    const approvalId = isObj(part.approval)
      ? part.approval.approvalId
      : undefined;
    const ids: SettledApproval = {
      ...(typeof approvalId === 'string' && { approvalId }),
      ...(typeof part.interactionId === 'string' && {
        interactionId: part.interactionId,
      }),
      ...(typeof part.runId === 'string' && { runId: part.runId }),
    };
    return [ids, ...nested];
  });
}

/** Approvals each once, in the order first seen. */
export const uniqueApprovals = (
  list: readonly SettledApproval[],
): SettledApproval[] => [
  ...new Map(
    list.map((a) => [
      `${a.approvalId ?? ''}|${a.interactionId ?? ''}|${a.runId ?? ''}`,
      a,
    ]),
  ).values(),
];

/** `GoneRecords` from the records' ids and their citations as stored before the marking. */
export function goneRecordsOf(
  records: ReadonlySet<string>,
  citations: ReadonlyArray<{ id: string; metadata: unknown }>,
): GoneRecords {
  const names = new Set<string>();
  for (const c of citations) {
    if (!isObj(c.metadata)) continue;
    for (const v of [c.metadata.recordName, c.metadata.webUrl])
      if (typeof v === 'string' && v !== '') names.add(v);
  }
  return { records, citations: new Set(citations.map((c) => c.id)), names };
}

/** Whether a stored value names one of the records anywhere in it. */
export const mentionsAny = (
  value: unknown,
  records: ReadonlySet<string>,
): boolean => {
  const text = JSON.stringify(value ?? null);
  return [...records].some((r) => text.includes(r));
};
