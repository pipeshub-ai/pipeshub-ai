/**
 * The rules every citation write keeps, on both document stores and in the store-to-store copy (MEM-V2-CIT-1a; design
 * memory-v2 3.12):
 * - the verification fields are optional, and one that is malformed is dropped (named in a log line, never its value)
 *   while the citation is kept, so a writer bug cannot lose an answer's citations;
 * - `sourceKind` is compared, and stored, as its normalised kind;
 * - a chat citation holds references and hashes only: no `quote`, `blockText` or `content` (R4-1). An answer can be
 *   shared with people who may not read the cited conversation; the text is resolved for each viewer.
 */
import { Logger } from '../../services/logger.service';

type Obj = Record<string, unknown>;

/** `o` without `keys`. */
const without = (o: Obj, keys: readonly string[]): Obj =>
  Object.fromEntries(Object.entries(o).filter(([k]) => !keys.includes(k)));

const isObj = (v: unknown): v is Obj =>
  v !== null && typeof v === 'object' && !Array.isArray(v);

const logger = Logger.getInstance({ service: 'ConversationCitations' });

export const CITATION_SOURCE_KINDS = [
  'indexed',
  'attachment',
  'generated',
  'live',
  'web',
  'chat',
] as const;
export const CHAT_SOURCE_KIND = 'chat';

/** The optional fields a citation accepts since CIT-1a; nothing writes them before CIT-1b. */
export const CITATION_VERIFICATION_FIELDS = [
  'externalRevisionId',
  'blockId',
  'span',
  'quote',
  'blockHash',
  'quoteHash',
  'recordHash',
  'fetchedAt',
  'indexedAt',
] as const;

// The same patterns as the `x.pipeshub.citation.recorded` contract.
const HASH = /^[a-z0-9]+-[A-Za-z0-9+/=_-]{8,256}$/;
const TIME =
  /^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,9})?Z$/;

const token = (v: unknown): string | undefined =>
  typeof v === 'string' && v.length > 0 && v.length <= 1024 ? v : undefined;
const offset = (v: unknown): number | undefined =>
  typeof v === 'number' && Number.isSafeInteger(v) && v >= 0 ? v : undefined;
const text = (v: unknown, max: number): string | undefined =>
  typeof v === 'string' && v.length <= max ? v : undefined;

/** The field as stored, or undefined when it is malformed. */
function cleanField(k: string, v: unknown): unknown {
  switch (k) {
    case 'externalRevisionId':
    case 'blockId':
      return token(v);
    case 'blockHash':
    case 'quoteHash':
    case 'recordHash':
      return typeof v === 'string' && HASH.test(v) ? v : undefined;
    case 'fetchedAt':
    case 'indexedAt':
      return typeof v === 'string' && TIME.test(v) ? v : undefined;
    case 'span': {
      if (!isObj(v)) return undefined;
      const start = offset(v.start),
        end = offset(v.end);
      return start === undefined || end === undefined || end < start
        ? undefined
        : { start, end };
    }
    case 'quote': {
      if (!isObj(v)) return undefined;
      const exact = text(v.exact, 8192);
      if (!exact) return undefined;
      const prefix = text(v.prefix, 1024),
        suffix = text(v.suffix, 1024);
      // A malformed prefix or suffix fails the whole quote: context that cannot be trusted cannot locate it.
      if (
        (v.prefix !== undefined && prefix === undefined) ||
        (v.suffix !== undefined && suffix === undefined)
      )
        return undefined;
      return {
        exact,
        ...(prefix !== undefined && { prefix }),
        ...(suffix !== undefined && { suffix }),
      };
    }
    default:
      return v;
  }
}

/** A known kind in its normal form (`' Chat'` is `chat`); anything else as given. */
export function citationSourceKind(v: unknown): unknown {
  if (typeof v !== 'string') return v;
  const n = v.trim().toLowerCase();
  return (CITATION_SOURCE_KINDS as readonly string[]).includes(n) ? n : v;
}

export const isChatCitation = (metadata: unknown): boolean =>
  isObj(metadata) &&
  citationSourceKind(metadata.sourceKind) === CHAT_SOURCE_KIND;

export interface CleanedCitation {
  content: unknown;
  metadata: Obj;
  /** The verification fields dropped as malformed, by name. */
  dropped: string[];
}

/** A citation as the stores keep it. `metadata` is a shallow copy; the input is not changed. */
export function cleanCitation(
  content: unknown,
  metadata: unknown,
): CleanedCitation {
  const m: Obj = isObj(metadata) ? { ...metadata } : {};
  const dropped: string[] = [];
  if (m.sourceKind !== undefined)
    m.sourceKind = citationSourceKind(m.sourceKind);
  for (const k of CITATION_VERIFICATION_FIELDS) {
    if (m[k] === undefined) continue;
    const v = cleanField(k, m[k]);
    if (v === undefined) dropped.push(k);
    else m[k] = v;
  }
  const kept = without(m, dropped);
  if (kept.sourceKind !== CHAT_SOURCE_KIND)
    return { content, metadata: kept, dropped };
  return {
    content: '',
    metadata: without(kept, ['quote', 'blockText']),
    dropped,
  };
}

