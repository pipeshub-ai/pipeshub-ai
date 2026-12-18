/**
 * What a deleted record leaves in the conversations of its org (`redactRecordText`), store-neutral.
 *
 * A citation keeps its id, its place (`chunkIndex`, block and page numbers) and its record id, so the answer's `[N]`
 * markers still line up and the reader check still finds the record unreadable; its passage, block text, record name
 * and every other field of its metadata go, and `recordDeleted` marks it. An answer row that cites the record, read it
 * (`sourcesRead`), or has no `sourcesRead` and sits in a conversation where a row cites it, loses the results of its
 * tool calls: a preview cannot be split by record. The answer's own text is left as it is.
 */
import { citationSourceKind, isChatCitation } from './citation-fields';
import { isObj, type Obj } from './stored-shapes';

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
