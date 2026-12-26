/**
 * The rules every citation write keeps, on both document stores and in the store-to-store copy (MEM-V2-CIT-1a; design
 * memory-v2 3.12):
 * - the verification fields are optional, and one that is malformed is dropped (named in a log line, never its value)
 *   while the citation is kept, so a writer bug cannot lose an answer's citations;
 * - `sourceKind` is compared, and stored, as its normalised kind;
 * - a chat citation holds references and hashes only: no `quote`, `blockText`, `recordName`, `webUrl` or `content` (R4-1). An
 *   answer can be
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
  /^([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})(\.[0-9]{1,9})?Z$/;

/** Lengths in code points, as the contract's JSON Schema counts them (an emoji is one, not two UTF-16 units). */
const length = (v: string): number => Array.from(v).length;
const token = (v: unknown): string | undefined =>
  typeof v === 'string' && v.length > 0 && length(v) <= 1024 ? v : undefined;
/** A number, or a BSON number as strict EJSON parses one (a session backup's restore reads `{"$numberInt": "4"}`). */
function numberOf(v: unknown): unknown {
  if (!isObj(v)) return v;
  const kind = v._bsontype;
  if (kind !== 'Int32' && kind !== 'Double' && kind !== 'Long') return v;
  // Read only through a real method: a look-alike object is malformed (dropped), never a thrown write.
  const method: string = kind === 'Long' ? 'toNumber' : 'valueOf';
  const read = v[method];
  return typeof read === 'function' ? Number(Reflect.apply(read, v, [])) : v;
}
const offset = (raw: unknown): number | undefined => {
  const v = numberOf(raw);
  return typeof v === 'number' && Number.isSafeInteger(v) && v >= 0
    ? v
    : undefined;
};
const text = (v: unknown, max: number): string | undefined =>
  typeof v === 'string' && length(v) <= max ? v : undefined;
/** An RFC 3339 UTC time that names a real instant: the shape alone lets `2026-02-30T25:61:61Z` through. */
function time(v: unknown): string | undefined {
  if (typeof v !== 'string') return undefined;
  const m = TIME.exec(v);
  if (!m) return undefined;
  const [y = 0, mo = 0, d = 0, h = 0, mi = 0, sec = 0] = m
    .slice(1, 7)
    .map(Number);
  const day = new Date(Date.UTC(y, mo - 1, d));
  const real =
    day.getUTCFullYear() === y &&
    day.getUTCMonth() === mo - 1 &&
    day.getUTCDate() === d &&
    h < 24 &&
    mi < 60 &&
    sec < 60;
  return real ? v : undefined;
}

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
      return time(v);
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
/** A backfilled block reference as stored, or null when its block id is malformed; a malformed hash is left out. */
export function cleanBlockFill(fill: {
  blockId: unknown;
  blockHash?: unknown;
}): { blockId: string; blockHash?: string } | null {
  const blockId = cleanField('blockId', fill.blockId);
  if (typeof blockId !== 'string') return null;
  const blockHash = cleanField('blockHash', fill.blockHash);
  return typeof blockHash === 'string' ? { blockId, blockHash } : { blockId };
}

export function citationSourceKind(v: unknown): unknown {
  if (typeof v !== 'string') return v;
  const n = v.trim().toLowerCase();
  return (CITATION_SOURCE_KINDS as readonly string[]).includes(n) ? n : v;
}

export const isChatCitation = (metadata: unknown): boolean =>
  isObj(metadata) &&
  citationSourceKind(metadata.sourceKind) === CHAT_SOURCE_KIND;

/**
 * What a chat citation never holds in its metadata (its `content` is empty too). `webUrl` is a text-fragment link
 * (`#:~:text=` holds the words) on the answer path; a chat's message link is resolved for the viewer, not stored.
 */
export const CHAT_TEXT = ['quote', 'blockText', 'recordName', 'webUrl'];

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
    metadata: without(kept, CHAT_TEXT),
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
const KIND = `${META}sourceKind`;
const TEXT_PATHS = CHAT_TEXT.map((k) => `${META}${k}`);
/** Operators an update of citation text or metadata may use; any other one on those paths is refused. */
const CLEANED_OPERATORS = ['$set', '$setOnInsert', '$unset'];

const onPath = (key: string, path: string): boolean =>
  key === path || key.startsWith(`${path}.`) || path.startsWith(`${key}.`);
const isTextKey = (key: string): boolean =>
  key === 'content' || TEXT_PATHS.some((p) => onPath(key, p));