/**
 * A stored citation document or row (`content`, `metadata`) as the stores keep it, for paths that copy stored data
 * rather than write through a repository: the store-to-store copy and a session backup's restore.
 */
export function cleanStoredCitation<T extends Obj>(
  doc: T,
): { doc: T; changed: boolean } {
  if (!isObj(doc.metadata)) return { doc, changed: false };
  const r = cleanCitation(doc.content, doc.metadata);
  const changed =
    JSON.stringify(r.metadata) !== JSON.stringify(doc.metadata) ||
    (doc.content !== undefined && r.content !== doc.content);
  if (!changed) return { doc, changed };
  const out: Obj = { ...doc, metadata: r.metadata };
  if (doc.content !== undefined) out.content = r.content;
  return { doc: out as T, changed };
}

export function logDroppedCitationFields(
  dropped: string[],
  store: string,
): void {
  if (dropped.length === 0) return;
  logger.warn('citation.fields_dropped', {
    store,
    dropped_fields: [...new Set(dropped)].sort().join(','),
    dropped_count: dropped.length,
  });
}

const META = 'metadata.';
const TEXT_PATHS = ['metadata.quote', 'metadata.blockText'];

/**
 * A MongoDB update of a citation, cleaned as `cleanCitation` cleans a whole one. A text field (`content`, `quote`,
 * `blockText`) set without the citation's kind in the same update is refused: the stored kind is not known here, and a
 * chat citation must not gain text. Partial writes inside a verification field and pipeline updates are refused too.
 */
export function cleanCitationUpdate(update: unknown): {
  update: unknown;
  dropped: string[];
} {
  if (Array.isArray(update))
    throw new Error('citation.pipeline_update_refused');
  if (!isObj(update)) return { update, dropped: [] };
  if (!Object.keys(update).some((k) => k.startsWith('$'))) {
    const r = cleanCitation(update.content, update.metadata);
    const out: Obj = { ...update, metadata: r.metadata };
    if ('content' in update || isChatCitation(r.metadata))
      out.content = r.content;
    return { update: out, dropped: r.dropped };
  }
  const out: Obj = { ...update };
  const dropped: string[] = [];
  for (const op of ['$set', '$setOnInsert']) {
    if (!isObj(update[op])) continue;
    let s: Obj = { ...update[op] };
    if (isObj(s.metadata)) {
      const r = cleanCitation(s.content, s.metadata);
      s.metadata = r.metadata;
      if ('content' in s || isChatCitation(r.metadata)) s.content = r.content;
      dropped.push(...r.dropped);
      out[op] = s;
      continue;
    }
    const malformed: string[] = [];
    for (const key of Object.keys(s)) {
      if (!key.startsWith(META)) continue;
      const [top = '', ...rest] = key.slice(META.length).split('.');
      if (!(CITATION_VERIFICATION_FIELDS as readonly string[]).includes(top))
        continue;
      if (rest.length > 0)
        throw new Error('citation.partial_field_update_refused');
      const v = cleanField(top, s[key]);
      if (v === undefined) {
        malformed.push(key);
        dropped.push(top);
      } else s[key] = v;
    }
    s = without(s, malformed);
    out[op] = s;
    const kindKey = `${META}sourceKind`;
    if (kindKey in s) s[kindKey] = citationSourceKind(s[kindKey]);
    const writesText =
      (typeof s.content === 'string' && s.content !== '') ||
      Object.keys(s).some((k) =>
        TEXT_PATHS.some((p) => k === p || k.startsWith(`${p}.`)),
      );
    const toChat = s[kindKey] === CHAT_SOURCE_KIND;
    if (writesText && !(kindKey in s))
      throw new Error('citation.text_update_needs_source_kind');
    if (!toChat) continue;
    // A citation turned into a chat citation loses the text it held before, not only the text this update writes.
    if (op === '$set') {
      const unset = isObj(out.$unset) ? { ...out.$unset } : {};
      for (const p of TEXT_PATHS) unset[p] = '';
      out.$unset = unset;
      s.content = '';
    }
    const stripped = without(
      s,
      Object.keys(s).filter((k) =>
        TEXT_PATHS.some((p) => k === p || k.startsWith(`${p}.`)),
      ),
    );
    if ('content' in stripped) stripped.content = '';
    out[op] = stripped;
  }
  return { update: out, dropped };
}
