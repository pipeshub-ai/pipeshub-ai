/**
 * What a deleted record leaves in the conversations of its org (`redactRecordText`), store-neutral.
 *
 * A citation keeps its id, its place (`chunkIndex`, block and page numbers) and its record id, so the answer's `[N]`
 * markers still line up and the reader check still finds the record unreadable; its passage, block text, record name
 * and every other field of its metadata go, and `recordDeleted` marks it. An answer row that cites the record, read it
 * (`sourcesRead`), or has no `sourcesRead` and sits in a conversation where a row cites it, loses the results of its
 * tool calls: a preview cannot be split by record. Its own text loses what quotes the record (`rowWithoutRecords`).
 */
import { labelContentHash } from '../../../modules/enterprise_search/services/conversation/privacy/label';
import { isObj, type Obj } from './stored-shapes';

/**
 * The redaction a record's request is finished at (`finishRedaction`): what every step of a record delete removes. A
 * record requested and not finished at this version (an older release's redaction, or a run that failed part way) is
 * redacted again by the deleted-record sweep (`listUnfinishedRedactions`). Raise it when a step is added.
 */
export const CURRENT_REDACTION_VERSION = 2;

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
    if (
      nested === null &&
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
  if (m.sourceKind === 'web' || m.sourceKind === 'live') return false;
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

/** A citation marker of an answer's text: `[N]`, `[^N]`, `[[N]]`, or the badge `[N](url)`. */
const MARK = String.raw`\[\[?\^?\d+\]\]?(?:\([^)\s]*\))?`;
const MARKER = new RegExp(String.raw`\[\[?\^?(\d+)\]\]?(?:\([^)\s]*\))?`, 'g');
/** A line that is one unit whole: a list item, a table row, a heading or a quote. */
const WHOLE_LINE = /^\s*(?:[-*+]\s|\d+[.)]\s|\||#|>)/;
const FENCE = /^\s*(?:```|~~~)/;
/**
 * Where a paragraph splits into sentences: after `.`, `!` or `?` and the markers that follow it (on the same sentence,
 * spaced or not), at spacing (a soft line break included), before what starts a sentence and is not a marker. The
 * spacing is captured, so the paragraph is put back as it was. A boundary missed keeps a larger unit, which removes
 * more, never less. What a pass leaves (`[N].`) reads as a marker closing the sentence before it, so a later pass
 * skips the markers it already applied (`appliedMarkers`).
 */
const SENTENCE_END = new RegExp(
  String.raw`(?<!\b(?:e\.g|i\.e|vs|etc|cf|al|approx|Dr|Mr|Mrs|Ms|St|No|Fig)\.)(?<=[.!?](?:\s*${MARK})*)(\s+)(?!${MARK})(?=[A-Z0-9"'“(*_[])`,
);

const markersOf = (unit: string): number[] =>
  [...unit.matchAll(MARKER)].map((m) => Number(m[1]));

/** What a removed unit leaves: the deleted records' markers, without the badge's link (the record's address). */
const leftOf = (unit: string, deleted: ReadonlySet<number>): string =>
  [...new Set(markersOf(unit).filter((n) => deleted.has(n)))]
    .map((n) => `[${String(n)}]`)
    .join('');

/**
 * Whether text has nothing left to show but markers of `removed` sources, with spacing and punctuation: what removing
 * every unit leaves (`[1]. [1].`). Such an answer is cleared whole, whatever else it read.
 */
export const onlyRemovedMarkers = (
  t: unknown,
  removed: ReadonlySet<number>,
): boolean =>
  typeof t !== 'string' ||
  (markersOf(t).every((n) => removed.has(n)) &&
    /^[\s\p{P}]*$/u.test(t.replace(MARKER, '')));

const cites = (unit: string, deleted: ReadonlySet<number>): boolean =>
  markersOf(unit).some((n) => deleted.has(n));

function lineWithout(
  line: string,
  deleted: ReadonlySet<number>,
  shown: ReadonlySet<number>,
): string {
  if (!cites(line, deleted)) return line;
  const left = leftOf(line, shown);
  if (/^\s*\|/.test(line)) {
    // A table row keeps its columns, the first holding the markers, so the table still renders.
    const cells = line
      .trim()
      .replace(/^\||\|$/g, '')
      .split('|').length;
    return `| ${left} |${' |'.repeat(Math.max(0, cells - 1))}`;
  }
  const lead = /^\s*(?:[-*+]\s|\d+[.)]\s|#+\s*|>\s*)/.exec(line)?.[0] ?? '';
  return `${lead}${left}`;
}

/** A paragraph (its soft-wrapped lines together) without the sentences that cite a deleted record. */
function paragraphWithout(
  text: string,
  deleted: ReadonlySet<number>,
  shown: ReadonlySet<number>,
): string {
  if (!cites(text, deleted)) return text;
  return text
    .split(SENTENCE_END)
    .map((unit, i) =>
      // Odd pieces are the spacing between sentences. The full stop keeps what is left a sentence of its own, so the
      // next one is never taken with it on a rerun.
      i % 2 === 0 && cites(unit, deleted) ? `${leftOf(unit, shown)}.` : unit,
    )
    .join('');
}

/**
 * An answer's text without each unit (a sentence of a paragraph, soft-wrapped lines together, or a list item, table
 * row, heading or quote line) that carries a marker of a deleted record's citation (`deleted`, the citations'
 * `chunkIndex`): the unit may quote the record, and one that cites a kept record too cannot be split. Each unit leaves
 * the deleted markers in its place, which the reader sees as the citations' "Source deleted"; the markers an earlier
 * pass left in it (`applied`) stay too. Null when nothing was removed.
 */
export function proseWithoutCitations(
  text: unknown,
  deleted: ReadonlySet<number>,
  applied: ReadonlySet<number> = new Set(),
): string | null {
  if (typeof text !== 'string' || deleted.size === 0) return null;
  const shown = new Set([...deleted, ...applied]);
  const out: string[] = [];
  let paragraph: string[] = [];
  let fenced = false;
  const flush = (): void => {
    if (paragraph.length > 0)
      out.push(paragraphWithout(paragraph.join('\n'), deleted, shown));
    paragraph = [];
  };
  for (const line of text.split('\n')) {
    if (FENCE.test(line)) {
      flush();
      fenced = !fenced;
      out.push(lineWithout(line, deleted, shown));
    } else if (fenced || line.trim() === '' || WHOLE_LINE.test(line)) {
      flush();
      out.push(lineWithout(line, deleted, shown));
    } else paragraph.push(line);
  }
  flush();
  const joined = out.join('\n');
  return joined === text ? null : joined;
}

/**
 * What a redaction knows of its records before it marks their citations: their ids, the marker (`chunkIndex`) of each
 * of their citations by id, and what a reference to one of them carries (its name and address).
 */
export interface GoneRecords {
  records: ReadonlySet<string>;
  markers: ReadonlyMap<string, number>;
  names: ReadonlySet<string>;
  /**
   * What earlier redactions already removed, as far as the caller looked it up (`unknownSourcesOf`): citations already
   * marked deleted, and records a redaction was requested for. Counted as deleted when deciding whether every source of
   * an answer is gone; one not looked up counts as kept, which removes less of the answer, never of what is deleted.
   */
  earlier: { citations: Set<string>; records: Set<string> };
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
  labelVer?: unknown;
  provenance?: unknown;
}

/**
 * The row flag a redaction leaves, which the web app words in the reader's language: `whole` when every source the
 * answer used was deleted (its text is gone), `part` when some of it was (the units that cited it are gone, and its
 * steps when it read it).
 */
export interface SourceRemoved {
  scope: 'part' | 'whole';
  /**
   * The markers whose units a pass removed, and the hash of the text it left (`textHash`): a later pass skips them
   * while the text is still that, since what a pass leaves (`[N].`) reads as a marker closing the sentence before it.
   */
  markers?: number[];
  text?: string;
}

/** Every `text` part's content, a sub-agent's included: the text a pass rewrites besides `content`. */
const textsOf = (parts: unknown): unknown[] =>
  Array.isArray(parts)
    ? parts.flatMap((p) =>
        isObj(p)
          ? [...(p.type === 'text' ? [p.content] : []), ...textsOf(p.parts)]
          : [],
      )
    : [];

const textHash = (content: unknown, parts: unknown): string =>
  labelContentHash(
    typeof content === 'string' ? content : undefined,
    textsOf(parts),
  );

/** The markers an earlier pass removed the units of, while the row's text is still what it left; none otherwise. */
export function appliedMarkers(row: RedactableFields): ReadonlySet<number> {
  const s = row.sourceRemoved;
  if (
    !isObj(s) ||
    !Array.isArray(s.markers) ||
    s.text !== textHash(row.content, row.parts)
  )
    return new Set();
  return new Set(s.markers.filter((n): n is number => typeof n === 'number'));
}

/** The fields a row's redaction rewrites, only those that change. */
export type RowRedaction = Partial<
  Record<
    | 'content'
    | 'parts'
    | 'reasoning'
    | 'followUpQuestions'
    | 'referenceData'
    | 'sourceRemoved'
    | 'provenance',
    unknown
  >
>;

const TOOL_RESULT_KEYS = ['resultPreview', 'resultSummary', 'resultView'];
/** What a step holds of what it read or was asked: the call's arguments and what it says it did. */
const STEP_KEYS = ['args', 'argsSummary', 'step', 'frames'];
/** Steps whose `content` is the model's own words about what it read. */
const WORDED_STEPS = new Set(['reasoning', 'sub_agent', 'engine_task']);
/** What an approval card holds of the call's arguments besides `args`: the person's edit of them. */
const APPROVAL_ARG_KEYS = ['editedArgs'];
/** The card's own copy of the arguments, inside its `approval` details (Python `tool_approvals._card_arguments`). */
const CARD_ARG_KEYS = new Set(['arguments', 'argumentsPreview']);

type TextRule = (text: unknown) => string | null;

/** An approval nobody has answered yet: its card still asks, so its arguments stay unless they name a record. */
const pendingApproval = (part: Obj): boolean =>
  part.status === 'pending' || part.status === 'awaiting_approval';

function partsWithout(
  parts: unknown,
  text: TextRule,
  reads: boolean,
  records: ReadonlySet<string>,
): unknown[] | null {
  if (!Array.isArray(parts)) return null;
  const before = parts as unknown[];
  const out = before.map((part): unknown => {
    if (!isObj(part)) return part;
    // A step of an answer that read a deleted record loses what it was asked, an approval card's included. A card
    // still asking is settled as expired, as the expiry settles it: its arguments may quote the record without naming
    // it, so nothing may approve the call as it stood (the caller refuses it in the approval's own store too).
    const asked = reads;
    const dropped = new Set(
      asked
        ? [...TOOL_RESULT_KEYS, ...STEP_KEYS, ...APPROVAL_ARG_KEYS]
        : TOOL_RESULT_KEYS,
    );
    const next: Obj = Object.fromEntries(
      Object.entries(part).filter(([k]) => !dropped.has(k)),
    );
    let touched = Object.keys(next).length < Object.keys(part).length;
    if (asked && pendingApproval(part)) {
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
      asked &&
      isObj(part.approval) &&
      Object.keys(part.approval).some((k) => CARD_ARG_KEYS.has(k))
    ) {
      next.approval = Object.fromEntries(
        Object.entries(part.approval).filter(([k]) => !CARD_ARG_KEYS.has(k)),
      );
      touched = true;
    }
    if (part.type === 'text') {
      const t = text(part.content);
      if (t !== null) {
        next.content = t;
        touched = true;
      }
    } else if (
      reads &&
      WORDED_STEPS.has(String(part.type)) &&
      typeof part.content === 'string' &&
      part.content !== ''
    ) {
      next.content = '';
      touched = true;
    }
    const nested = partsWithout(part.parts, text, reads, records);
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

const recordGone = (id: string, gone: GoneRecords): boolean =>
  gone.records.has(id) || gone.earlier.records.has(id);

/**
 * Whether every source of an answer is deleted, by this request or an earlier one: each citation it links (`links`,
 * citation ids) and each record it read (`reads`).
 */
export function everySourceGone(
  links: readonly string[],
  reads: readonly string[],
  gone: GoneRecords,
): boolean {
  return (
    links.every(
      (id) => gone.markers.has(id) || gone.earlier.citations.has(id),
    ) && reads.every((r) => recordGone(r, gone))
  );
}

/**
 * The sources of `rows` neither this request nor an earlier lookup accounts for: their citation ids (look up whether
 * each is already marked deleted) and the records they read (look up whether a redaction was requested for each). The
 * caller adds what it finds to `gone.earlier`.
 */
export function unknownSourcesOf(
  rows: readonly RedactableFields[],
  gone: GoneRecords,
): { citations: string[]; records: string[] } {
  const citations = new Set<string>();
  const records = new Set<string>();
  for (const row of rows) {
    if (Array.isArray(row.citations))
      for (const c of row.citations as unknown[]) {
        const id = isObj(c) ? String(c.citationId) : '';
        if (id && !gone.markers.has(id) && !gone.earlier.citations.has(id))
          citations.add(id);
      }
    if (isObj(row.sourcesRead))
      for (const r of strings(row.sourcesRead.recordIds))
        if (!recordGone(r, gone) && !r.startsWith('live:')) records.add(r);
  }
  return { citations: [...citations], records: [...records] };
}

/**
 * The fields of an answer row that change once `gone`'s records are deleted; null when none does. `reads`: the row
 * read one of them (`sourcesRead`), or cannot say what it read and sits beside a row that cites one.
 *
 * - Its text (`content` and every `text` part, a sub-agent's included, by one rule, so a replay of either brings
 *   nothing back) loses each unit that carries a marker of a deleted record's citation (`proseWithoutCitations`);
 *   when every source the answer used was deleted, the whole text goes.
 * - Its tool results go, and when it read a record, its reasoning, its steps' arguments and words, and its follow-up
 *   questions: none of them is split by record.
 * - Its references to a deleted record go.
 * - `sourceRemoved` says what went; a label that described the text is restamped for the new text, never one that no
 *   longer did.
 */
export function rowWithoutRecords(
  row: RedactableFields,
  gone: GoneRecords,
  reads: boolean,
): RowRedaction | null {
  const linked = Array.isArray(row.citations)
    ? (row.citations as unknown[]).map((c) =>
        isObj(c) ? String(c.citationId) : '',
      )
    : [];
  const applied = appliedMarkers(row);
  const deleted = new Set<number>();
  for (const id of linked) {
    const n = gone.markers.get(id);
    if (n !== undefined && !applied.has(n)) deleted.add(n);
  }
  const read = isObj(row.sourcesRead) ? strings(row.sourcesRead.recordIds) : [];
  const readsGone = read.some((r) => gone.records.has(r));
  // Every source the answer used is deleted, by this request or an earlier one: what it read, and what it cites.
  let whole =
    (deleted.size > 0 || readsGone) && everySourceGone(linked, read, gone);
  const textRule =
    (all: boolean): TextRule =>
    (t) =>
      all
        ? typeof t === 'string' && t !== ''
          ? ''
          : null
        : proseWithoutCitations(t, deleted, applied);
  let content = textRule(whole)(row.content);
  let parts = partsWithout(row.parts, textRule(whole), reads, gone.records);
  // Whole follows what is left to show, not what was read: text with nothing but deleted sources' markers goes whole.
  if (!whole && (deleted.size > 0 || applied.size > 0)) {
    const removed = new Set([...applied, ...deleted]);
    const left = [content ?? row.content, ...textsOf(parts ?? row.parts)];
    if (left.every((t) => onlyRemovedMarkers(t, removed))) {
      whole = true;
      content = textRule(true)(row.content);
      parts = partsWithout(row.parts, textRule(true), reads, gone.records);
    }
  }
  const out: RowRedaction = {};
  if (content !== null) out.content = content;
  if (parts !== null) out.parts = parts;
  if (reads && Array.isArray(row.reasoning) && row.reasoning.length > 0)
    out.reasoning = [];
  if (
    reads &&
    Array.isArray(row.followUpQuestions) &&
    row.followUpQuestions.length > 0
  )
    out.followUpQuestions = [];
  if (Array.isArray(row.referenceData)) {
    // An entry names what a tool returned by the tool's own id, name and address, rarely by the record's: in an answer
    // that read a deleted record, only an entry shown to be a record it still read stays.
    const keptRead = new Set(read.filter((r) => !recordGone(r, gone)));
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
  if (row.messageType === 'bot_response') {
    const before = isObj(row.sourceRemoved) ? row.sourceRemoved.scope : null;
    const scope =
      whole || before === 'whole'
        ? 'whole'
        : reads || deleted.size > 0 || applied.size > 0
          ? 'part'
          : null;
    const markers =
      scope === 'part'
        ? [...new Set([...applied, ...deleted])].sort((x, y) => x - y)
        : [];
    const next: SourceRemoved = { scope: scope ?? 'part' };
    if (markers.length > 0) {
      next.markers = markers;
      next.text = textHash(
        'content' in out ? out.content : row.content,
        'parts' in out ? out.parts : row.parts,
      );
    }
    const was = isObj(row.sourceRemoved) ? row.sourceRemoved : {};
    if (
      scope !== null &&
      (scope !== before ||
        next.text !== was.text ||
        JSON.stringify(next.markers) !== JSON.stringify(was.markers))
    )
      out.sourceRemoved = next;
  }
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
  citations: ReadonlyArray<{
    id: string;
    chunkIndex: unknown;
    metadata: unknown;
  }>,
): GoneRecords {
  const markers = new Map<string, number>();
  const names = new Set<string>();
  for (const c of citations) {
    if (typeof c.chunkIndex === 'number') markers.set(c.id, c.chunkIndex);
    if (!isObj(c.metadata)) continue;
    for (const v of [c.metadata.recordName, c.metadata.webUrl])
      if (typeof v === 'string' && v !== '') names.add(v);
  }
  return {
    records,
    markers,
    names,
    earlier: { citations: new Set(), records: new Set() },
  };
}

/** Whether a stored value names one of the records anywhere in it. */
export const mentionsAny = (
  value: unknown,
  records: ReadonlySet<string>,
): boolean => {
  const text = JSON.stringify(value ?? null);
  return [...records].some((r) => text.includes(r));
};