const isCitationBody = (key: string): boolean =>
  key === 'content' || key === 'metadata' || key.startsWith(META);

/**
 * Upserts of citations are refused. An upsert inserts its filter's equality fields, which MongoDB also takes from
 * `$and`, single-branch `$or` and nested forms, so no check of the filter is complete; and no writer upserts a citation.
 */
export function assertNotCitationUpsert(upsert: unknown): void {
  if (upsert === true) throw new Error('citation.upsert_refused');
}

/**
 * A MongoDB update of a citation, cleaned as `cleanCitation` cleans a whole one. `replacement` is set for
 * `replaceOne`-style writes; an operator-free update is otherwise a `$set` (as Mongoose reads it), never a new metadata.
 *
 * - A whole `metadata` it sets is a whole citation's, so its kind is the one it names (none: not chat).
 * - A dotted write of text (`content`, `metadata.quote`, `.blockText`, `.recordName`) must name the kind in the same
 *   update: the stored kind is not known here, and a chat citation must not gain text. A citation turned into a chat
 *   citation loses the text it held.
 * - Any other operator on the citation's text or metadata (`$rename`, `$max`, `$push`, …), a pipeline, and a partial
 *   write inside a verification field are refused.
 */
export function cleanCitationUpdate(
  update: unknown,
  replacement = false,
): { update: unknown; dropped: string[] } {
  if (Array.isArray(update))
    throw new Error('citation.pipeline_update_refused');
  if (!isObj(update)) return { update, dropped: [] };
  const shorthand = Object.keys(update).filter((k) => !k.startsWith('$'));
  if (shorthand.length > 0 && shorthand.length < Object.keys(update).length) {
    // Mongoose sets a plain key beside operators too: it is one more `$set` key.
    const moved = Object.fromEntries(shorthand.map((k) => [k, update[k]]));
    const set = isObj(update.$set) ? update.$set : {};
    return cleanCitationUpdate(
      { ...without(update, shorthand), $set: { ...set, ...moved } },
      replacement,
    );
  }
  if (shorthand.length > 0) {
    if (!replacement) return cleanCitationUpdate({ $set: update });
    const r = cleanCitation(update.content, update.metadata);
    const out: Obj = { ...update, metadata: r.metadata };
    if ('content' in update || isChatCitation(r.metadata))
      out.content = r.content;
    return { update: out, dropped: r.dropped };
  }
  if (isObj(update.$unset))
    for (const key of Object.keys(update.$unset)) {
      const [top = '', ...rest] = key.startsWith(META)
        ? key.slice(META.length).split('.')
        : [''];
      if (
        rest.length > 0 &&
        (CITATION_VERIFICATION_FIELDS as readonly string[]).includes(top)
      )
        throw new Error('citation.partial_field_update_refused');
    }
  for (const [op, body] of Object.entries(update)) {
    if (CLEANED_OPERATORS.includes(op) || !isObj(body)) continue;
    const paths = [
      ...Object.keys(body),
      ...(op === '$rename' ? Object.values(body).map(String) : []),
    ];
    if (paths.some(isCitationBody))
      throw new Error('citation.operator_update_refused');
  }
  const out: Obj = { ...update };
  const dropped: string[] = [];
  for (const op of ['$set', '$setOnInsert']) {
    if (!isObj(update[op])) continue;
    const s: Obj = { ...update[op] };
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
    // Mongoose drops an undefined value: a kind given as undefined names no kind.
    const kept = without(
      s,
      s[KIND] === undefined ? [...malformed, KIND] : malformed,
    );
    if (KIND in kept) kept[KIND] = citationSourceKind(kept[KIND]);
    const writesText = Object.keys(kept).some(
      (k) => isTextKey(k) && kept[k] !== '' && kept[k] !== undefined,
    );
    if (writesText && !(KIND in kept))
      throw new Error('citation.text_update_needs_source_kind');
    if (kept[KIND] !== CHAT_SOURCE_KIND) {
      out[op] = kept;
      continue;
    }
    const stripped = without(
      kept,
      Object.keys(kept).filter((k) => k !== 'content' && isTextKey(k)),
    );
    // A citation turned into a chat citation loses the text it held, not only the text this update writes.
    if (op === '$set') {
      const unset = isObj(out.$unset) ? { ...out.$unset } : {};
      for (const p of TEXT_PATHS) unset[p] = '';
      out.$unset = unset;
      stripped.content = '';
    } else if ('content' in stripped) stripped.content = '';
    out[op] = stripped;
  }
  return { update: out, dropped };
}
